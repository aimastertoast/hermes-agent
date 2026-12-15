import { describe, expect, it } from 'vitest'

import { createForkGatewayTicketClient } from './fork-ticket-client'
import type { ForkRetryingTicketClientFactoryDeps, ForkTicketFailure } from './fork-ticket-retry'
import type { GatewayTicketPurpose } from './local-gateway'

/** A busy verdict, as the fork's client reports it. */
function failure(purpose: GatewayTicketPurpose): ForkTicketFailure {
  return {
    attempt: 2,
    elapsedMs: 9_000,
    endpoint: 'C:\\hermes',
    message: 'Gateway control pipe is busy: the owner is alive but did not answer the ticket request in time',
    purpose
  }
}

/** Capture what the fork client hands to the underlying ticket client. */
function capture() {
  const seen: { deps?: ForkRetryingTicketClientFactoryDeps } = {}

  return {
    seen,
    createClient: (deps: ForkRetryingTicketClientFactoryDeps) => {
      seen.deps = deps

      return async () => 'ticket'
    }
  }
}

describe('the fork gateway ticket client', () => {
  it('marks the boot retryable when the busy owner is the boot own mint', () => {
    // The gateway is alive but saturated: the renderer would otherwise end the boot in the
    // recovery overlay, so the verdict has to reach getBootProgress().retryable.
    const { seen, createClient } = capture()
    let marked = 0

    createForkGatewayTicketClient({
      resolveBackend: async () => ({}) as never,
      cwd: () => 'C:\\hermes',
      log: () => {},
      readBootProgress: () => ({ phase: 'backend.ready', progress: 94 }),
      markBootRetryable: () => { marked += 1 },
      createClient
    })

    seen.deps?.onBusyOwner?.(failure('interactive'))

    expect(marked).toBe(1)
  })

  it('does not mark the boot retryable for a plugin mint', () => {
    // The plugin fan-out (32 sockets at once, measured 2026-12-15) mints on the same pipe.
    // A plugin-only saturation says nothing about the boot.
    const { seen, createClient } = capture()
    let marked = 0

    createForkGatewayTicketClient({
      resolveBackend: async () => ({}) as never,
      cwd: () => 'C:\\hermes',
      log: () => {},
      readBootProgress: () => ({ phase: 'backend.ready', progress: 94 }),
      markBootRetryable: () => { marked += 1 },
      createClient
    })

    seen.deps?.onBusyOwner?.(failure('native-http'))

    expect(marked).toBe(0)
  })

  it('does not mark the boot retryable before the gateway is ready', () => {
    // A boot that failed before the gateway came up has nothing to retry.
    const { seen, createClient } = capture()
    let marked = 0

    createForkGatewayTicketClient({
      resolveBackend: async () => ({}) as never,
      cwd: () => 'C:\\hermes',
      log: () => {},
      readBootProgress: () => ({ phase: 'backend.starting', progress: 55 }),
      markBootRetryable: () => { marked += 1 },
      createClient
    })

    seen.deps?.onBusyOwner?.(failure('interactive'))

    expect(marked).toBe(0)
  })

  it('logs every failed mint with its attempt, purpose and endpoint', () => {
    // The log is how the boot was diagnosed: which mint failed, how long it ran, and
    // what it was for.
    const { seen, createClient } = capture()
    const lines: string[] = []

    createForkGatewayTicketClient({
      resolveBackend: async () => ({}) as never,
      cwd: () => 'C:\\hermes',
      log: line => lines.push(line),
      readBootProgress: () => ({ phase: 'backend.ready', progress: 94 }),
      markBootRetryable: () => {},
      createClient
    })

    seen.deps?.onFailure?.(failure('interactive'))

    expect(lines).toHaveLength(1)
    expect(lines[0]).toContain('ticket mint failed')
    expect(lines[0]).toContain('attempt 2')
    expect(lines[0]).toContain('purpose interactive')
    expect(lines[0]).toContain('9000 ms')
  })
})
