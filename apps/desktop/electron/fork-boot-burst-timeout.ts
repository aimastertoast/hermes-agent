/**
 * The Desktop's timeout floor for the boot-burst reads — FORK-OWNED.
 *
 * **Why this module exists (fork policy).** The call sites that need a bigger budget live in
 * upstream-owned files (`apps/desktop/src/api/models.ts`, `config.ts`, `toolsets.ts`), and the
 * fork's rule (`tests/hermes_cli/test_fork_merge_policy.py`) is that a fork change on an
 * upstream-owned file must move into a fork-owned module — a changed line there conflicts on
 * every upstream merge, and that conflict aborts both the daily fork sync and the GUI's
 * "Update failed (exit 1)" banner. The transport is the one chokepoint the fork DOES own:
 * `apps/desktop/electron/main.ts` is union-listed, so the fork may add lines there, and every
 * REST call the renderer makes passes through its `fetchJson`.
 *
 * **The bug this fixes.** Upstream fixed the start-up burst by giving it a generous per-call
 * budget (#48504: "Desktop startup fires a burst of read-only data calls the moment the backend
 * passes readiness… so the 15 s default times out a backend that is alive-but-busy"). It
 * applied that budget to most of the burst and missed four call sites:
 *
 * - `/api/model/info` got 5 s (`MODEL_INFO_REQUEST_TIMEOUT_MS` in `models.ts`) while the
 *   backend bounds the same probe at 5.0 s (`_MODEL_INFO_PROBE_BUDGET_S` in
 *   `hermes_cli/web_routers/models.py`). The client budget EQUALS the server budget, so the
 *   client can never win the race: a slow provider endpoint always reads as a timeout.
 * - `/api/config` (the record + issues reads), `/api/tools/toolsets` and
 *   `/api/tools/terminal/backends` got no timeout at all, so they used the generic 30 s.
 *
 * A cold gateway needs much longer than that. The gateway answers "ready" when its HTTP server
 * is listening, but it keeps working inside that same process: on 2026-12-13 the first
 * `/api/tools/toolsets` after a desktop start built the whole tool registry (66 plugins, 3668
 * tools) in the serving process, and `/api/model/info` was finally answered at 17:38:47 — 235 s
 * after the client had given up on it at 17:34:58. Every read queued behind that build timed
 * out, and the GUI came up reporting "Timed out connecting to Hermes backend" for reads the
 * backend was about to answer.
 *
 * **What it does.** For the read-only GETs on the burst paths, the transport deadline is raised
 * to {@link FORK_BOOT_BURST_TIMEOUT_MS}. The server DOES answer these reads — the client was
 * simply giving up first — so waiting turns a spurious failure into a correct answer.
 *
 * **How it stays correct.** The floor is a FLOOR, not a replacement: a caller's own longer
 * budget is kept. It applies only to the listed paths, only to GETs, and only to the paths the
 * burst actually reads — everything else is handed back untouched, by the same object.
 */

/** The read-only paths the start-up burst reads that upstream left on the generic budget. */
export const FORK_BOOT_BURST_PATHS: readonly string[] = [
  '/api/config',
  '/api/config/issues',
  '/api/model/info',
  '/api/tools/terminal/backends',
  '/api/tools/toolsets'
]

/**
 * The floor for those reads, in milliseconds.
 *
 * Sized to outlast a cold gateway (the worst measured wait for a burst read behind the
 * gateway's start-up work was 235 s) while staying under the renderer's boot wait
 * (`BACKEND_BOOT_WAIT_TIMEOUT_MS`, 600 s) — the same relationship the cold-boot gateway ensure
 * keeps (`BOOT_GATEWAY_ENSURE_CLIENT_TIMEOUT_MS` in `fork-boot-budget.ts`).
 */
export const FORK_BOOT_BURST_TIMEOUT_MS = 255_000

export interface ForkRequestOptions {
  method?: string
  timeoutMs?: number
  [key: string]: unknown
}

function pathSegments(pathname: string): string[] {
  return pathname.split('/').filter((segment) => segment.length > 0)
}

/**
 * Whether *pathname* ends with the segments of *candidate*.
 *
 * Segment-aware on purpose: `/api/config/issues` must NOT match `/api/config` (it is its own
 * entry), and `/api/configuration` must not match `/api/config`. A trailing match also covers a
 * profile-scoped or gateway-prefixed variant of the same read (`/api/profiles/default/config`,
 * `/hermes/api/config`) without knowing how the caller scoped it.
 */
function endsWithSegments(pathname: string, candidate: string): boolean {
  const path = pathSegments(pathname)
  const wanted = pathSegments(candidate)

  if (wanted.length > path.length) {
    return false
  }

  const offset = path.length - wanted.length

  return wanted.every((segment, index) => path[offset + index] === segment)
}

/** Whether *pathname* is one of the boot-burst reads the floor covers. */
export function isForkBootBurstPath(pathname: string): boolean {
  return FORK_BOOT_BURST_PATHS.some((candidate) => endsWithSegments(pathname, candidate))
}

/**
 * The request options with the boot-burst floor applied, or the SAME options object when the
 * floor does not apply.
 *
 * Returns a new object — the caller's options are never mutated.
 */
export function withForkBootBurstTimeoutFloor(options: ForkRequestOptions, url: URL): ForkRequestOptions {
  const method = (options.method ?? 'GET').toUpperCase()

  if (method !== 'GET' || !isForkBootBurstPath(url.pathname)) {
    return options
  }

  const current = options.timeoutMs ?? 0

  if (current >= FORK_BOOT_BURST_TIMEOUT_MS) {
    return options
  }

  return { ...options, timeoutMs: FORK_BOOT_BURST_TIMEOUT_MS }
}
