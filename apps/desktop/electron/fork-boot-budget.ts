/**
 * The Desktop's cold-boot budget for `hermes gateway ensure` — FORK-OWNED.
 *
 * `hermes gateway ensure` answers with a protocol verdict inside its own startup
 * deadline: `--timeout` defaults to 60 s (hermes_cli/gateway_runtime.py
 * DEFAULT_ENSURE_TIMEOUT). A cold boot after a reboot measured ~142 s on Windows
 * (interpreter warmup + MCP discovery + platform start), so two boot attempts died
 * on `starting (deadline)` before a third attached: ~2m15s of dead retries.
 *
 * The 240 s deadline that answered that case failed the FIRST start of the next cold
 * session on 2026-12-14: the gateway answered "ready" 382 s after the ensure started
 * (default-plugins preflight 67 s + MCP tool discovery 86 s for two profiles + platform
 * start 36 s + Telegram connect 18 s + the turn warm-up's 70 s), and the client killed the
 * ensure at exactly +255 s with "hermes gateway ensure produced no result (exit 7)".
 * The deadline now outlives the measured cold boot with room to spare.
 *
 * The boot path therefore asks for its own hard deadline and waits it out. Pooled
 * dials keep the 60 s default, whose budget has to fit the renderer's dial
 * timeouts.
 *
 * FORK-OWNED: `apps/desktop/electron/main.ts` is upstream's file, and the fork's
 * delta on an upstream-owned file must stay a PURE INSERTION — the union merge
 * driver keeps both sides of such a file, so a changed line would survive next to
 * upstream's version of it. The numbers live here so main.ts only gains lines.
 */

/** The boot ensure's own startup deadline, in seconds. */
export const BOOT_GATEWAY_ENSURE_TIMEOUT_SECONDS = 480

/** The grace the client adds on top of the protocol deadline before it kills the child. */
export const BOOT_GATEWAY_ENSURE_CLIENT_GRACE_MS = 15_000

/** The extra CLI flags the boot ensure needs: its own `--timeout`. */
export const BOOT_GATEWAY_ENSURE_ARGS: readonly string[] = [
  '--timeout',
  String(BOOT_GATEWAY_ENSURE_TIMEOUT_SECONDS)
]

/** The client deadline for the boot ensure: its own protocol deadline plus the grace. */
export const BOOT_GATEWAY_ENSURE_CLIENT_TIMEOUT_MS =
  BOOT_GATEWAY_ENSURE_TIMEOUT_SECONDS * 1000 + BOOT_GATEWAY_ENSURE_CLIENT_GRACE_MS
