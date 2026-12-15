/**
 * The Desktop's ticket client, wired for the boot.
 *
 * FORK-OWNED.
 *
 * **Why this module exists.** Two reasons, one about behaviour and one about size.
 *
 * Behaviour: upstream reads every failed ticket mint as a dead gateway
 * (local-gateway.ts:isStaleLocalGatewayError matches the "Gateway ticket" prefix) and the
 * renderer reads every LOCAL boot failure as terminal. So a gateway that is alive but too
 * busy to mint ends the boot in the recovery overlay ("Hermes couldn't start") even though
 * the gateway recovers seconds later. The fork's client (fork-ticket-retry.ts) retries the
 * mint once on a separate helper and asks the control pipe who the owner is; when the owner
 * is demonstrably alive but saturated, that verdict is turned into the flag the renderer
 * reads back (`desktop.getBootProgress()?.retryable === true`), which makes decideBootRetry
 * run another boot attempt instead of showing the overlay.
 *
 * Size: main.ts is upstream-owned and already over the code-health ratchet's target
 * (2 000 lines; the file is ~17 500), and an over-target file may only go DOWN
 * (scripts/code_health/compare.py). The wiring -- the failure log, the busy verdict, the
 * retryable marking -- therefore lives here, in a file the fork owns and can grow, and
 * main.ts only hands over the four things main.ts owns: how to resolve the runtime, the
 * working directory, the log sink, and the boot progress.
 *
 * The rule that decides whether a busy verdict may mark the boot retryable lives in
 * fork-boot-retryable.ts, where it is a pure function with its own tests.
 */

import { shouldMarkBootRetryable } from './fork-boot-retryable'
import type { ForkBootProgressState } from './fork-boot-retryable'
import { forkCreateRetryingTicketClient } from './fork-ticket-retry'
import type { ForkRetryingTicketClientFactoryDeps, ForkTicketBackend, ForkTicketClient } from './fork-ticket-retry'

/** What the Desktop hands over: the pieces that live in main.ts's scope. */
export interface ForkGatewayTicketClientDeps {
  /** Resolve the installed Hermes runtime, exactly as the upstream resolver does. */
  resolveBackend: () => Promise<ForkTicketBackend>
  /** The working directory the ticket helpers run in. */
  cwd: () => string
  /** Where the Desktop's own log goes. */
  log: (message: string) => void
  /** The boot progress as main.ts currently reports it. */
  readBootProgress: () => ForkBootProgressState | undefined
  /** Tell the renderer the failure was transient, so it may retry the boot. */
  markBootRetryable: () => void
  /**
   * Replaces the built-in client factory. The tests inject one; the Desktop uses the
   * built-in, because the built-in is the whole point of the fork.
   */
  createClient?: (deps: ForkRetryingTicketClientFactoryDeps) => ForkTicketClient
}

/**
 * Build the Desktop's ticket client: upstream's resolver, wrapped by the fork's retry,
 * with the busy verdict wired to the boot's retryable flag.
 */
export function createForkGatewayTicketClient(deps: ForkGatewayTicketClientDeps): ForkTicketClient {
  const create = deps.createClient ?? forkCreateRetryingTicketClient

  return create({
    resolveBackend: deps.resolveBackend,
    cwd: deps.cwd,
    onFailure: failure => deps.log(
      `[gateway] ticket mint failed (attempt ${failure.attempt}, ${failure.elapsedMs} ms, purpose ${failure.purpose}, endpoint ${failure.endpoint}): ${failure.message}${failure.reason ? ` (${failure.reason})` : ''}`
    ),
    onBusyOwner: failure => {
      // The owner answered the probe: it is alive, and its control pipe is saturated. That is
      // a TRANSIENT fault, but the renderer ends a LOCAL boot failure in the recovery overlay
      // because upstream reads every local failure as terminal. decideBootRetry reads the
      // flag through getBootProgress().retryable, so marking it here is what turns the
      // failure into another boot attempt instead of an overlay.
      //
      // Only the boot's OWN mint may say so: the plugin fan-out (32 sockets at once) mints
      // on the same pipe, and a plugin-only saturation says nothing about the boot.
      if (shouldMarkBootRetryable(deps.readBootProgress(), failure.purpose)) {
        deps.markBootRetryable()
      }
    }
  })
}
