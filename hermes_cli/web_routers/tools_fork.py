"""The fork's ``GET /api/tools/toolsets`` route — FORK-OWNED.

Upstream's route (``hermes_cli/web_routers/tools.py``) resolves every toolset with
``resolve_toolset(name)`` INLINE in an async handler. The first call materializes the
whole tool registry — 3 656-3 668 tools on this machine, ~2m19s measured on 2026-12-13
(agent.log 17:34:52 → 17:37:11) — and because it ran on the gateway's event loop, every
other API request queued behind it.

The Desktop asks for the toolset list while it boots: the idle rail warm-up calls
``getToolsets`` (``prefetchLandingAgentOverview`` / ``prefetchCapabilitiesInventory``).
With the registry build on the event loop the GUI froze — ``/api/model/info``,
``/api/config`` and the toolsets request itself all hit their client timeouts between
17:34:58 and 17:35:56 (desktop.log), and the window only reached ``renderer.ready`` at
17:35:53, 82.6s after the backend was ready.

This router SHADOWS upstream's: it is mounted BEFORE ``_tools_routes.router`` in
``hermes_cli/web_server.py``, and FastAPI resolves a path to the FIRST registered route,
so this one wins ``GET /api/tools/toolsets``.

Upstream's handler is the single source of truth for the response shape; the fork only
changes WHERE it runs. It is driven on a worker thread with its OWN event loop, so the
registry build blocks that thread instead of the gateway's loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from fastapi import APIRouter
from starlette.concurrency import run_in_threadpool

_log = logging.getLogger("hermes_cli.web_server")

router = APIRouter()


def _run_off_loop(coro: Any) -> Any:
    """Drive ``coro`` to completion on a worker thread with its own event loop.

    The coroutine hops into a threadpool of its own (``run_in_threadpool(_read)`` in
    upstream's body) and then does its heavy work — the registry materialization —
    inline. Under ``asyncio.run`` that inline work lands on this thread's loop, not on
    the gateway's.
    """
    return asyncio.run(coro)


@router.get("/api/tools/toolsets")
async def get_toolsets_fork(profile: Optional[str] = None):
    """Upstream's toolset list, resolved off the gateway's event loop."""
    from hermes_cli.web_routers.tools import get_toolsets as upstream_get_toolsets

    started = time.monotonic()
    try:
        result = await run_in_threadpool(lambda: _run_off_loop(upstream_get_toolsets(profile)))
    except Exception:
        _log.exception(
            "GET /api/tools/toolsets: the off-loop resolution failed; falling back to "
            "the gateway's event loop (the registry build will stall other requests)"
        )
        # Upstream's own behaviour, as a last resort: a slow answer beats no answer.
        return await upstream_get_toolsets(profile)

    _log.info(
        "GET /api/tools/toolsets: resolved %d toolset(s) for profile %r in %.1fs "
        "(off the event loop)",
        len(result) if isinstance(result, list) else -1,
        profile,
        time.monotonic() - started,
    )
    return result
