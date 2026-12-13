import { describe, expect, it } from 'vitest'

import { isInFlightPrimaryBoot, primaryBootInFlight, trackPrimaryBoot } from './fork-primary-boot-single-flight'

// The property the fix rests on: while a primary boot is starting, a second caller must be
// able to SEE it even after `forgetLocalGatewayDescriptor` cleared the shared connection
// promise — and the slot must never outlive the boot, so a failed boot is retried fresh.

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })

  return { promise, resolve, reject }
}

/** Let every attached continuation run (release handlers are microtasks of the settle). */
async function flushMicrotasks() {
  await Promise.resolve()
  await Promise.resolve()
}

describe('fork primary-boot single flight', () => {
  it('registers the boot and answers with the same promise', async () => {
    const boot = deferred<string>()

    expect(trackPrimaryBoot(boot.promise)).toBe(boot.promise)
    expect(primaryBootInFlight()).toBe(boot.promise)
    expect(isInFlightPrimaryBoot(boot.promise)).toBe(true)
    expect(isInFlightPrimaryBoot(Promise.resolve('unrelated'))).toBe(false)
    expect(isInFlightPrimaryBoot(null)).toBe(false)
    expect(isInFlightPrimaryBoot(undefined)).toBe(false)

    boot.resolve('ready')
    await flushMicrotasks()
  })

  it('releases the slot when the boot succeeds', async () => {
    const boot = deferred<string>()

    trackPrimaryBoot(boot.promise)
    boot.resolve('ready')
    await flushMicrotasks()

    expect(primaryBootInFlight()).toBeNull()
    expect(isInFlightPrimaryBoot(boot.promise)).toBe(false)
  })

  it('releases the slot when the boot fails, so the next dial is a fresh attempt', async () => {
    const boot = deferred<string>()
    const handled = boot.promise.catch(() => undefined)

    trackPrimaryBoot(boot.promise)
    boot.reject(new Error('runtime_exited'))
    await handled
    await flushMicrotasks()

    expect(primaryBootInFlight()).toBeNull()
    expect(isInFlightPrimaryBoot(boot.promise)).toBe(false)
  })

  it('a newer boot supersedes a stale one, and settling the stale one leaves the newer tracked', async () => {
    const stale = deferred<string>()
    const newer = deferred<string>()

    trackPrimaryBoot(stale.promise)
    trackPrimaryBoot(newer.promise)

    expect(primaryBootInFlight()).toBe(newer.promise)

    stale.resolve('ready')
    await flushMicrotasks()

    expect(primaryBootInFlight()).toBe(newer.promise)
    expect(isInFlightPrimaryBoot(newer.promise)).toBe(true)

    newer.resolve('ready')
    await flushMicrotasks()

    expect(primaryBootInFlight()).toBeNull()
  })
})
