import type { GatewayEndpoint, GatewayTicketPurpose } from './local-gateway'
import { createGatewayTicketResolver, mintGatewayTicketWithPython, ticketRuntimeFor } from './local-gateway-python'

/**
 * Fork fix for the Desktop's re-ensure cycle.
 *
 * Upstream reads every failed ticket mint as "the gateway owner is gone"
 * (local-gateway.ts:isStaleLocalGatewayError matches the "Gateway ticket" prefix),
 * so the Desktop forgets the local descriptor and re-runs the whole boot sequence
 * (resolve backend -> marker helpers -> resolve runtime -> `hermes gateway ensure`) against a
 * gateway that is still alive. Measured on 2026-12-13: 16 re-ensures, 3 real boots,
 * 26-70 s each, and one that ran past 255 s and failed visibly.
 *
 * The proof the owner was alive: the fleet roster logged
 * "Gateway ticket bootstrap failed" at 00:33:51.969 and "connection recovered" at
 * 00:33:52.809 - 840 ms later, with no restart in between. The same cycle ran again
 * minutes before this fix: a mint failed at 10:50:42 and the Desktop spent 38 s
 * re-ensuring a gateway that was already up.
 *
 * So: one retry, on a separate helper, before the error is allowed to become a
 * forget-and-re-ensure. The retry mints through a DIFFERENT bridge key (the env
 * marker below is part of that key), because the Windows helper answers one request
 * at a time: a retry on the same helper would queue behind whatever already
 * stalled it, while a distinct key is a distinct helper process.
 */

export type ForkTicketClient = (endpoint: GatewayEndpoint, purpose: GatewayTicketPurpose) => Promise<string>

export interface ForkTicketFailure {
  message: string
  /** The helper's own reason code, which upstream captures and then drops on the floor. */
  reason?: string
  /** 1 for the first attempt, 2 for the retry. */
  attempt: number
}

/** Part of the bridge key, so the retry lands on its own helper process. */
export const FORK_TICKET_RETRY_ENV_MARKER = 'HERMES_FORK_TICKET_RETRY'

/** The marker's value. Distinct enough that an ambient value cannot collide with it. */
export const FORK_TICKET_RETRY_ENV_VALUE = 'fork-retry-1'

/** Long enough for a busy helper to finish the call that timed out, short enough to stay invisible. */
export const FORK_TICKET_RETRY_DELAY_MS = 400

/** The upstream backend shape, taken from the helper so it cannot drift. */
export type ForkTicketBackend = Parameters<typeof ticketRuntimeFor>[0]

/**
 * Failures a retry cannot fix, and one it must not touch at all.
 *
 * - 'runtime changed' is upstream REFUSING to mint: closeGatewayTicketBridges() retired
 *   the helper set mid-call. Retrying it would mint on a bridge that the close just
 *   retired, and nothing would close that bridge afterwards.
 * - A runtime that cannot be resolved and an oversized request are permanent; retrying
 *   them only spends another launcher spawn.
 *
 * Matched by prefix, because the launcher failure carries a suffix.
 */
const PERMANENT_TICKET_ERRORS = [
  'Gateway ticket runtime changed; retry connection',
  'Gateway ticket request too large',
  'Gateway ticket bootstrap requires the installed Hermes Python runtime',
  'Gateway ticket bootstrap could not resolve the installed Hermes Python runtime'
]

/**
 * A ticket failure is transient when it is one of the helper's failure modes: a queue
 * deadline, a dead helper, a pipe that was momentarily unavailable. Everything else (a bad
 * endpoint, a draining gateway, a retired helper set) is a real fault and must keep
 * travelling upstream untouched.
 */
export function isForkRetryableTicketError(error: unknown): boolean {
  const message = error instanceof Error ? error.message : typeof error === 'string' ? error : ''

  if (!message.startsWith('Gateway ticket')) { return false }

  return !PERMANENT_TICKET_ERRORS.some(permanent => message.startsWith(permanent))
}

