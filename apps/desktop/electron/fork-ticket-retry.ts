import { type ForkGatewayOwner, probeGatewayOwner } from './fork-ticket-probe'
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
 * stalled it, while a distinct key is a distinct helper process. The marker rotates
 * over a small pool, so a session cannot strand an unbounded number of helpers.
 *
 * The retry alone is not enough, though, because the helper collapses every failure
 * into one reason code. `hermes_cli.gateway_runtime_discovery` raises a different
 * exception for each situation behind that code, and they call for OPPOSITE repairs:
 *
 * - the pipe is gone             -> the owner is gone; upstream's forget-and-re-ensure is right
 * - the pipe did not answer in 5s -> the owner is ALIVE and too busy; re-ensuring it is wrong
 *
 * Upstream cannot tell them apart, so the Desktop tears down a working gateway's
 * descriptor every time the gateway is busy. The fork asks the pipe directly
 * (fork-ticket-probe.ts) and then:
 *
 * - a gone or replaced owner takes upstream's path unchanged: the original error is
 *   rethrown, so the descriptor is retired and the gateway re-ensured.
 * - a live or busy owner keeps its descriptor: the failure is reported as a busy
 *   control pipe, whose message upstream does NOT read as stale, so the next reconnect
 *   dials the SAME gateway and succeeds as soon as it has finished what it was doing.
 *
 * The probe runs only AFTER the retry has failed, so the recoverable case never pays
 * for an interpreter spawn.
 *
 * The busy verdict is bounded, and the bound is a WINDOW, not a count. It says the owner is
 * alive but too busy to mint, which is information while it is rare; a gateway that answers
 * EVERY probe and mints nothing is not busy, it is wedged, and the repair the fork would
 * keep choosing (keep the descriptor, dial it again) is then the wrong one.
 *
 * A COUNT would be the wrong bound: the Desktop's plugin fan-out (32 tickets at once,
 * measured 2026-12-15) mints on the same pipe, so a counter that fired after three
 * verdicts would fire inside ONE saturation episode -- a third of those 32 mints would
 * take upstream's forget-and-re-ensure path and retire the descriptor of a gateway that
 * was only busy. The bound is therefore a window of CONTINUOUS busyness: the fork keeps
 * believing the busy verdict for as long as the owner keeps answering the probe, and only
 * past the window does the ORIGINAL error travel on, so upstream retires the descriptor
 * and re-ensures, exactly as it would have without the fork.
 *
 * Measured on 2026-12-14: the mint failed at 13:17:33, 13:17:39, 13:18:20, 13:19:42,
 * 13:20:15 and 13:22:50, each one after the gateway's own 5 s control budget, and the
 * bot roster dropped to `expected=-` at 13:23:21 -- every plugin connection down because
 * the gateway was busy, not because it was gone.
 */

export type ForkTicketClient = (endpoint: GatewayEndpoint, purpose: GatewayTicketPurpose) => Promise<string>

export interface ForkTicketFailure {
  message: string
  /** The helper's own reason code, which upstream captures and then drops on the floor. */
  reason?: string
  /** 1 for the first attempt, 2 for the retry. */
  attempt: number
  /** How long this mint has been running, in ms. */
  elapsedMs: number
  /** What the mint was for. */
  purpose: GatewayTicketPurpose
  /** The endpoint the mint was for, reduced to the key its busy episode is counted under. */
  endpoint: string
}

/** Part of the bridge key, so the retry lands on its own helper process. */
export const FORK_TICKET_RETRY_ENV_MARKER = 'HERMES_FORK_TICKET_RETRY'

/** The marker's value prefix. Distinct enough that an ambient value cannot collide with it. */
export const FORK_TICKET_RETRY_ENV_VALUE = 'fork-retry'

/** Long enough for a busy helper to finish the call that timed out, short enough to stay invisible. */
export const FORK_TICKET_RETRY_DELAY_MS = 400

/**
 * How many attempts one mint gets: the first, then one retry on another helper.
 *
 * Each attempt buys the control pipe one more window: the helper bounds its own
 * control call at 5 s (hermes_cli.gateway_client._session_ticket), so an attempt
 * that is answered late still fails on its own. Two attempts are two windows,
 * and two windows fit inside the attempts budget below.
 */
export const FORK_TICKET_MAX_ATTEMPTS = 2

