/**
 * One primary-gateway boot at a time — FORK-OWNED.
 *
 * **The bug this fixes (measured 2026-12-14).** Killing the gateway under a running Desktop
 * made three concurrent ticket mints fail. Each failure calls `forgetLocalGatewayDescriptor`,
 * whose `clearPrimary` clears the shared connection promise so the next `ensureBackend`
 * re-ensures — and each re-ensure started its own `startHermes`. The clears land AFTER the
 * previous boot registered its promise there, so the `backendConnectionState.getPromise()`
 * single-flight check in `startHermes` never sees them: boot #2 arrives to a promise that
 * boot #1 had set and `forget` had just wiped, decides there is no boot, and spawns a second
 * gateway. desktop.log shows the fan-out exactly — 03:32:01,786/917/02,079 "forgot stale
 * canonical endpoint for primary "default"; re-ensuring" (each followed ~1 ms later by its own
 * "Resolving Hermes backend" and then its own "Starting Hermes gateway..."), three gateways
 * booting in parallel, all but one losing the profile reservation after ~18 s of imports and
 * plugin discovery, and SEVEN doomed gateway processes between 03:31:39 and 03:33:42. Kill →
 * ready took 123 s instead of ~80 s.
 *
 * **Why a separate slot instead of upstream's `backendDialClaims`.** Callers of
 * `ensureBackend` are already wrapped in a dial claim under a key derived from
 * `primaryDialClaimKey`; re-entering that claim from inside `ensureBackend` (or from
 * `startHermes`, which those callers await) would wait on the caller's own claim forever. This
 * slot is independent of every upstream claim, so it cannot deadlock one.
 *
 * **Why the module rather than lines in `startHermes`.** `apps/desktop/electron/main.ts` is
 * union-listed in `.gitattributes`: the fork may only INSERT lines there, and the guards below
 * are early-return insertions. The slot state and its release-on-settle rule live here so the
 * policy test (`tests/hermes_cli/test_fork_merge_policy.py`) keeps passing.
 *
 * Bounded by construction: the slot exists only while the boot promise is unsettled — both
 * outcomes release it, so a failed boot is never cached and the next dial runs fresh.
 */

let inFlight: Promise<unknown> | null = null

/** The primary boot currently in flight, or null when none is. */
export function primaryBootInFlight(): Promise<unknown> | null {
  return inFlight
}

/**
 * Register the boot's connection promise as THE in-flight primary boot; the slot is released
 * however the promise settles. Returns the same promise, so the call site stays an answer.
 */
export function trackPrimaryBoot<T>(promise: Promise<T>): Promise<T> {
  inFlight = promise

  const release = () => {
    if (inFlight === promise) {
      inFlight = null
    }
  }

  // Both outcomes release without leaving an unhandled rejected branch behind.
  void promise.then(release, release)

  return promise
}

/**
 * Whether *candidate* is the boot currently in flight. `clearPrimary` in
 * `forgetLocalGatewayDescriptor` asks this before clearing the shared promise: clearing the
 * promise of a boot that is still starting is what defeated the single flight.
 */
export function isInFlightPrimaryBoot(candidate: Promise<unknown> | null | undefined): boolean {
  return candidate !== null && candidate !== undefined && candidate === inFlight
}
