import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { describe, expect, it } from 'vitest'

// main.ts is upstream-owned and over the code-health ratchet's target, so the fork's
// ticket wiring lives in fork-ticket-client.ts and main.ts only hands over what it owns.
// Pin the wiring textually -- a merge that drops the hand-over, or that moves the rule
// back into main.ts, must fail here instead of in the field.

const here = path.dirname(fileURLToPath(import.meta.url))
const MAIN_TS = fs.readFileSync(path.join(here, 'main.ts'), 'utf8')
const CLIENT_TS = fs.readFileSync(path.join(here, 'fork-ticket-client.ts'), 'utf8')

function indexOfOrThrow(haystack: string, needle: string): number {
  const index = haystack.indexOf(needle)

  expect(index, `must contain: ${needle}`).toBeGreaterThanOrEqual(0)

  return index
}

describe('the busy owner marks the boot retryable', () => {
  it('keeps the rule out of main.ts', () => {
    // The rule is what keeps the plugin fan-out (32 sockets at once, on the same pipe) from
    // re-arming a boot it has nothing to do with. main.ts cannot hold it: the file is
    // upstream-owned, over the health ratchet's target, and may only shrink.
    expect(MAIN_TS).not.toContain('shouldMarkBootRetryable')
  })

  it('hands the boot progress and the marker over to the fork client', () => {
    const call = indexOfOrThrow(MAIN_TS, 'configurePythonGatewayTicketClient(createForkGatewayTicketClient({')
    const read = indexOfOrThrow(MAIN_TS, 'readBootProgress: () => bootProgressState')
    const mark = indexOfOrThrow(MAIN_TS, 'markBootRetryable: () => updateBootProgress({ retryable: true })')

    expect(call).toBeGreaterThanOrEqual(0)
    expect(read).toBeGreaterThan(call)
    expect(mark).toBeGreaterThan(read)
  })

  it('applies the purpose-gated rule inside the fork client', () => {
    // The rule is applied where the busy verdict arrives, and only for the boot's own
    // mint: the gate must not be dropped, or an unrelated later failure looks transient.
    const gate = indexOfOrThrow(CLIENT_TS, 'if (shouldMarkBootRetryable(deps.readBootProgress(), failure.purpose)) {')
    const mark = indexOfOrThrow(CLIENT_TS, 'deps.markBootRetryable()')

    expect(mark).toBeGreaterThan(gate)
    expect(CLIENT_TS.slice(gate, mark)).not.toContain('}')
  })
})