/**
 * The fork's own deadline for ONE attempt.
 *
 * Upstream's bridge gives a request 10 s from the moment it is ENQUEUED
 * (local-gateway-python.ts), and the Windows helper answers one request at a time:
 * the Desktop's fan-out (32 plugin tickets at once, measured 2026-12-15) queues
 * behind the first request, so the tail's 10 s runs out before the helper ever
 * starts it. The fork's deadline is measured from the attempt's own start and is
 * shorter, so a doomed attempt is abandoned in time for the next one to run
 * inside the renderer's budget.
 *
 * 6 s is the helper's own 5 s control budget plus a second of margin: an attempt
 * that has not been answered by then is not going to be answered at all.
 */
export const FORK_TICKET_ATTEMPT_TIMEOUT_MS = 6_000

/**
 * The whole attempts phase of one mint.
 *
 * The renderer bounds one boot mint at RECONNECT_ATTEMPT_TIMEOUT_MS (20 s,
 * apps/desktop/src/lib/with-timeout.ts), and the fork's verdict has to reach the
 * renderer BEFORE that budget runs out -- on 2026-12-15 the fork's chain took
 * 20.4 s (upstream's 10 s bridge + 400 ms + upstream's 10 s bridge) and the
 * renderer's own timeout fired first, so the boot died with "Hermes couldn't
 * start" even though the gateway was alive and answered 8 s later.
 *
 * The 20 s also covers the work main.ts does BEFORE the mint (ensureBackend, and the
 * backend resolve, which took 5.3 s on its own in the boot of 2026-12-14 04:29:56),
 * so the chain has to leave room for that too: 9 s of attempts plus 5 s of probe
 * leaves 6 s of the 20 s for everything upstream of the fork's chain.
 */
export const FORK_TICKET_ATTEMPTS_BUDGET_MS = 9_000

/**
 * The probe's share of the same budget.
 *
 * The probe is an interpreter spawn plus one control-pipe query, so it is
 * bounded like everything else on this path: a probe that has not answered by
 * now tells the fork nothing, and the old behaviour stands.
 *
 * 5 s also keeps the probe's OWN deadline (4.5 s, fork-ticket-probe.ts) inside this
 * budget, so the probe kills its child instead of being abandoned with the child
 * still running.
 */
export const FORK_TICKET_PROBE_BUDGET_MS = 5_000

/**
 * The message an expired probe is reported with.
 *
 * It is the fork's own: an expired probe means the fork learned nothing, so
 * the verdict is "unknown" and the old behaviour stands.
 */
export const FORK_TICKET_PROBE_TIMEOUT_MESSAGE =
  'Gateway ticket owner probe timed out (fork probe budget)'

/**
 * The message the fork's own attempt deadline is reported with.
 *
 * It keeps the "Gateway ticket" prefix on purpose: upstream reads that prefix
 * as a dead owner (local-gateway.ts:isStaleLocalGatewayError), and the fork must
 * not change WHICH repair the caller picks. The probe decides whether the owner
 * is really gone before this error is allowed to travel on.
 */
export const FORK_TICKET_ATTEMPT_TIMEOUT_MESSAGE =
  'Gateway ticket request timed out (fork attempt budget)'

/**
 * How many distinct retry helpers this session may open.
 *
 * The bridge key includes the whole env, so every distinct marker is another LONG-LIVED python
 * helper (the ticket helper reads stdin until EOF) for as long as the app runs. One marker per
 * attempt would strand one helper per failed mint cycle — exactly the cycle this fix exists for.
 * A small fixed pool keeps "the retry is not the helper that just stalled" while bounding the
 * extra processes.
 */
export const FORK_TICKET_RETRY_HELPER_POOL_SIZE = 4

/** How many distinct retry helpers this process has opened. */
let retryHelperSequence = 0

/**
 * The env that makes a retry mint on its OWN helper process.
 *
 * The env is part of the bridge key (local-gateway-python.ts:mintGatewayTicketWithPython),
 * so a distinct value is a distinct helper process, and the Windows helper answers one
 * request at a time -- a retry on the busy helper would queue behind the call that
 * already stalled it. The value rotates over a small pool, so a wedged helper cannot wedge
 * every later retry behind it and the session cannot strand an unbounded number of helpers.
 */
