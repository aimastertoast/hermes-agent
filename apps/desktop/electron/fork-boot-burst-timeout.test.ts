import { expect, test } from 'vitest'

import { BACKEND_BOOT_WAIT_TIMEOUT_MS } from '../../shared/src/desktop-wait-budgets'

import {
  FORK_BOOT_BURST_PATHS,
  FORK_BOOT_BURST_TIMEOUT_MS,
  isForkBootBurstPath,
  withForkBootBurstTimeoutFloor
} from './fork-boot-burst-timeout'

const url = (path: string) => new URL(`http://127.0.0.1:57570${path}`)

// The Desktop's start-up burst reads the config, the model info, the toolset catalog and the
// terminal backends. Upstream gave that burst a generous per-call budget (#48504) but missed
// four call sites: `/api/model/info` (5 s — below the backend's OWN 5.0 s probe budget, so it can
// never win the race), `/api/config` (record + issues), `/api/tools/toolsets` and
// `/api/tools/terminal/backends` (all still on the generic 30 s). Those files are upstream-owned
// and the fork may not edit them, so the floor lives at the transport chokepoint instead.
test('the floored paths are exactly the boot-burst reads upstream left on the generic budget', () => {
  expect([...FORK_BOOT_BURST_PATHS].sort()).toEqual([
    '/api/config',
    '/api/config/issues',
    '/api/model/info',
    '/api/tools/terminal/backends',
    '/api/tools/toolsets'
  ])
})

// The floor has to outlast a COLD gateway: on this machine the first `/api/model/info` after a
// desktop start was answered 235 s after the client had already given up, because the gateway
// was still building its tool registry inside the serving process. It must also stay under the
// renderer's boot wait, or the boot flips to "not connected" and re-drives itself.
test('the floor covers a cold gateway and still fits inside the renderer boot wait', () => {
  expect(FORK_BOOT_BURST_TIMEOUT_MS).toBeGreaterThanOrEqual(240_000)
  expect(FORK_BOOT_BURST_TIMEOUT_MS).toBeLessThan(BACKEND_BOOT_WAIT_TIMEOUT_MS)
})

test('a boot-burst read gets the floor even when the caller asked for less', () => {
  expect(withForkBootBurstTimeoutFloor({ timeoutMs: 5_000 }, url('/api/model/info')).timeoutMs).toBe(
    FORK_BOOT_BURST_TIMEOUT_MS
  )
  expect(withForkBootBurstTimeoutFloor({ timeoutMs: 30_000 }, url('/api/tools/toolsets')).timeoutMs).toBe(
    FORK_BOOT_BURST_TIMEOUT_MS
  )
  expect(withForkBootBurstTimeoutFloor({}, url('/api/config')).timeoutMs).toBe(FORK_BOOT_BURST_TIMEOUT_MS)
})

test("a caller's own longer budget is never lowered", () => {
  expect(withForkBootBurstTimeoutFloor({ timeoutMs: 300_000 }, url('/api/config')).timeoutMs).toBe(300_000)
})

test('a read outside the burst is left exactly as it was', () => {
  const options = { timeoutMs: 30_000 }
  const floored = withForkBootBurstTimeoutFloor(options, url('/api/sessions'))

  // The same object, untouched: the floor is surgical, not a blanket raise.
  expect(floored).toBe(options)
  expect(floored.timeoutMs).toBe(30_000)
})

test('the query string does not change the match', () => {
  expect(isForkBootBurstPath('/api/config')).toBe(true)
  expect(withForkBootBurstTimeoutFloor({}, url('/api/config?include_defaults=false')).timeoutMs).toBe(
    FORK_BOOT_BURST_TIMEOUT_MS
  )
})

test('a gateway-prefixed variant of the same read still matches', () => {
  // A remote backend's base URL can carry a path prefix, so the same read arrives as
  // /hermes/api/config rather than /api/config.
  expect(withForkBootBurstTimeoutFloor({}, url('/hermes/api/config')).timeoutMs).toBe(
    FORK_BOOT_BURST_TIMEOUT_MS
  )
})

test('the profile scope rides in the query string, not in the path', () => {
  // /api/config is the only config route (hermes_cli/web_routers/config_env.py); a profile is
  // selected with ?profile=, so there is no /api/profiles/<name>/config to match.
  expect(withForkBootBurstTimeoutFloor({}, url('/api/config?profile=bobby')).timeoutMs).toBe(
    FORK_BOOT_BURST_TIMEOUT_MS
  )
  expect(isForkBootBurstPath('/api/profiles/default/config')).toBe(false)
})

test('a path that merely reads the same does not match', () => {
  expect(isForkBootBurstPath('/api/configuration')).toBe(false)
  expect(isForkBootBurstPath('/api/model/options')).toBe(false)
  expect(isForkBootBurstPath('/api/tools')).toBe(false)
  expect(isForkBootBurstPath('/api/config/issues/extra')).toBe(false)
})

test('a write to a floored path is not floored', () => {
  const options = { method: 'PUT', timeoutMs: 30_000 }
  const floored = withForkBootBurstTimeoutFloor(options, url('/api/config'))

  expect(floored).toBe(options)
  expect(floored.timeoutMs).toBe(30_000)
})
