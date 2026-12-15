import { spawn } from 'node:child_process'

import { hiddenWindowsChildOptions } from './windows-child-options'

/**
 * The fork's probe of the local gateway's control pipe — FORK-OWNED.
 *
 * **Why this module exists.** The Windows ticket helper (local-gateway-python.ts) answers every
 * failure with the reason code `ticket_failed`:
 *
 * ```python
 * except DiscoveryError as exc: reply = {'id': ..., 'error': exc.reason}
 * except Exception:             reply = {'id': ..., 'error': 'ticket_failed'}
 * ```
 *
 * `gateway/runtime_bootstrap_windows.py:query_runtime_control` raises three different exceptions
 * for three different situations, and the helper collapses all of them:
 *
 * - `FileNotFoundError('runtime control pipe absent')` — the owner is GONE.
 * - `TimeoutError('runtime control deadline exceeded')` — the owner is ALIVE but too busy to
 *   answer inside its 5 s control budget.
 * - `PermissionError('runtime control pipe inaccessible')` — the pipe is there and unusable.
 *
 * Upstream reads every failed mint as a dead owner (local-gateway.ts:isStaleLocalGatewayError
 * matches the "Gateway ticket" prefix), so a busy owner is retired: the Desktop forgets the local
 * descriptor and re-runs the whole boot sequence against a gateway that is still running. Measured
 * on 2026-12-14: the mint failed at 13:17:33, 13:17:39, 13:18:20, 13:19:42, 13:20:15 and 13:22:50
 * (each one after the gateway's own 5 s control budget), the Desktop forgot the descriptor at
 * 13:22:56, and the bot roster dropped to `expected=-` at 13:23:21 — every plugin connection down
 * because the gateway was busy, not because it was gone.
 *
 * This probe asks the pipe the one question that separates the two: is the owner still there, and
 * is it the SAME owner? It reuses `hermes_cli.gateway_runtime_discovery.query_identify` — the
 * library's own identify request — so no wire protocol is duplicated here, and it reports the
 * exception type the helper throws away.
 *
 * The identify answer carries the owner's `instance_id` (verified live on 2026-12-14: the payload
 * holds `instance_id`, `pid`, `start_time`, `state`, `served_profiles`, …), so the probe can also
 * tell a RESTARTED owner from the one the Desktop holds a descriptor for. When the answer carries
 * no instance id, the probe reports none — "no information" is never read as "same owner".
 */

/** What the control pipe says about the owner behind it. */
export type ForkGatewayOwnerState =
  /** The pipe answered: the owner is running. */
  | 'alive'
  /** The pipe is gone (or closed mid-answer): the owner is not there any more. */
  | 'absent'
  /**
   * The pipe did not answer inside the probe's budget: the owner is alive but too busy to
   * answer, or the probe itself ran out of time before the pipe was reached. Either way
   * the owner did not answer, which is what upstream reads as a DEAD owner -- and it is
   * not one.
   */
  | 'busy'
  /** The pipe is there and refuses this user: a permissions fault, not a dead owner. */
  | 'denied'
  /** The probe itself could not tell (bad runtime, unreadable output). */
  | 'unknown'

export interface ForkGatewayOwner {
  state: ForkGatewayOwnerState
  /** The live owner's instance id, when the pipe answered. */
  instanceId?: string
}

/**
 * The probe script.
 *
 * `query_identify` is the library's own request; on Windows it goes through
 * `query_runtime_control`, whose exception types ARE the answer. stdout carries only the verdict
 * (every import is redirected to stderr, so a chatty import cannot corrupt it).
 */
const PROBE_SCRIPT = `
import json, sys
from contextlib import redirect_stdout
from pathlib import Path
home = Path(sys.argv[1])
timeout = float(sys.argv[2])
state = 'unknown'
instance = None
owner_state = None
try:
    with redirect_stdout(sys.stderr):
        from hermes_cli.gateway_runtime_discovery import query_identify
    ident = query_identify(home, timeout=timeout)
    state = 'alive'
    instance = ident.get('instance_id')
    owner_state = ident.get('state')
except FileNotFoundError:
    state = 'absent'
except ConnectionError:
    state = 'absent'
except TimeoutError:
    state = 'busy'
except PermissionError:
    state = 'denied'
except Exception:
    state = 'unknown'
sys.stdout.write(json.dumps({'state': state, 'instance_id': instance, 'owner_state': owner_state}))
`

/** How long the pipe gets to answer the identify request. */
export const FORK_GATEWAY_PROBE_TIMEOUT_MS = 1_500

/**
 * The wall-clock bound for the whole probe, spawn included.
 *
 * The helper's own cold start measured 0.95-4.3 s on this machine (a cold page cache after a
 * reboot is the slow end), so the bound has to leave room for the interpreter before the pipe
 * budget is even spent -- but not so much that the probe can outlast the renderer's own budget
 * for a plugin ticket (RECONNECT_ATTEMPT_TIMEOUT_MS, 20 s, in src/api/plugins.ts). The probe
 * runs after TWO mint attempts have already spent most of that budget, so its own bound is
 * kept tight: the pipe budget is 1.5 s and the slowest measured spawn is 4.3 s.
 *
 * 4.5 s is also BELOW the budget the caller gives the probe (FORK_TICKET_PROBE_BUDGET_MS,
 * 5 s in fork-ticket-retry.ts). That is the point: the probe has to kill its own child on
 * time. When the caller's deadline was the shorter one, the probe was abandoned with the
 * interpreter still running -- under the Desktop's 32-way plugin fan-out that is 32 extra
 * interpreters on a machine that is already saturated.
 */
