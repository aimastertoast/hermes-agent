import { describe, expect, it, vi } from 'vitest'

import {
  createForkRetryingTicketClient,
  FORK_BUSY_EPISODE_LIMIT_MS,
  FORK_TICKET_ATTEMPT_TIMEOUT_MESSAGE,
  FORK_TICKET_ATTEMPTS_BUDGET_MS,
  FORK_TICKET_MAX_ATTEMPTS,
  FORK_TICKET_PROBE_BUDGET_MS,
  ForkGatewayBusyError,
  isForkRetryableTicketError,
  ownerVerdict
} from './fork-ticket-retry'
import { isStaleLocalGatewayError } from './local-gateway'
import type { GatewayEndpoint, GatewayTicketPurpose } from './local-gateway'

const ENDPOINT = { profile_id: 'C:\\hermes', instance_id: 'abc', runtime_protocol: 1 } as unknown as GatewayEndpoint
const PURPOSE = 'interactive' as GatewayTicketPurpose

/** A request that never answers, like a helper that is stuck behind a saturated pipe. */
function neverAnswers<T>(): Promise<T> {
  return new Promise<T>(() => {})
}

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

  it('keeps the original error when the retry fails with something that is not a ticket failure', async () => {
    // Upstream classifies the error it is handed: the original is a ticket failure, read
    // as a dead owner. The retry's message is not a ticket failure, so handing it over
    // would change which repair upstream picks -- and the fork must not change that.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Invalid local gateway endpoint'))
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0 })
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(retry).toHaveBeenCalledTimes(1)
  })

  it('keeps a permanent ticket failure on the retry, because upstream reads it the same way', async () => {
    // Both messages carry the "Gateway ticket" prefix, so upstream reads them both as a
    // dead owner: the repair the caller picks does not change.
    const failure = new Error('Gateway ticket request too large')
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const retry = vi.fn().mockRejectedValue(failure)
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0 })
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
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

  it('reports what the mint was for, and how long it had been running', async () => {
    // The Desktop logs the reason and drops the rest: without the purpose and the elapsed
    // time there is no way to tell a saturated pipe from a gateway that was still starting.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const onFailure = vi.fn()
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0, onFailure })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(onFailure.mock.calls[0][0]).toMatchObject({ purpose: PURPOSE, endpoint: 'C:\\hermes' })
    expect(onFailure.mock.calls[0][0].elapsedMs).toBeGreaterThanOrEqual(0)
    expect(onFailure.mock.calls[1][0]).toMatchObject({ attempt: 2, purpose: PURPOSE })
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