function describeFailure(error: unknown, attempt: number): ForkTicketFailure {
  const message = error instanceof Error ? error.message : String(error)
  const reason = (error as { reason?: unknown } | null | undefined)?.reason

  return { message, reason: typeof reason === 'string' ? reason : undefined, attempt }
}

function wait(ms: number): Promise<void> {
  return new Promise(resolve => { setTimeout(resolve, ms) })
}

export interface ForkRetryingTicketClientDeps {
  /** The configured ticket client; the first attempt goes through it unchanged. */
  base: ForkTicketClient
  /** The second attempt. Defaults to `base`, which is safe but may queue behind itself. */
  retry?: ForkTicketClient
  /** Wait before the retry, so a helper that is still busy is not asked again at once. */
  delayMs?: number
  /** Reports every failed attempt, with the reason the Desktop currently drops. */
  onFailure?: (failure: ForkTicketFailure) => void
}

/** Observability must never replace the error the caller has to classify. */
function report(failure: ForkTicketFailure, onFailure?: (failure: ForkTicketFailure) => void): void {
  try {
    onFailure?.(failure)
  } catch {
    // A reporter that throws is a bug in the reporter, not in the gateway.
  }
}

/**
 * Retry a transient ticket failure once. On a second failure the ORIGINAL error is
 * rethrown, so a genuinely dead owner still takes upstream's forget-and-re-ensure path
 * and the caller sees the same error class it would have seen without the fork.
 */
export function createForkRetryingTicketClient(deps: ForkRetryingTicketClientDeps): ForkTicketClient {
  const delayMs = deps.delayMs ?? FORK_TICKET_RETRY_DELAY_MS

  return async (endpoint: GatewayEndpoint, purpose: GatewayTicketPurpose): Promise<string> => {
    let attempt = 1

    try {
      return await deps.base(endpoint, purpose)
    } catch (error) {
      if (!isForkRetryableTicketError(error)) { throw error }

      report(describeFailure(error, attempt), deps.onFailure)

      if (delayMs > 0) { await wait(delayMs) }

      attempt = 2
      const retry = deps.retry ?? deps.base

      try {
        return await retry(endpoint, purpose)
      } catch (retryError) {
        report(describeFailure(retryError, attempt), deps.onFailure)

        throw error
      }
    }
  }
}

export interface ForkRetryingTicketClientFactoryDeps {
  /** Resolve the installed Hermes runtime, exactly as the upstream resolver does. */
  resolveBackend: () => Promise<ForkTicketBackend>
  cwd: () => string
  delayMs?: number
  onFailure?: (failure: ForkTicketFailure) => void
}

/**
 * Build the Desktop's ticket client: the upstream resolver first, then one retry on a
 * separate helper process.
 */
export function forkCreateRetryingTicketClient(deps: ForkRetryingTicketClientFactoryDeps): ForkTicketClient {
  const base = createGatewayTicketResolver(deps.resolveBackend, deps.cwd)

  // The retry needs the same interpreter the base attempt used, so the runtime is
  // resolved once and kept: a second full backend resolve per attempt would repeat the
  // install search and re-broadcast a boot phase for a ticket that has nothing to do
  // with booting.
  let runtime: Promise<{ command: string; env?: NodeJS.ProcessEnv }> | undefined

  const resolveRuntime = (): Promise<{ command: string; env?: NodeJS.ProcessEnv }> => {
    runtime ??= deps.resolveBackend().then(ticketRuntimeFor)

    return runtime
  }

  const retry: ForkTicketClient = async (endpoint, purpose) => {
    const resolved = await resolveRuntime()

    // The marker is part of the bridge key, so this is a different helper process and
    // not a request queued behind the one that just stalled.
    return mintGatewayTicketWithPython(
      { command: resolved.command, env: { ...resolved.env, [FORK_TICKET_RETRY_ENV_MARKER]: FORK_TICKET_RETRY_ENV_VALUE } },
      deps.cwd(),
      endpoint,
      purpose
    )
  }

  return createForkRetryingTicketClient({
    base,
    retry,
    delayMs: deps.delayMs,
    onFailure: deps.onFailure
  })
}
