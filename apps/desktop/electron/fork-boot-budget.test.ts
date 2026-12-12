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
test('the boot ensure asks for its own startup deadline and outlives it inside the renderer boot wait', () => {
  expect(BOOT_GATEWAY_ENSURE_ARGS).toEqual(['--timeout', '240'])
  expect(BOOT_GATEWAY_ENSURE_TIMEOUT_SECONDS).toBe(240)

  // The client waits the protocol deadline plus the same grace the default client uses.
  expect(BOOT_GATEWAY_ENSURE_CLIENT_TIMEOUT_MS).toBe(240_000 + BOOT_GATEWAY_ENSURE_CLIENT_GRACE_MS)

  // The renderer's boot wait must out-wait the boot client's ensure, or it flips to
  // "not connected" and re-drives the boot while the client is still waiting (#63454).
  expect(BOOT_GATEWAY_ENSURE_CLIENT_TIMEOUT_MS).toBeLessThan(BACKEND_BOOT_WAIT_TIMEOUT_MS)
})
