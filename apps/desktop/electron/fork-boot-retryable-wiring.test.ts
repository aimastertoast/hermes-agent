import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { describe, expect, it } from 'vitest'

// main.ts is union-listed, so the fork's delta there cannot carry its own unit test: the
// rule lives in fork-boot-retryable.ts (tested) and this block is the wiring that applies
// it. Pin the wiring textually — a merge that drops the block, or flips the gate so every
// busy owner re-arms the boot, must fail here instead of in the field.

const here = path.dirname(fileURLToPath(import.meta.url))
const MAIN_TS = fs.readFileSync(path.join(here, 'main.ts'), 'utf8')

function indexOfOrThrow(needle: string): number {
  const index = MAIN_TS.indexOf(needle)

  expect(index, `main.ts must contain: ${needle}`).toBeGreaterThanOrEqual(0)

  return index
}

describe('a busy owner marks the boot retryable', () => {
  it('imports the fork rule', () => {
    expect(MAIN_TS).toContain("import { shouldMarkBootRetryable } from './fork-boot-retryable'")
  })

  it('marks the boot retryable through the purpose-gated rule', () => {
    // The rule is what keeps the plugin fan-out (32 sockets at once, on the same pipe) from
    // re-arming a boot it has nothing to do with. Wiring `true` here instead of the rule
    // would make an unrelated later failure look transient.
    const gate = indexOfOrThrow('if (shouldMarkBootRetryable(bootProgressState, failure.purpose)) {')
    const mark = indexOfOrThrow('updateBootProgress({ retryable: true })')

    expect(mark).toBeGreaterThan(gate)
    expect(MAIN_TS.slice(gate, mark)).not.toContain('}')
  })

  it('does it inside the fork ticket client busy-owner callback, not on every failure', () => {
    const configuredClient = indexOfOrThrow('configurePythonGatewayTicketClient(forkCreateRetryingTicketClient({')
    const busyOwner = indexOfOrThrow('onBusyOwner: failure => {')
    const gate = indexOfOrThrow('if (shouldMarkBootRetryable(bootProgressState, failure.purpose)) {')
    const endOfBlock = indexOfOrThrow('}))\nimport crypto from')

    expect(busyOwner).toBeGreaterThan(configuredClient)
    expect(gate).toBeGreaterThan(busyOwner)
    expect(gate).toBeLessThan(endOfBlock)
  })
})
