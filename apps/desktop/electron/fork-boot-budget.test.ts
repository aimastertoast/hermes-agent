import { expect, test } from 'vitest'

import { BACKEND_BOOT_WAIT_TIMEOUT_MS } from '../../shared/src/desktop-wait-budgets'

import {
  BOOT_GATEWAY_ENSURE_ARGS,
  BOOT_GATEWAY_ENSURE_CLIENT_GRACE_MS,
  BOOT_GATEWAY_ENSURE_CLIENT_TIMEOUT_MS,
  BOOT_GATEWAY_ENSURE_TIMEOUT_SECONDS
} from './fork-boot-budget'

// A cold boot after a reboot measured ~142 s here (interpreter warmup + MCP discovery +
// platform start), so the 60 s protocol default killed two boot attempts on
// `starting (deadline)` before the third attached. Boot asks for its own deadline and a
// client deadline that outlives it; pooled dials keep the default, whose budget must fit the
// renderer's dial timeouts.
//
// On 2026-12-14 the same cold boot measured 382 s (default-plugins preflight 67 s + MCP tool
// discovery 86 s for two profiles + platform start 36 s + Telegram connect 18 s + the turn
// warm-up's 70 s), and the 240 s deadline failed the FIRST start of the session at exactly
// +255 s ("hermes gateway ensure produced no result (exit 7)"). The deadline must outlast the
// measured cold boot, and the renderer's boot wait must outlast the client's.
test('the boot ensure asks for its own startup deadline and outlives it inside the renderer boot wait', () => {
  expect(BOOT_GATEWAY_ENSURE_ARGS).toEqual(['--timeout', '480'])
  expect(BOOT_GATEWAY_ENSURE_TIMEOUT_SECONDS).toBe(480)

  // The client waits the protocol deadline plus the same grace the default client uses.
  expect(BOOT_GATEWAY_ENSURE_CLIENT_TIMEOUT_MS).toBe(480_000 + BOOT_GATEWAY_ENSURE_CLIENT_GRACE_MS)

  // The renderer's boot wait must out-wait the boot client's ensure, or it flips to
  // "not connected" and re-drives the boot while the client is still waiting (#63454).
  expect(BOOT_GATEWAY_ENSURE_CLIENT_TIMEOUT_MS).toBeLessThan(BACKEND_BOOT_WAIT_TIMEOUT_MS)
})

test('the boot budgets outlast the cold boot measured after a reboot', () => {
  // The gateway answered "ready" 382 s after the ensure started on 2026-12-14, so a deadline
  // below that always fails the first start of a cold session.
  const MEASURED_COLD_BOOT_MS = 382_000

  expect(BOOT_GATEWAY_ENSURE_TIMEOUT_SECONDS * 1000).toBeGreaterThan(MEASURED_COLD_BOOT_MS)
  expect(BACKEND_BOOT_WAIT_TIMEOUT_MS).toBeGreaterThan(MEASURED_COLD_BOOT_MS)
})
