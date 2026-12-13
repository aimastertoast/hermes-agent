import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { describe, expect, it } from 'vitest'

// The single flight only holds if main.ts's startHermes actually consults the slot, and only
// if forgetLocalGatewayDescriptor stops clearing a boot's promise while it is in flight. Both
// are PURE INSERTIONS in the union-listed main.ts, so this test pins their order textually —
// a merge that drops one of them must fail here, not in the field.

const here = path.dirname(fileURLToPath(import.meta.url))
const MAIN_TS = fs.readFileSync(path.join(here, 'main.ts'), 'utf8')

function indexOfOrThrow(needle: string): number {
  const index = MAIN_TS.indexOf(needle)

  expect(index, `main.ts must contain: ${needle}`).toBeGreaterThanOrEqual(0)

  return index
}

describe('startHermes joins the in-flight primary boot', () => {
  it('imports the fork slot', () => {
    expect(MAIN_TS).toContain(
      "import { isInFlightPrimaryBoot, primaryBootInFlight, trackPrimaryBoot } from './fork-primary-boot-single-flight'"
    )
  })

  it('consults the slot AFTER the shared-promise check and BEFORE any new attempt exists', () => {
    const sharedCheck = indexOfOrThrow('const existingConnectionPromise = backendConnectionState.getPromise()')
    const join = indexOfOrThrow('const forkInFlightBoot = primaryBootInFlight()')
    const attempt = indexOfOrThrow('const connectionAttempt = backendConnectionState.startAttempt()')

    expect(join).toBeGreaterThan(sharedCheck)
    expect(join).toBeLessThan(attempt)
    expect(MAIN_TS).toContain('return (await forkInFlightBoot) as never')
  })

  it('registers every boot it starts in the slot, just before the shared promise', () => {
    const track = indexOfOrThrow('trackPrimaryBoot(connectionPromise)')
    const setPromise = indexOfOrThrow('backendConnectionState.setPromise(connectionAttempt, connectionPromise)')

    expect(track).toBeLessThan(setPromise)
    // Adjacency keeps the registration on the success path only — the catch path above
    // never reaches this line, so a failed boot is never tracked.
    expect(MAIN_TS.slice(track, setPromise)).not.toContain('catch')
  })
})

describe('forgetLocalGatewayDescriptor never clears an in-flight boot', () => {
  it('guards clearPrimary with the in-flight check before starting a clearing attempt', () => {
    const forgetStart = indexOfOrThrow('async function forgetLocalGatewayDescriptor(')
    const nextSection = indexOfOrThrow('// The stale descriptor of another host')
    const forgetBody = MAIN_TS.slice(forgetStart, nextSection)

    const guard = forgetBody.indexOf('if (isInFlightPrimaryBoot(backendConnectionState.getPromise()))')
    const clearingAttempt = forgetBody.indexOf('const attempt = backendConnectionState.startAttempt()')

    expect(guard).toBeGreaterThanOrEqual(0)
    expect(clearingAttempt).toBeGreaterThanOrEqual(0)
    expect(guard).toBeLessThan(clearingAttempt)

    // The guard must RETURN: merely logging and falling through would still clear the promise.
    expect(forgetBody.slice(guard, clearingAttempt)).toContain('return')
  })
})