function retryHelperEnv(): Record<string, string> {
  retryHelperSequence += 1
  const slot = ((retryHelperSequence - 1) % FORK_TICKET_RETRY_HELPER_POOL_SIZE) + 1

  return { [FORK_TICKET_RETRY_ENV_MARKER]: `${FORK_TICKET_RETRY_ENV_VALUE}-${slot}` }
}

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
 * Whether the failure is one of the helper's own ticket failures, by its message prefix.
 *
 * Upstream reads that prefix as a dead owner (local-gateway.ts:isStaleLocalGatewayError),
 * so the fork must never hand the caller a DIFFERENT kind of failure: the caller picks its
 * repair by the message it sees.
 */
function isTicketFailure(error: unknown): boolean {
  const message = error instanceof Error ? error.message : typeof error === 'string' ? error : ''

  return message.startsWith('Gateway ticket')
}

/**
 * A ticket failure is transient when it is one of the helper's failure modes: a queue
 * deadline, a dead helper, a pipe that was momentarily unavailable. Everything else (a bad
 * endpoint, a draining gateway, a retired helper set) is a real fault and must keep
 * travelling upstream untouched.
 */
export function isForkRetryableTicketError(error: unknown): boolean {
  if (!isTicketFailure(error)) { return false }

  const message = error instanceof Error ? error.message : typeof error === 'string' ? error : ''

  return !PERMANENT_TICKET_ERRORS.some(permanent => message.startsWith(permanent))
}

/** What the fork concluded about the owner behind the control pipe. */
export type ForkOwnerVerdict =
  /** The pipe is gone: the owner is gone, and upstream's re-ensure is the right repair. */
  | 'gone'
  /** A different owner answers now: the descriptor is stale, and upstream must re-ensure. */
  | 'replaced'
  /** The owner is alive and did not answer in time: the fault is its busyness. */
  | 'busy'
  /** The owner is alive and it is the one we hold a ticket for. */
  | 'alive'
  /** The probe could not tell. The old behaviour stands. */
  | 'unknown'

/**
 * The message a busy control pipe is reported with.
 *
 * It must NOT start with "Gateway ticket": upstream reads that prefix as a dead owner
 * (local-gateway.ts:isStaleLocalGatewayError), and a busy gateway is not a dead one.
 */
export const FORK_BUSY_CONTROL_PIPE_MESSAGE =
  'Gateway control pipe is busy: the owner is alive but did not answer the ticket request in time'

/** A mint that failed while the owner was demonstrably alive. */
export class ForkGatewayBusyError extends Error {
  constructor(message: string = FORK_BUSY_CONTROL_PIPE_MESSAGE) {
    super(message)
    this.name = 'ForkGatewayBusyError'
  }
}

/**
 * How long the owner may stay CONTINUOUSLY busy before the fork stops believing it.
 *
 * The busy verdict says "the owner is alive but too busy to mint". That is information
 * while the gateway is working through something -- the tool registry build took 235 s on
 * 2026-12-13 -- and the fork's repair (keep the descriptor, dial it again) is the right
 * one for all of that time.
 *
 * Past this window the owner has answered every probe for five minutes and minted nothing:
 * it is wedged, and the repair the fork would keep choosing is the wrong one. So the
 * ORIGINAL error travels on, upstream retires the descriptor and re-ensures, exactly as it
 * would have without the fork.
 *
 * The window is deliberately long, and its floor is the LONGEST busy episode on record, not
 * a round number: a window shorter than the episode would end it while the gateway is still
 * legitimately working, and the original "Gateway ticket ..." error would reach upstream
 * mid-build -- the very retire-and-re-ensure this module exists to prevent. 235 s is the
 * measured tool-registry build (2026-12-13); 300 s matches the repo's own adaptive timeout
 * ceiling (MAX_ADAPTIVE_TIMEOUT / LIVENESS_TIMEOUT_SECONDS). It is a safety valve for a
 * gateway that will never serve again, not a reaction to a busy pipe: the renderer's own
 * boot-retry loop (five attempts) ends long before this window does.
 */
export const FORK_BUSY_EPISODE_LIMIT_MS = 300_000

/** Asks the control pipe whether its owner is still there, and whether it is the same one. */
export type ForkTicketOwnerProbe = (endpoint: GatewayEndpoint) => Promise<ForkGatewayOwner>

