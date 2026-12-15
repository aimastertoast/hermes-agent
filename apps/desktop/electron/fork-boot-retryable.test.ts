import { describe, expect, it } from 'vitest'

import {
  FORK_BOOT_GATEWAY_READY_PROGRESS,
  FORK_BOOT_TICKET_PURPOSE,
  shouldMarkBootRetryable
} from './fork-boot-retryable'

/** What main.ts's boot progress looks like once the gateway is up and serving. */
const READY = { phase: 'backend.ready', progress: FORK_BOOT_GATEWAY_READY_PROGRESS, error: null }

describe('shouldMarkBootRetryable', () => {
  it('marks the boot retryable when the gateway is up and the mint was the boot own', () => {
    // This is the whole point of the fork: a gateway that is alive but too busy to mint is
    // a TRANSIENT fault, and the renderer only retries a boot when it is told the fault
    // was transient (use-gateway-boot.ts:decideBootRetry reads getBootProgress().retryable).
    expect(shouldMarkBootRetryable(READY, FORK_BOOT_TICKET_PURPOSE)).toBe(true)
  })

  it('does not mark the boot retryable for a plugin mint', () => {
    // The plugin fan-out (32 sockets at once, measured 2026-12-15) mints on the same pipe
    // as the boot. A plugin-only saturation says nothing about the boot, and marking it
    // would make an unrelated later failure look transient -- the renderer would burn its
    // five boot retries on a fault that was never transient.
    expect(shouldMarkBootRetryable(READY, 'native-http')).toBe(false)
    expect(shouldMarkBootRetryable(READY, 'native-profile-create')).toBe(false)
    expect(shouldMarkBootRetryable(READY, 'native-profile-registry')).toBe(false)
  })

  it('does not mark the boot retryable before the gateway is ready', () => {
    // A boot that failed before the gateway came up has nothing to retry: the retry would
    // repeat the same failure.
    expect(shouldMarkBootRetryable({ phase: 'backend.starting', progress: 55, error: null }, FORK_BOOT_TICKET_PURPOSE)).toBe(false)
    expect(shouldMarkBootRetryable({ phase: 'idle', progress: 0, error: null }, FORK_BOOT_TICKET_PURPOSE)).toBe(false)
  })

  it('does not mark the boot retryable while a failure is latched', () => {
    // The renderer is already showing the overlay for a latched failure; re-arming the
    // retry would fight that state.
    expect(shouldMarkBootRetryable({ ...READY, error: 'boom' }, FORK_BOOT_TICKET_PURPOSE)).toBe(false)
  })

  it('reads the progress, not the phase, because the phase moves on again', () => {
    // A backend resolve that lands after the gateway is ready advances the phase again
    // ('runtime.external', progress 32 -- see the boot of 2026-12-14 04:29:56). The
    // progress only ever moves forward, so it is the reliable signal.
    expect(shouldMarkBootRetryable({ phase: 'runtime.external', progress: 32, error: null }, FORK_BOOT_TICKET_PURPOSE)).toBe(false)
    expect(shouldMarkBootRetryable({ phase: 'runtime.external', progress: FORK_BOOT_GATEWAY_READY_PROGRESS, error: null }, FORK_BOOT_TICKET_PURPOSE)).toBe(true)
  })

  it('does not mark the boot retryable when the progress is unknown', () => {
    expect(shouldMarkBootRetryable({ phase: 'backend.ready', error: null }, FORK_BOOT_TICKET_PURPOSE)).toBe(false)
    expect(shouldMarkBootRetryable({}, FORK_BOOT_TICKET_PURPOSE)).toBe(false)
  })
})
