import { describe, expect, it } from 'vitest'

import { parseOwnerVerdict, probeGatewayOwner } from './fork-ticket-probe'

describe('parseOwnerVerdict', () => {
  it('reads the verdict the probe printed', () => {
    expect(parseOwnerVerdict('{"state":"alive","instance_id":"abc"}')).toEqual({ state: 'alive', instanceId: 'abc' })
    expect(parseOwnerVerdict('{"state":"busy"}')).toEqual({ state: 'busy' })
    expect(parseOwnerVerdict('{"state":"absent"}')).toEqual({ state: 'absent' })
    expect(parseOwnerVerdict('{"state":"denied"}')).toEqual({ state: 'denied' })
  })

  it('reads the last line, so a chatty import cannot hide the verdict', () => {
    expect(parseOwnerVerdict('noise\n{"state":"alive","instance_id":"abc"}\n')).toEqual({
      state: 'alive',
      instanceId: 'abc'
    })
  })

  it('reads nothing as no information at all', () => {
    // "Unknown" is never read as "the owner is gone": a probe that cannot tell must not
    // retire a working gateway's descriptor.
    expect(parseOwnerVerdict('')).toEqual({ state: 'unknown' })
    expect(parseOwnerVerdict('   ')).toEqual({ state: 'unknown' })
    expect(parseOwnerVerdict('not json')).toEqual({ state: 'unknown' })
    expect(parseOwnerVerdict('{"state":"something-else"}')).toEqual({ state: 'unknown' })
    expect(parseOwnerVerdict('{"state":null}')).toEqual({ state: 'unknown' })
  })

  it('drops an instance id that is not a string', () => {
    expect(parseOwnerVerdict('{"state":"alive","instance_id":7}')).toEqual({ state: 'alive' })
  })

  it('reads a draining gateway as an owner that is not serving', () => {
    // The update marker fences the gateway ("Gateway draining (update_paused)"): it still
    // answers the pipe, but it will not mint. Keeping its descriptor would leave the
    // Desktop dialling a gateway that refuses to serve, which is the disconnection the
    // user saw on 2026-12-14.
    expect(parseOwnerVerdict('{"state":"alive","instance_id":"abc","owner_state":"draining"}')).toEqual({
      state: 'absent'
    })
    expect(parseOwnerVerdict('{"state":"alive","owner_state":"failed"}')).toEqual({ state: 'absent' })
  })

  it('keeps a gateway that is serving as the owner it is', () => {
    expect(parseOwnerVerdict('{"state":"alive","instance_id":"abc","owner_state":"ready"}')).toEqual({
      state: 'alive',
      instanceId: 'abc'
    })
    expect(parseOwnerVerdict('{"state":"alive","instance_id":"abc","owner_state":"starting"}')).toEqual({
      state: 'alive',
      instanceId: 'abc'
    })
  })
})

describe('probeGatewayOwner', () => {
  it('reports the verdict the pipe answered with', async () => {
    const owner = await probeGatewayOwner(
      { command: process.execPath },
      process.cwd(),
      'C:\\hermes',
      {
        script: 'console.log(JSON.stringify({state:"alive",instance_id:"abc"}))',
        argv: script => ['-e', script]
      }
    )

    expect(owner).toEqual({ state: 'alive', instanceId: 'abc' })
  })

  it('never throws when the interpreter cannot be run', async () => {
    const owner = await probeGatewayOwner(
      { command: 'hermes-no-such-interpreter.exe' },
      process.cwd(),
      'C:\\hermes'
    )

    expect(owner).toEqual({ state: 'unknown' })
  })

  it('never throws when the probe prints nothing', async () => {
    const owner = await probeGatewayOwner(
      { command: process.execPath },
      process.cwd(),
      'C:\\hermes',
      { script: '', argv: () => ['-e', ''] }
    )

    expect(owner).toEqual({ state: 'unknown' })
  })

  it('reads an expired probe as a busy owner, not as no information', async () => {
    // The whole budget went by without an answer, which is what the pipe's own timeout
    // reports. Reading it as "no information" would send the caller down upstream's
    // forget-and-re-ensure path -- the very bug this probe exists to fix -- because a
    // slow interpreter would then retire a live gateway's descriptor.
    const owner = await probeGatewayOwner(
      { command: process.execPath },
      process.cwd(),
      'C:\\hermes',
      {
        script: 'setTimeout(() => {}, 60000)',
        argv: script => ['-e', script],
        deadlineMs: 300
      }
    )

    expect(owner).toEqual({ state: 'busy' })
  })

  it('is not blocked by a chatty stderr', async () => {
    // Every import's stdout is redirected to stderr, and a pipe nobody reads fills up and
    // blocks the child: the probe would burn its whole deadline and report `busy`, which
    // the caller reads as "the owner is alive but slow" and keeps its descriptor.
    const owner = await probeGatewayOwner(
      { command: process.execPath },
      process.cwd(),
      'C:\\hermes',
      {
        script: 'const chunk = "x".repeat(8192); for (let i = 0; i < 40; i += 1) process.stderr.write(chunk); console.log(JSON.stringify({state:"alive",instance_id:"abc"}))',
        argv: script => ['-e', script],
        deadlineMs: 10_000
      }
    )

    expect(owner).toEqual({ state: 'alive', instanceId: 'abc' })
  })
})