/**
 * Read a verdict out of the probe's answer.
 *
 * A replaced owner is only conclusive when the probe identified the very owner the
 * endpoint names. A served secondary profile is minted by the MULTIPLEXER's pipe, so the
 * probe answers for the multiplexer and its instance id is not the endpoint's.
 *
 * An answer with NO instance id is no information about identity: it cannot prove the owner
 * is the one we hold a descriptor for, so it is read as "unknown" and the caller falls back
 * to upstream's forget-and-re-ensure. Keeping the descriptor on an unproven match is how a
 * RESTARTED gateway ends up dialled forever.
 */
export function ownerVerdict(owner: ForkGatewayOwner, endpoint: GatewayEndpoint): ForkOwnerVerdict {
  if (owner.state === 'absent') { return 'gone' }
  if (owner.state === 'busy') { return 'busy' }
  if (owner.state !== 'alive') { return 'unknown' }

  const endpointInstance = endpoint.instance_id
  const ownerInstance = owner.instanceId

  if (!ownerInstance || !endpointInstance) { return 'unknown' }

  if (ownerInstance !== endpointInstance && !endpoint.control_home) { return 'replaced' }

  return 'alive'
}

function describeFailure(
  error: unknown,
  attempt: number,
  elapsedMs: number,
  purpose: GatewayTicketPurpose,
  endpoint: string
): ForkTicketFailure {
  const message = error instanceof Error ? error.message : String(error)
  const reason = (error as { reason?: unknown } | null | undefined)?.reason

  return {
    message,
    reason: typeof reason === 'string' ? reason : undefined,
    attempt,
    elapsedMs,
    purpose,
    endpoint
  }
}

function wait(ms: number): Promise<void> {
  return new Promise(resolve => { setTimeout(resolve, ms) })
}

/**
 * Settle with `work`, or reject with the fork's own timeout after `ms`.
 *
 * The work is NOT cancelled: the helper may still answer, and its answer is
 * dropped (the ticket is single-use, so a late ticket cannot be used). The
 * rejection is handled here, so an abandoned attempt cannot become an
 * unhandled rejection later.
 */
function withAttemptDeadline<T>(work: Promise<T>, ms: number, message: string): Promise<T> {
  if (!Number.isFinite(ms) || ms <= 0) { return work }

  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => { reject(new Error(message)) }, ms)

    work.then(
      value => { clearTimeout(timer); resolve(value) },
      error => { clearTimeout(timer); reject(error) }
    )
  })
}