export const FORK_GATEWAY_PROBE_DEADLINE_MS = 4_500

export interface ForkGatewayOwnerRuntime {
  command: string
  env?: NodeJS.ProcessEnv
}

export interface ForkGatewayOwnerProbeOptions {
  /** The pipe's own budget for the identify request. */
  timeoutMs?: number
  /** The wall-clock bound for the probe, spawn included. */
  deadlineMs?: number
  /** Test seam: run this script instead of the control-pipe probe. */
  script?: string
  /** Test seam: the argv the script is run with. Defaults to the interpreter's own form. */
  argv?: (script: string, home: string, timeoutSeconds: string) => string[]
}

/** The interpreter's own form: the script is the program, and the pipe's budget follows it. */
function pythonArgv(script: string, home: string, timeoutSeconds: string): string[] {
  return ['-P', '-u', '-c', script, home, timeoutSeconds]
}

/**
 * Ask the local gateway's control pipe whether its owner is alive, busy, or gone.
 *
 * Never throws: an unreadable probe is `unknown`, which the caller reads as "no information",
 * never as "the owner is gone".
 */
export function probeGatewayOwner(
  runtime: ForkGatewayOwnerRuntime,
  cwd: string,
  home: string,
  options: ForkGatewayOwnerProbeOptions = {}
): Promise<ForkGatewayOwner> {
  const timeoutMs = options.timeoutMs ?? FORK_GATEWAY_PROBE_TIMEOUT_MS
  const deadlineMs = options.deadlineMs ?? FORK_GATEWAY_PROBE_DEADLINE_MS
  const script = options.script ?? PROBE_SCRIPT
  const argv = (options.argv ?? pythonArgv)(script, home, String(timeoutMs / 1000))

  return new Promise<ForkGatewayOwner>(resolve => {
    const env = { ...process.env, ...runtime.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
    const child = spawn(
      runtime.command,
      argv,
      // stderr is ignored, not piped: the script redirects every import's stdout to stderr, and
      // a pipe nobody reads fills up and blocks the child until the deadline expires.
      hiddenWindowsChildOptions({ cwd, env, shell: false, stdio: ['ignore', 'pipe', 'ignore'] })
    )

    let stdout = ''
    let settled = false

    const finish = (owner: ForkGatewayOwner): void => {
      if (settled) { return }
      settled = true
      clearTimeout(timer)
      child.kill('SIGKILL')
      resolve(owner)
    }

    // An expired probe is BUSY, not unknown: the whole budget went by without an answer,
    // which is exactly what the pipe's own timeout reports. Reading it as unknown would
    // send the caller down upstream's forget-and-re-ensure path -- the very bug this
    // module exists to fix -- because "no information" is treated as "no live owner".
    // The busy verdict is bounded by the caller's busy-episode window, so a probe
    // that never answers cannot keep a descriptor alive forever.
    const timer = setTimeout(() => { finish({ state: 'busy' }) }, deadlineMs)

    child.stdout?.setEncoding('utf8')
    child.stdout?.on('data', data => { stdout += String(data) })
    child.on('error', () => { finish({ state: 'unknown' }) })
    child.on('close', () => {
      if (settled) { return }
      settled = true
      clearTimeout(timer)
      resolve(parseOwnerVerdict(stdout))
    })
  })
}

/** The verdict the script printed, or `unknown` when it printed nothing usable. */
export function parseOwnerVerdict(stdout: string): ForkGatewayOwner {
  const line = stdout.trim().split('\n').filter(Boolean).pop() ?? ''

  if (!line) { return { state: 'unknown' } }

  try {
    const parsed = JSON.parse(line) as { state?: unknown; instance_id?: unknown; owner_state?: unknown }
    const state = parsed.state

    if (state !== 'alive' && state !== 'absent' && state !== 'busy' && state !== 'denied') {
      return { state: 'unknown' }
    }

    // The identify payload carries the gateway's own state. A gateway that is DRAINING (the
    // update marker fenced it) or that FAILED still answers the pipe, but it will not mint:
    // keeping its descriptor would leave the Desktop dialling a gateway that refuses to
    // serve, which is the disconnection the user saw on 2026-12-14. It is read as absent, so
    // the descriptor is retired and the gateway re-ensured.
    const ownerState = typeof parsed.owner_state === 'string' ? parsed.owner_state : undefined

    if (ownerState === 'draining' || ownerState === 'failed') { return { state: 'absent' } }

    const instanceId = typeof parsed.instance_id === 'string' ? parsed.instance_id : undefined

    return instanceId ? { state, instanceId } : { state }
  } catch {
    return { state: 'unknown' }
  }
}
