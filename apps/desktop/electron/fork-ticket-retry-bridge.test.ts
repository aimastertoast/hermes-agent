import type * as ChildProcessAPI from 'node:child_process'
import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'

import { afterEach, expect, test, vi } from 'vitest'

// The property the fix rests on: the retry must NOT queue behind the helper that just
// stalled. The bridge key is derived inside local-gateway-python.ts (the command, the cwd
// and the whole env), so mocking that module away proves nothing - this test drives the
// REAL key derivation and counts the helper processes it spawns.

const observed = vi.hoisted(() => ({ helpers: [] as { env: NodeJS.ProcessEnv }[] }))

vi.mock('node:child_process', async importOriginal => {
  const actual = await importOriginal<typeof ChildProcessAPI>()

  return { ...actual, spawn: (...args: Parameters<typeof actual.spawn>) => {
    const options = (args[2] ?? {}) as { env?: NodeJS.ProcessEnv }

    observed.helpers.push({ env: options.env ?? {} })

    const child = new EventEmitter() as EventEmitter & {
      stdout: PassThrough
      stderr: PassThrough
      stdin: { write: (chunk: string) => boolean, on: (event: string, handler: (...args: unknown[]) => void) => void }
      kill: () => boolean
    }

    child.stdout = new PassThrough()
    child.stderr = new PassThrough()
    child.stdin = { write: () => true, on: () => undefined }
    child.kill = () => true

    // The helper dies at once: the bridge disposes and the pending mint rejects.
    setImmediate(() => child.emit('error', new Error('helper died')))

    return child
  } }
})

import { FORK_TICKET_RETRY_ENV_MARKER, forkCreateRetryingTicketClient } from './fork-ticket-retry'
import type { GatewayEndpoint, GatewayTicketPurpose } from './local-gateway'

const ENDPOINT = { profile_id: 'C:\\hermes', instance_id: 'abc', runtime_protocol: 1 } as unknown as GatewayEndpoint
const PURPOSE = 'interactive' as GatewayTicketPurpose

afterEach(() => {
  observed.helpers.length = 0
})

test('the retry mints through a second helper process, not the one that stalled', async () => {
  const client = forkCreateRetryingTicketClient({
    resolveBackend: async () => ({ command: 'fake-python', kind: 'python', env: { FOO: 'bar' } }),
    cwd: () => 'C:\\hermes',
    // The owner probe is a diagnostic of its own: this test counts TICKET helpers, so
    // the probe is stubbed rather than letting it spawn a third process.
    probeOwner: async () => ({ state: 'unknown' }),
    delayMs: 0
  })

  // Both attempts fail: the fake helper dies on spawn.
  await expect(client(ENDPOINT, PURPOSE)).rejects.toThrow('Gateway ticket bootstrap failed')

  expect(observed.helpers).toHaveLength(2)
  expect(observed.helpers[0].env[FORK_TICKET_RETRY_ENV_MARKER]).toBeUndefined()
  expect(observed.helpers[1].env[FORK_TICKET_RETRY_ENV_MARKER]).toBeTruthy()
})

test('the first attempt alone never starts a second helper', async () => {
  const client = forkCreateRetryingTicketClient({
    resolveBackend: async () => ({ command: 'fake-python', kind: 'python', env: { FOO: 'bar' } }),
    cwd: () => 'C:\\hermes',
    // The owner probe is a diagnostic of its own: this test counts TICKET helpers, so
    // the probe is stubbed rather than letting it spawn a third process.
    probeOwner: async () => ({ state: 'unknown' }),
    delayMs: 0
  })

  await expect(client(ENDPOINT, PURPOSE)).rejects.toThrow('Gateway ticket bootstrap failed')

  // The base attempt fails, the retry fails: two helpers, one per attempt, and no more.
  expect(observed.helpers).toHaveLength(2)
})
