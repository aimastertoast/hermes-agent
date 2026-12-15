import { beforeEach, describe, expect, it, vi } from 'vitest'

const gatewayClient = vi.fn()
const resolver = vi.fn()
const ticketRuntimeFor = vi.fn()
const mintGatewayTicketWithPython = vi.fn()

vi.mock('./local-gateway-python', () => ({
  createGatewayTicketResolver: (...args: unknown[]) => resolver(...args),
  mintGatewayTicketWithPython: (...args: unknown[]) => mintGatewayTicketWithPython(...args),
  ticketRuntimeFor: (...args: unknown[]) => ticketRuntimeFor(...args)
}))

import { FORK_TICKET_RETRY_ENV_MARKER, FORK_TICKET_RETRY_HELPER_POOL_SIZE, forkCreateRetryingTicketClient } from './fork-ticket-retry'
import type { GatewayEndpoint, GatewayTicketPurpose } from './local-gateway'

const ENDPOINT = { profile_id: 'C:\\hermes', instance_id: 'abc', runtime_protocol: 1 } as unknown as GatewayEndpoint
const PURPOSE = 'interactive' as GatewayTicketPurpose

describe('forkCreateRetryingTicketClient', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    resolver.mockReturnValue(gatewayClient)
    gatewayClient.mockResolvedValue('ticket-1')
    ticketRuntimeFor.mockResolvedValue({ command: 'python.exe', env: { FOO: 'bar' } })
    mintGatewayTicketWithPython.mockResolvedValue('ticket-2')
  })

  it('mints through the configured resolver first', async () => {
    const client = forkCreateRetryingTicketClient({
      resolveBackend: async () => ({ command: 'python.exe', kind: 'python', env: {} }),
      cwd: () => 'C:\\hermes',
      // The owner probe is a diagnostic of its own; stubbing it keeps this test to the
      // ticket helpers it is about.
      probeOwner: async () => ({ state: 'unknown' })
    })

    await expect(client(ENDPOINT, PURPOSE)).resolves.toBe('ticket-1')
    expect(gatewayClient).toHaveBeenCalledTimes(1)
    expect(mintGatewayTicketWithPython).not.toHaveBeenCalled()
  })

  it('retries on a SEPARATE helper, so a wedged first helper cannot starve the retry', async () => {
    // The Windows helper answers one request at a time. A retry on the same helper would
    // queue behind whatever already stalled it; a distinct bridge key is a distinct
    // helper process, so the retry is answered by a fresh one.
    gatewayClient.mockRejectedValueOnce(new Error('Gateway ticket request timed out'))

    const client = forkCreateRetryingTicketClient({
      resolveBackend: async () => ({ command: 'python.exe', kind: 'python', env: {} }),
      cwd: () => 'C:\\hermes',
      // The owner probe is a diagnostic of its own; stubbing it keeps this test to the
      // ticket helpers it is about.
      probeOwner: async () => ({ state: 'unknown' })
    })

    await expect(client(ENDPOINT, PURPOSE)).resolves.toBe('ticket-2')

    expect(mintGatewayTicketWithPython).toHaveBeenCalledTimes(1)
    const [backend, cwd, endpoint, purpose] = mintGatewayTicketWithPython.mock.calls[0] as [any, string, any, any]
    expect(backend.command).toBe('python.exe')
    expect(backend.env[FORK_TICKET_RETRY_ENV_MARKER]).toBeTruthy()
    expect(cwd).toBe('C:\\hermes')
    expect(endpoint).toBe(ENDPOINT)
    expect(purpose).toBe(PURPOSE)
  })

  it('does not touch the retry helper when the first mint succeeds', async () => {
    const client = forkCreateRetryingTicketClient({
      resolveBackend: async () => ({ command: 'python.exe', kind: 'python', env: {} }),
      cwd: () => 'C:\\hermes',
      // The owner probe is a diagnostic of its own; stubbing it keeps this test to the
      // ticket helpers it is about.
      probeOwner: async () => ({ state: 'unknown' })
    })

    await expect(client(ENDPOINT, PURPOSE)).resolves.toBe('ticket-1')
    expect(mintGatewayTicketWithPython).not.toHaveBeenCalled()
  })

  it('rotates the retry over a bounded pool of helpers', async () => {
    // The bridge key includes the whole env, so every distinct marker is another long-lived
    // python helper for as long as the app runs. A unique marker per attempt would strand one
    // helper per failed mint cycle — the very cycle this fix exists for.
    gatewayClient.mockRejectedValue(new Error('Gateway ticket request timed out'))
    mintGatewayTicketWithPython.mockRejectedValue(new Error('Gateway ticket request timed out'))

    const client = forkCreateRetryingTicketClient({
      resolveBackend: async () => ({ command: 'python.exe', kind: 'python', env: {} }),
      cwd: () => 'C:\\hermes',
      probeOwner: async () => ({ state: 'unknown' }),
      delayMs: 0
    })

    for (let cycle = 0; cycle < FORK_TICKET_RETRY_HELPER_POOL_SIZE + 2; cycle += 1) {
      await client(ENDPOINT, PURPOSE).catch(() => undefined)
    }

    const markers = new Set(
      mintGatewayTicketWithPython.mock.calls.map(
        call => ((call[0] as { env?: NodeJS.ProcessEnv }).env)?.[FORK_TICKET_RETRY_ENV_MARKER]
      )
    )

    expect(markers.size).toBe(FORK_TICKET_RETRY_HELPER_POOL_SIZE)
  })
})