export interface ForkRetryingTicketClientDeps {
  /** The configured ticket client; the first attempt goes through it unchanged. */
  base: ForkTicketClient
  /** The second attempt. Defaults to `base`, which is safe but may queue behind itself. */
  retry?: ForkTicketClient
  /**
   * Asks the control pipe about its owner. Without it the fork cannot tell a gone owner
   * from a busy one, and the old behaviour stands.
   */
  probeOwner?: ForkTicketOwnerProbe
  /** Wait before the retry, so a helper that is still busy is not asked again at once. */
  delayMs?: number
  /** How many attempts one mint gets. 0 or less means the default. */
  maxAttempts?: number
  /** The fork's own deadline for one attempt. 0 means "the attempts budget only". */
  attemptTimeoutMs?: number
  /** The whole attempts phase. 0 means no budget. */
  attemptsBudgetMs?: number
  /** The probe's own deadline. 0 means no deadline. */
  probeBudgetMs?: number
  /** How long the owner may stay continuously busy before the fork stops believing it. */
  busyEpisodeLimitMs?: number
  /** Reports every failed attempt, with the reason the Desktop currently drops. */
  onFailure?: (failure: ForkTicketFailure) => void
  /**
   * Called when the owner was demonstrably alive but too busy to mint.
   *
   * The caller uses this to tell a transient fault from a terminal one: the
   * renderer ends a local boot failure in the recovery overlay, because upstream
   * reads every local failure as terminal (main.ts:isRetryableRemoteBootFailure).
   * A busy owner is not terminal -- the pipe recovers -- so the boot must be
   * retried instead of shown as a failure.
   *
   * The failure travels with the call: it carries the purpose, and only the boot's
   * own mint (the gateway's WebSocket ticket) may mark the boot retryable.
   */
  onBusyOwner?: (failure: ForkTicketFailure) => void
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
 * The probe is a diagnostic; it must never become the failure the caller sees.
 *
 * It is bounded like the rest of the path: a probe that has not answered inside
 * the budget tells the fork nothing, and "unknown" (the old behaviour) stands.
 */
async function probeQuietly(
  endpoint: GatewayEndpoint,
  probeOwner: ForkTicketOwnerProbe | undefined,
  budgetMs: number
): Promise<ForkOwnerVerdict> {
  if (!probeOwner) { return 'unknown' }

  try {
    const owner = await withAttemptDeadline(
      probeOwner(endpoint),
      budgetMs,
      FORK_TICKET_PROBE_TIMEOUT_MESSAGE
    )

    return ownerVerdict(owner, endpoint)
  } catch {
    return 'unknown'
  }
}

/**
 * Retry a transient ticket failure, and let the owner decide what the failure means.
 *
 * The retry comes FIRST and the probe comes after it, because the probe costs an interpreter
 * spawn (0.95-4.3 s cold) and the renderer bounds one plugin ticket attempt at
 * RECONNECT_ATTEMPT_TIMEOUT_MS (20 s, src/api/plugins.ts): a probe on the happy path would
 * spend a tenth of that budget before the retry even started.
 *
 * Every attempt runs under the fork's OWN deadline, and the whole attempts phase runs under
 * the fork's own budget. Upstream's bridge gives a request 10 s from the moment it is
 * ENQUEUED and the Windows helper answers one request at a time, so the Desktop's fan-out
 * (32 plugin tickets at once, measured 2026-12-15) queues behind the first request and the
 * tail's 10 s runs out before the helper ever starts it. The fork's deadline is measured
 * from the attempt's own start and is shorter, so a doomed attempt is abandoned in time for
 * the next one to run, and the fork's verdict reaches the renderer BEFORE the renderer's own
 * 20 s budget runs out.
 *
 * When the attempts are used up, the control pipe is asked about its owner:
 *
 * - a live or busy owner keeps its descriptor: the failure is reported as a busy control pipe,
 *   whose message upstream does NOT read as stale, so the next reconnect dials the SAME
 *   gateway and succeeds as soon as it has finished what it was doing.
 * - a gone, replaced or unreadable owner takes upstream's path unchanged: the ORIGINAL error
 *   is rethrown, so the descriptor is retired and the gateway re-ensured.
 */
/**
 * The key a busy episode is counted under.
 *
 * The profile's own home, not the endpoint's instance id: a restarted gateway has a new
 * instance id, and the episode must survive that -- a gateway that is busy before a restart and
 * busy after it is one wedged gateway, not two.
 */
function endpointKey(endpoint: GatewayEndpoint): string {
  return endpoint.control_home || endpoint.profile_id || endpoint.instance_id || ''
}

/**
 * A monotonic clock, in ms.
 *
 * The budget arithmetic must not follow the wall clock: an NTP step backwards inflates
 * the remaining budget and pushes the chain past the renderer's 20 s, and a step forwards
 * produces a NEGATIVE remainder -- which the deadline helper reads as "no deadline" and
 * silently disables the bound for that attempt.
 */
function monotonicNow(): number {
  return typeof performance === 'undefined' ? Date.now() : performance.now()
}

/** How much of the attempts budget is left, in ms. Infinity when there is no budget. */
function attemptsBudgetLeftMs(budgetMs: number, startedAt: number): number {
  if (!budgetMs || budgetMs <= 0) { return Number.POSITIVE_INFINITY }

  return budgetMs - (monotonicNow() - startedAt)
}

/**
 * The deadline ONE attempt gets: its own timeout, trimmed by what is left of the budget.
 *
 * The budget is what keeps the fork's chain inside the renderer's 20 s: the second attempt
 * starts after the first one used its own deadline, so it only gets what is left.
 */
function attemptDeadlineMs(attemptTimeoutMs: number, attemptsBudgetMs: number, startedAt: number): number {
  const left = attemptsBudgetLeftMs(attemptsBudgetMs, startedAt)

  if (!Number.isFinite(left)) { return attemptTimeoutMs }
  if (attemptTimeoutMs > 0) { return Math.min(attemptTimeoutMs, left) }

  return left
}

export function createForkRetryingTicketClient(deps: ForkRetryingTicketClientDeps): ForkTicketClient {
  const delayMs = deps.delayMs ?? FORK_TICKET_RETRY_DELAY_MS
  const maxAttempts = deps.maxAttempts && deps.maxAttempts > 0 ? deps.maxAttempts : FORK_TICKET_MAX_ATTEMPTS
  const attemptTimeoutMs = deps.attemptTimeoutMs ?? FORK_TICKET_ATTEMPT_TIMEOUT_MS
  const attemptsBudgetMs = deps.attemptsBudgetMs ?? FORK_TICKET_ATTEMPTS_BUDGET_MS
  const probeBudgetMs = deps.probeBudgetMs ?? FORK_TICKET_PROBE_BUDGET_MS
  const busyEpisodeLimitMs = deps.busyEpisodeLimitMs ?? FORK_BUSY_EPISODE_LIMIT_MS
  /** When the endpoint's current run of busy verdicts started. */
  const busySince = new Map<string, number>()
  /**
   * The probe in flight for each endpoint key.
   *
   * The Desktop's plugin fan-out mints 32 tickets at once, and every failed mint would
   * otherwise spawn its own interpreter to ask the same saturated pipe the same question --
   * 32 fresh python processes on the machine that is already saturated, all queued behind
   * the pipe they are asking about. Concurrent mints share one probe; it settles (or
   * expires) and the next mint asks again.
   */
  const probeInFlight = new Map<string, Promise<ForkOwnerVerdict>>()

  function probeOnce(key: string, endpoint: GatewayEndpoint): Promise<ForkOwnerVerdict> {
    const existing = probeInFlight.get(key)

    if (existing) { return existing }

    const flight = probeQuietly(endpoint, deps.probeOwner, probeBudgetMs).finally(() => {
      if (probeInFlight.get(key) === flight) { probeInFlight.delete(key) }
    })

    probeInFlight.set(key, flight)

    return flight
  }

  return async (endpoint: GatewayEndpoint, purpose: GatewayTicketPurpose): Promise<string> => {
    const key = endpointKey(endpoint)
    const startedAt = monotonicNow()
    /** The FIRST attempt's failure: the error upstream classifies by, so it is the one that travels on. */
    let originalError: unknown
    /** Whether a failure was recorded: `undefined` is a value a rejection can carry. */
    let hasOriginalError = false
    let attempt = 0

    for (;;) {
      attempt += 1

      const client = attempt === 1 ? deps.base : (deps.retry ?? deps.base)
      const deadline = attemptDeadlineMs(attemptTimeoutMs, attemptsBudgetMs, startedAt)

      try {
        const ticket = await withAttemptDeadline(
          client(endpoint, purpose),
          deadline,
          FORK_TICKET_ATTEMPT_TIMEOUT_MESSAGE
        )

        // The owner minted again: whatever it was busy with is over.
        busySince.delete(key)

        return ticket
      } catch (error) {
        report(describeFailure(error, attempt, monotonicNow() - startedAt, purpose, key), deps.onFailure)

        if (!hasOriginalError) {
          originalError = error
          hasOriginalError = true
        }

        // The failure is not one the fork may touch.
        //
        // A PERMANENT TICKET failure keeps its own message: upstream reads that prefix as
        // a dead owner, and it read the FIRST attempt's ticket failure the same way, so the
        // classification does not change.
        //
        // Any OTHER failure travels on as the ORIGINAL error. The original is a ticket
        // failure (the first attempt only reaches a retry when it was one), and upstream
        // classifies THAT message as a dead owner; the retry's message is not a ticket
        // failure, so upstream would read it differently and pick another repair.
        // Re-throwing it would change which repair upstream picks -- the fork must not.
        if (!isForkRetryableTicketError(error)) {
          throw attempt === 1 ? error : (isTicketFailure(error) ? error : originalError)
        }

        const left = attemptsBudgetLeftMs(attemptsBudgetMs, startedAt)

        if (attempt >= maxAttempts || left <= 0) { break }

        // The next attempt waits a moment, so a helper that is still busy with the request
        // that just stalled it is not asked again at once.
        if (delayMs > 0) { await wait(delayMs) }
      }
    }

    // Every attempt failed: ask the control pipe about its owner.
    const verdict = await probeOnce(key, endpoint)

    // The owner answered: the fault is that it was too busy to mint, not that it was
    // gone. Report it as a busy pipe, so the descriptor survives and the next dial
    // reaches the same gateway instead of retiring it and re-ensuring.
    if (verdict === 'alive' || verdict === 'busy') {
      const now = monotonicNow()
      const since = busySince.get(key) ?? now

      busySince.set(key, since)

      // The owner has been continuously busy for longer than the window: it answers every
      // probe and mints nothing, so it is wedged rather than busy, and the busy verdict
      // has stopped being information. Fall back to upstream's repair.
      if (now - since >= busyEpisodeLimitMs) {
        busySince.delete(key)

        throw originalError
      }

      // The owner is alive but its pipe is saturated: the caller can try again, and it
      // must not be told the gateway is gone.
      try {
        deps.onBusyOwner?.(describeFailure(originalError, attempt, now - startedAt, purpose, key))
      } catch {
        // Observability must not replace the error the caller has to classify.
      }

      throw new ForkGatewayBusyError()
    }

    // Gone, replaced, or unreadable: the ORIGINAL error travels on, so upstream retires
    // the descriptor and re-ensures, exactly as it would have without the fork.
    busySince.delete(key)

    throw originalError
  }
}

export interface ForkRetryingTicketClientFactoryDeps {
  /** Resolve the installed Hermes runtime, exactly as the upstream resolver does. */
  resolveBackend: () => Promise<ForkTicketBackend>
  cwd: () => string
  /** Replaces the built-in probe. The tests inject one; the Desktop uses the built-in. */
  probeOwner?: ForkTicketOwnerProbe
  delayMs?: number
  /** How many attempts one mint gets. 0 or less means the default. */
  maxAttempts?: number
  /** The fork's own deadline for one attempt. 0 means "the attempts budget only". */
  attemptTimeoutMs?: number
  /** The whole attempts phase. 0 means no budget. */
  attemptsBudgetMs?: number
  /** The probe's own deadline. 0 means no deadline. */
  probeBudgetMs?: number
  /** How long the owner may stay continuously busy before the fork stops believing it. */
  busyEpisodeLimitMs?: number
  onFailure?: (failure: ForkTicketFailure) => void
  /** Called when the owner was demonstrably alive but too busy to mint. */
  onBusyOwner?: (failure: ForkTicketFailure) => void
}

/**
 * Build the Desktop's ticket client: the upstream resolver first, then one retry on a
 * separate helper process, with the control pipe asked about its owner in between.
 */
export function forkCreateRetryingTicketClient(deps: ForkRetryingTicketClientFactoryDeps): ForkTicketClient {
  const base = createGatewayTicketResolver(deps.resolveBackend, deps.cwd)

  // The retry needs the same interpreter the base attempt used, so the runtime is
  // resolved once and kept: a second full backend resolve per attempt would repeat the
  // install search and re-broadcast a boot phase for a ticket that has nothing to do
  // with booting.
  let runtime: Promise<{ command: string; env?: NodeJS.ProcessEnv }> | undefined

  const resolveRuntime = (): Promise<{ command: string; env?: NodeJS.ProcessEnv }> => {
    if (!runtime) {
      const flight = deps.resolveBackend().then(ticketRuntimeFor).catch(error => {
        // A rejected resolve must not be KEPT: a memoized rejection would fail every
        // later retry and every probe with the same error, and the fork would silently
        // degrade to upstream's forget-and-re-ensure for the rest of the session.
        if (runtime === flight) { runtime = undefined }

        throw error
      })

      runtime = flight
    }

    return runtime
  }

  const retry: ForkTicketClient = async (endpoint, purpose) => {
    const resolved = await resolveRuntime()

    // The marker is part of the bridge key, so this is a different helper process and
    // not a request queued behind the one that just stalled.
    return mintGatewayTicketWithPython(
      { command: resolved.command, env: { ...resolved.env, ...retryHelperEnv() } },
      deps.cwd(),
      endpoint,
      purpose
    )
  }

  const probeOwner: ForkTicketOwnerProbe = deps.probeOwner ?? (async endpoint => {
    const resolved = await resolveRuntime()

    // A served secondary is minted by the multiplexer's pipe, so that is the home to ask.
    const home = endpoint.control_home || endpoint.profile_id

    return probeGatewayOwner(resolved, deps.cwd(), home)
  })

  return createForkRetryingTicketClient({
    base,
    retry,
    probeOwner,
    delayMs: deps.delayMs,
    maxAttempts: deps.maxAttempts,
    attemptTimeoutMs: deps.attemptTimeoutMs,
    attemptsBudgetMs: deps.attemptsBudgetMs,
    probeBudgetMs: deps.probeBudgetMs,
    busyEpisodeLimitMs: deps.busyEpisodeLimitMs,
    onFailure: deps.onFailure,
    onBusyOwner: deps.onBusyOwner
  })
}