describe('the fork keeps its chain inside the renderer budget', () => {
  it('leaves room for the renderer own 20 s budget, and for the work in front of it', () => {
    // The renderer bounds one boot mint at RECONNECT_ATTEMPT_TIMEOUT_MS (20 s,
    // src/lib/with-timeout.ts). On 2026-12-15 the fork's chain took 20.4 s and the
    // renderer's timeout fired first, so the boot died with "Hermes couldn't start"
    // while the gateway was alive and answered 8 s later.
    //
    // The 20 s also covers the work main.ts does BEFORE the mint: ensureBackend, and
    // the backend resolve (5.3 s on its own in the boot of 2026-12-14 04:29:56). So the
    // chain gets 14 s and the rest is headroom for that.
    expect(FORK_TICKET_ATTEMPTS_BUDGET_MS + FORK_TICKET_PROBE_BUDGET_MS).toBeLessThanOrEqual(14_000)
  })

  it('spends its budget on attempts, asks the probe once, and settles inside the chain', async () => {
    // The constants above only mean anything if the client composes them this way: every
    // attempt under the attempts budget, ONE probe after the attempts are gone, and a
    // settlement instead of a promise that outlives the caller's own deadline. Scaled
    // values keep the test honest without spending the real 14 s.
    const base = vi.fn().mockReturnValue(neverAnswers<string>())
    const retry = vi.fn().mockReturnValue(neverAnswers<string>())
    const probeOwner = vi.fn().mockResolvedValue({ state: 'busy' })
    const started = Date.now()
    const client = createForkRetryingTicketClient({
      base,
      retry,
      probeOwner,
      delayMs: 0,
      attemptTimeoutMs: 30,
      attemptsBudgetMs: 100,
      probeBudgetMs: 40,
      busyEpisodeLimitMs: 60_000
    })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)

    expect(probeOwner).toHaveBeenCalledTimes(1)
    // attempts budget + probe budget + scheduler slack, measured from the call, not the constants.
    expect(Date.now() - started).toBeLessThanOrEqual(100 + 40 + 60)
  })

  it('abandons an attempt that never answers, so the next one still runs', async () => {
    // The helper answers one request at a time, so a request that is queued behind a
    // saturated pipe never starts. Upstream's bridge waits 10 s from the moment it is
    // ENQUEUED; the fork's deadline is measured from the attempt's own start.
    const base = vi.fn().mockReturnValue(neverAnswers<string>())
    const retry = vi.fn().mockResolvedValue('ticket-from-retry')
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0, attemptTimeoutMs: 20 })

    await expect(client(ENDPOINT, PURPOSE)).resolves.toBe('ticket-from-retry')
    expect(base).toHaveBeenCalledTimes(1)
    expect(retry).toHaveBeenCalledTimes(1)
  })

  it('ends the attempts phase at the budget, instead of starting another attempt', async () => {
    const base = vi.fn().mockReturnValue(neverAnswers<string>())
    const retry = vi.fn().mockReturnValue(neverAnswers<string>())
    const client = createForkRetryingTicketClient({
      base,
      retry,
      delayMs: 0,
      attemptTimeoutMs: 5_000,
      attemptsBudgetMs: 30
    })

    const error = await client(ENDPOINT, PURPOSE).catch((raised: unknown) => raised)

    expect(error).toBeInstanceOf(Error)
    expect((error as Error).message).toBe(FORK_TICKET_ATTEMPT_TIMEOUT_MESSAGE)
    // The message the fork substitutes has to keep the "Gateway ticket" prefix: upstream
    // picks its repair from that prefix (local-gateway.ts:isStaleLocalGatewayError), and
    // dropping it would silently switch the caller to the OTHER repair.
    expect((error as Error).message.startsWith('Gateway ticket')).toBe(true)
    expect(isStaleLocalGatewayError(error)).toBe(true)
    expect(base).toHaveBeenCalledTimes(1)
    expect(retry).not.toHaveBeenCalled()
  })

  it('bounds the probe, so an unanswered probe cannot hold the chain', async () => {
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockReturnValue(neverAnswers())
    const started = Date.now()
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0, probeBudgetMs: 30 })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toThrow('Gateway ticket request timed out')
    expect(Date.now() - started).toBeLessThan(2_000)
  })

  it('gives one mint the first attempt and the retry, and no more', async () => {
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const client = createForkRetryingTicketClient({ base, retry, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toThrow('Gateway ticket request timed out')
    expect(base).toHaveBeenCalledTimes(1)
    expect(retry).toHaveBeenCalledTimes(1)
    expect(FORK_TICKET_MAX_ATTEMPTS).toBe(2)
  })
})

describe('ownerVerdict', () => {
  it('reads a gone pipe as a gone owner', () => {
    expect(ownerVerdict({ state: 'absent' }, ENDPOINT)).toBe('gone')
  })

  it('reads a busy pipe as a busy owner', () => {
    expect(ownerVerdict({ state: 'busy' }, ENDPOINT)).toBe('busy')
  })

  it('reads an unreadable pipe as no information at all', () => {
    expect(ownerVerdict({ state: 'unknown' }, ENDPOINT)).toBe('unknown')
    expect(ownerVerdict({ state: 'denied' }, ENDPOINT)).toBe('unknown')
  })

  it('reads the same instance as the owner we hold a ticket for', () => {
    expect(ownerVerdict({ state: 'alive', instanceId: 'abc' }, ENDPOINT)).toBe('alive')
  })

  it('reads a different instance as a replaced owner', () => {
    expect(ownerVerdict({ state: 'alive', instanceId: 'other' }, ENDPOINT)).toBe('replaced')
  })

  it('does not read a multiplexer as a replacement for a served secondary', () => {
    // A served secondary is minted by the MULTIPLEXER's pipe, so the probe answers for
    // the multiplexer: its instance id is not the endpoint's, and that is not a takeover.
    const served = { ...ENDPOINT, control_home: 'C:\\hermes\\primary' } as unknown as GatewayEndpoint

    expect(ownerVerdict({ state: 'alive', instanceId: 'other' }, served)).toBe('alive')
  })

  it('does not read an unidentified owner as the owner we hold a descriptor for', () => {
    // The identify answer is the only place the probe can learn identity. Without it, the
    // owner may be a RESTARTED gateway, and keeping the descriptor would dial it forever.
    expect(ownerVerdict({ state: 'alive' }, ENDPOINT)).toBe('unknown')
    expect(ownerVerdict({ state: 'alive', instanceId: 'abc' }, { ...ENDPOINT, instance_id: '' } as unknown as GatewayEndpoint)).toBe('unknown')
  })
})

