/**
 * The fork's rule for turning a saturated gateway into a RETRIED boot instead of a dead one.
 *
 * FORK-OWNED.
 *
 * **Why this module exists.** Upstream reads every failed ticket mint as a dead gateway
 * (local-gateway.ts:isStaleLocalGatewayError matches the "Gateway ticket" prefix), and the
 * renderer reads every LOCAL boot failure as terminal (main.ts:isRetryableRemoteBootFailure).
 * So a gateway that is alive but too busy to mint ends the boot in the recovery overlay
 * ("Hermes couldn't start", 2026-12-15) even though the gateway recovers seconds later.
 *
 * The fork's ticket client tells the caller when the owner was demonstrably alive
 * (fork-ticket-retry.ts:ForkGatewayBusyError). This module turns that one piece of news
 * into the flag the renderer reads back: `desktop.getBootProgress()?.retryable === true`
 * (use-gateway-boot.ts:bootFailureIsRetryable), which is what makes decideBootRetry run
 * another boot attempt instead of showing the overlay.
 *
 * **Why the rule lives here and not in main.ts.** main.ts is union-listed: the fork's delta
 * there has to be a PURE INSERTION, so every line the fork owns in that file has to be an
 * addition. A guard that needs a unit test cannot live there: a test would have to reach
 * into main.ts's module scope. Here it is a pure function with its own tests, and main.ts
 * only calls it.
 */

/**
 * The phase the gateway reports once it is up and serving (main.ts:updateBootProgress).
 *
 * Kept for the log line and for the tests: the PHASE alone is not a usable signal.
 */
export const FORK_BOOT_GATEWAY_READY_PHASE = 'backend.ready'

/**
 * The progress the gateway is ready at.
 *
 * main.ts reports the gateway ready with `progress: 94`. The progress only ever moves
 * forward (updateBootProgress keeps the maximum), while the PHASE does not: a backend
 * resolve that lands after the gateway is ready advances the phase again
 * ('runtime.external', progress 32 -- see the boot log of 2026-12-14 04:29:56, where
 * 'runtime.external' follows 'backend.ready'). So the readiness test is the progress.
 */
export const FORK_BOOT_GATEWAY_READY_PROGRESS = 94

/**
 * The ticket purpose the gateway's own WebSocket URL is minted for.
 *
 * 'interactive' is the socket ticket the Desktop dials the gateway with
 * (local-gateway.ts:localGatewayDial's default purpose). Every other purpose belongs to
 * something else: 'native-http' is a plugin socket or a REST grant, and
 * 'native-profile-create' / 'native-profile-registry' are profile operations.
 *
 * The distinction matters because the plugin fan-out (32 sockets at once, measured
 * 2026-12-15) mints on the same pipe as the boot. A plugin-only saturation says nothing
 * about the boot, and marking the boot retryable for it would make an unrelated later
 * failure look transient -- the renderer would then burn its five boot retries on a fault
 * that was never transient.
 */
export const FORK_BOOT_TICKET_PURPOSE = 'interactive'

/** The part of main.ts's boot progress the rule reads. */
export interface ForkBootProgressState {
  /** The boot phase main.ts last reported. Informational; not used to decide. */
  phase?: string
  /** How far the boot has come. Only ever moves forward. */
  progress?: number
  /** A latched boot failure. While one is latched there is nothing to retry. */
  error?: unknown
}

/**
 * Whether a busy-owner verdict may mark the boot retryable.
 *
 * Three conditions, all of them needed:
 *
 * - the mint was the gateway's own WebSocket ticket ('interactive'): the plugin fan-out
 *   mints on the same pipe and must not speak for the boot;
 * - the gateway is up (progress >= 94): a boot that failed before the gateway was ready
 *   has nothing to retry, and a retry would only repeat the failure;
 * - no failure is latched: the renderer is already showing the overlay for it, and
 *   re-arming the retry would fight the latched state.
 */
export function shouldMarkBootRetryable(state: ForkBootProgressState | undefined, purpose: string): boolean {
  if (purpose !== FORK_BOOT_TICKET_PURPOSE) { return false }
  if (!state) { return false }
  if (state.error) { return false }
  if (typeof state.progress !== 'number') { return false }

  return state.progress >= FORK_BOOT_GATEWAY_READY_PROGRESS
}
