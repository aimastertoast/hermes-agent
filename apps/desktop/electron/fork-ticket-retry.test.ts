import { describe, expect, it, vi } from 'vitest'

import { createForkRetryingTicketClient, isForkRetryableTicketError } from './fork-ticket-retry'
import type { GatewayEndpoint, GatewayTicketPurpose } from './local-gateway'

const ENDPOINT = { profile_id: 'C:\\hermes', instance_id: 'abc', runtime_protocol: 1 } as unknown as GatewayEndpoint
const PURPOSE = 'interactive' as GatewayTicketPurpose

describe('isForkRetryableTicketError', () => {
  it('accepts the Windows ticket-helper failure family', () => {
    // Every failure mode the Windows helper has reaches the caller with one of these
    // messages (local-gateway-python.ts): a queue deadline, a dead helper, a pipe that
    // was momentarily unavailable.
    expect(isForkRetryableTicketError(new Error('Gateway ticket request timed out'))).toBe(true)
    expect(isForkRetryableTicketError(new Error('Gateway ticket bootstrap failed'))).toBe(true)
  })

  it('rejects a failure that is not a ticket failure', () => {
    expect(isForkRetryableTicketError(new Error('Invalid local gateway endpoint'))).toBe(false)
    expect(isForkRetryableTicketError(new Error('Gateway draining (update_paused)'))).toBe(false)
    expect(isForkRetryableTicketError(undefined)).toBe(false)
  })

  it('rejects the retirement signal, which is upstream refusing to mint on purpose', () => {
    // local-gateway-python.ts throws this when closeGatewayTicketBridges() retired the
    // helper set mid-call. Retrying it would mint on a bridge the close just retired,
    // and nothing would close that bridge afterwards.
    expect(isForkRetryableTicketError(new Error('Gateway ticket runtime changed; retry connection'))).toBe(false)
  })

  it('rejects the permanent failures a retry cannot fix', () => {
    // The helper cannot mint without an interpreter, and a request that does not fit
    // the pipe will not fit on the retry either.
    expect(isForkRetryableTicketError(new Error('Gateway ticket request too large'))).toBe(false)
    expect(isForkRetryableTicketError(new Error('Gateway ticket bootstrap requires the installed Hermes Python runtime'))).toBe(false)
    expect(isForkRetryableTicketError(new Error('Gateway ticket bootstrap could not resolve the installed Hermes Python runtime: launcher exited 1'))).toBe(false)
  })
})

describe('createForkRetryingTicketClient', () => {
  it('returns the ticket when a transient mint failure recovers on the retry', async () => {
    // The live owner recovered 840 ms after a mint failed on 2026-12-13; the Desktop read
    // that as "the owner is gone" and re-ran the whole boot (26-70 s) for nothing.
    const base = vi.fn().mockRejectedValueOnce(new Error('Gateway ticket request timed out'))
    const retry = vi.fn().mockResolvedValue('ticket-from-retry')

    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).resolves.toBe('ticket-from-retry')
    expect(base).toHaveBeenCalledTimes(1)
    expect(retry).toHaveBeenCalledTimes(1)
  })

  it('does not retry a failure that is not a ticket failure', async () => {
    const failure = new Error('Invalid local gateway endpoint')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn()
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0 })
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(base).toHaveBeenCalledTimes(1)
    expect(retry).not.toHaveBeenCalled()
  })

  it('does not retry the retirement signal', async () => {
    const failure = new Error('Gateway ticket runtime changed; retry connection')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn()
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0 })
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(retry).not.toHaveBeenCalled()
  })

  it('rethrows the original error when the retry also fails', async () => {
    // A genuinely dead owner must still take upstream's forget-and-re-ensure path, so the
    // caller has to see the same error class it would have seen without the fork.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0 })
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(retry).toHaveBeenCalledTimes(1)
  })

  it('falls back to the base client when no separate retry client is given', async () => {
    const base = vi.fn()
      .mockRejectedValueOnce(new Error('Gateway ticket request timed out'))
      .mockResolvedValueOnce('ticket-from-base')
    const client = createForkRetryingTicketClient({ base, delayMs: 0 })
    await expect(client(ENDPOINT, PURPOSE)).resolves.toBe('ticket-from-base')
    expect(base).toHaveBeenCalledTimes(2)
  })

  it('reports the failure and its reason, which the Desktop logs nowhere today', async () => {
    const reason = 'ticket_failed'
    const failure = Object.assign(new Error('Gateway ticket bootstrap failed'), { reason })
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const onFailure = vi.fn()
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0, onFailure })
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(onFailure).toHaveBeenCalledTimes(2)
    expect(onFailure.mock.calls[0][0]).toMatchObject({ message: 'Gateway ticket bootstrap failed', reason, attempt: 1 })
    expect(onFailure.mock.calls[1][0]).toMatchObject({ attempt: 2 })
  })

  it('keeps the original error when the reporter itself throws', async () => {
    // The reporter is observability. If it throws, the caller must still see the ticket
    // failure, or upstream stops recognising it as a stale owner and the connection
    // stays stuck on a dead descriptor.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const client = createForkRetryingTicketClient({
      base,
      retry,
      delayMs: 0,
      onFailure: () => { throw new Error('reporter exploded') }
    })
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
  })

  it('waits before the retry, so a helper that is still busy is not asked again at once', async () => {
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const started = Date.now()
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 60 })
    await expect(client(ENDPOINT, PURPOSE)).rejects.toThrow('Gateway ticket request timed out')
    expect(Date.now() - started).toBeGreaterThanOrEqual(50)
  })
})