describe('the owner verdict decides what the Desktop does next', () => {
  it('gives up on a gone owner, after the retry it could not answer', async () => {
    // The owner cannot be known to be gone without the retry: the retry comes first, so
    // the recoverable case never pays for the probe's interpreter spawn.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'absent' })
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(retry).toHaveBeenCalledTimes(1)
    expect(probeOwner).toHaveBeenCalledTimes(1)
  })

  it('lets upstream re-ensure when another owner has taken over', async () => {
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'alive', instanceId: 'other' })
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(probeOwner).toHaveBeenCalledTimes(1)
  })

  it('keeps the descriptor when the owner is alive but too busy to answer', async () => {
    // The fault is the gateway's busyness, not its absence. Upstream reads every
    // "Gateway ticket ..." error as a dead owner and retires the descriptor, which is
    // what dropped every plugin connection on 2026-12-14.
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket bootstrap failed'))
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'busy' })
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    const error = await client(ENDPOINT, PURPOSE).catch((raised: unknown) => raised)

    expect(isStaleLocalGatewayError(error)).toBe(false)
    expect(retry).toHaveBeenCalledTimes(1)
  })

  it('tells the caller the owner is alive, so the boot can be retried', async () => {
    // The renderer ends a LOCAL boot failure in the recovery overlay, because upstream
    // reads every local failure as terminal (main.ts:isRetryableRemoteBootFailure). A busy
    // owner is not terminal -- the pipe recovers -- so the caller is told, and it marks the
    // boot retryable instead of showing "Hermes couldn't start" (2026-12-15).
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket bootstrap failed'))
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'busy' })
    const onBusyOwner = vi.fn()
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0, onBusyOwner })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)
    expect(onBusyOwner).toHaveBeenCalledTimes(1)
    // The failure travels with the call: only the boot's own mint (the gateway's
    // WebSocket ticket) may mark the boot retryable, and the plugin fan-out mints on
    // the same pipe.
    expect(onBusyOwner.mock.calls[0][0]).toMatchObject({ purpose: PURPOSE, endpoint: 'C:\\hermes' })
  })

  it('does not tell the caller anything when the owner is gone', async () => {
    // A gone owner takes upstream's forget-and-re-ensure path: there is nothing to retry.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'absent' })
    const onBusyOwner = vi.fn()
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0, onBusyOwner })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(onBusyOwner).not.toHaveBeenCalled()
  })

  it('keeps telling the caller while the owner stays busy inside the window', async () => {
    // The bound is a WINDOW of continuous busyness, not a count of verdicts. The Desktop's
    // plugin fan-out (32 tickets at once, measured 2026-12-15) mints on the same pipe, so a
    // count-based bound would fire inside ONE saturation episode -- and the mints that fell
    // through would take upstream's forget-and-re-ensure path and retire the descriptor of
    // a gateway that was only busy. That is what dropped every plugin connection.
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket bootstrap failed'))
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'busy' })
    const onBusyOwner = vi.fn()
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0, onBusyOwner })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)
    expect(onBusyOwner).toHaveBeenCalledTimes(3)
  })

  it('keeps the descriptor for EVERY mint of one saturated episode', async () => {
    // The regression test for the count-based bound: 32 concurrent mints against one
    // saturated pipe. Not one of them may hand upstream the ORIGINAL error, because
    // upstream reads that as a dead owner and retires the descriptor.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'busy' })
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    const results = await Promise.all(
      Array.from({ length: 32 }, () => client(ENDPOINT, PURPOSE).catch((raised: unknown) => raised))
    )

    expect(results.every(error => error instanceof ForkGatewayBusyError)).toBe(true)
    expect(results.some(error => error === failure)).toBe(false)
  })

  it('keeps the descriptor when the owner answered but the mint still failed', async () => {
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket bootstrap failed'))
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'alive', instanceId: 'abc' })
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    const error = await client(ENDPOINT, PURPOSE).catch((raised: unknown) => raised)

    expect(isStaleLocalGatewayError(error)).toBe(false)
  })

  it('recovers on the retry without asking about the owner at all', async () => {
    // A probe is an interpreter spawn (up to 4.3 s cold) against a renderer budget of 20 s
    // for one plugin ticket. The retry comes first, so the recoverable case pays nothing.
    const base = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const retry = vi.fn().mockResolvedValue('ticket-from-retry')
    const probeOwner = vi.fn()
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).resolves.toBe('ticket-from-retry')
    expect(probeOwner).not.toHaveBeenCalled()
  })

  it('keeps the old behaviour when the probe cannot tell', async () => {
    // No information means the old behaviour stands: the original error is rethrown and
    // upstream retires the descriptor, exactly as it would without the fork.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'unknown' })
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(retry).toHaveBeenCalledTimes(1)
  })

  it('never lets a failing probe become the failure the caller sees', async () => {
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockRejectedValue(new Error('probe exploded'))
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
  })

  it('gives up on a gateway that has been busy for longer than the window', async () => {
    // The busy verdict is information only while the gateway is working through something.
    // A gateway that answers every probe and mints nothing for the whole window is not busy,
    // it is wedged, and upstream's forget-and-re-ensure is the better repair. So the
    // ORIGINAL error travels on, exactly as it would have without the fork.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'busy' })
    const client = createForkRetryingTicketClient({
      base,
      retry,
      probeOwner,
      delayMs: 0,
      busyEpisodeLimitMs: 0
    })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBe(failure)
    expect(probeOwner).toHaveBeenCalledTimes(1)
  })

  it('bounds the busy window above the longest known busy episode', async () => {
    // The window is a safety valve, not a reaction: it has to outlast a gateway that is
    // working through a slow start (the tool registry build took 235 s on 2026-12-13), or
    // it would end the episode mid-build and hand upstream the "Gateway ticket ..." error
    // this module exists to keep away. 300 s is the repo's own adaptive timeout ceiling.
    expect(FORK_BUSY_EPISODE_LIMIT_MS).toBeGreaterThanOrEqual(300_000)
  })

  it('applies that default window when the caller does not inject one', async () => {
    // The floor above only holds if the default is what a client actually gets: two busy
    // verdicts a moment apart are ONE episode, and only a client with an explicit
    // (short) limit gives up on it.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'busy' })
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)
    expect(probeOwner).toHaveBeenCalledTimes(2)
  })

  it('shares one probe across concurrent mints for the same endpoint', async () => {
    // The plugin fan-out mints 32 tickets at once. Without single-flight each failed mint
    // spawns its own interpreter to ask the same saturated pipe the same question.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn().mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockImplementation(
      () => new Promise<{ state: 'busy' }>(resolve => { setTimeout(() => resolve({ state: 'busy' }), 20) })
    )
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    const results = await Promise.all(
      Array.from({ length: 8 }, () => client(ENDPOINT, PURPOSE).catch((raised: unknown) => raised))
    )

    expect(probeOwner).toHaveBeenCalledTimes(1)
    expect(results.every(error => error instanceof ForkGatewayBusyError)).toBe(true)
  })

  it('ends the busy episode once a mint succeeds', async () => {
    // The episode is a RUN of busy verdicts: a gateway that mints again is serving again,
    // and the next busy verdict starts a new episode rather than ending the old one.
    const failure = new Error('Gateway ticket bootstrap failed')
    const base = vi.fn()
      .mockRejectedValueOnce(failure)
      .mockResolvedValueOnce('ticket-from-base')
      .mockRejectedValue(failure)
    const retry = vi.fn().mockRejectedValue(new Error('Gateway ticket request timed out'))
    const probeOwner = vi.fn().mockResolvedValue({ state: 'busy' })
    const client = createForkRetryingTicketClient({ base, retry, probeOwner, delayMs: 0 })

    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)
    await expect(client(ENDPOINT, PURPOSE)).resolves.toBe('ticket-from-base')
    await expect(client(ENDPOINT, PURPOSE)).rejects.toBeInstanceOf(ForkGatewayBusyError)
  })
})
