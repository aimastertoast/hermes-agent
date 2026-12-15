"""GET /api/tools/toolsets must not resolve the tool registry on the event loop.

Upstream's route (``hermes_cli/web_routers/tools.py``) resolves every toolset with
``resolve_toolset(name)`` INLINE in an async handler. The first call materializes the
whole tool registry -- 3 656-3 668 tools on this machine, ~2m19s measured on 2026-12-13
(agent.log 17:34:52 -> 17:37:11) -- and because it ran on the event loop, every other
API request to the gateway queued behind it.

The Desktop asks for the toolset list while it boots: the idle rail warm-up calls
``getToolsets`` (``prefetchLandingAgentOverview`` / ``prefetchCapabilitiesInventory``),
so the GUI froze. /api/model/info, /api/config and the toolsets request itself all hit
their client timeouts between 17:34:58 and 17:35:56 (desktop.log), and the window only
reached ``renderer.ready`` at 17:35:53 -- 82.6s after the backend was ready.

The fork's route (``hermes_cli/web_routers/tools_fork.py``) shadows upstream's and runs
upstream's handler on a worker thread with its own event loop, so the registry build
happens off the gateway's loop and the API keeps answering while it runs.

These tests are FORK-OWNED: upstream's file stays byte-identical to upstream.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest


def _stub_toolsets(monkeypatch, resolve) -> None:
    """Pin every helper upstream's route reaches for, so only ``resolve_toolset`` runs."""
    from hermes_cli import platforms, tools_config
    from tools import toolsets

    monkeypatch.setattr(
        tools_config,
        "_get_effective_configurable_toolsets",
        lambda: [("test", "Test", "Test toolset")],
    )
    monkeypatch.setattr(tools_config, "_toolset_configuration_platform", lambda _name: "cli")
    monkeypatch.setattr(toolsets, "_get_platform_tools", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(tools_config, "get_nous_subscription_features", lambda _cfg: {})
    monkeypatch.setattr(tools_config, "_toolset_has_keys", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(tools_config, "gui_toolset_label", lambda label: label)
    monkeypatch.setattr(platforms, "platform_label", lambda _key, fallback: fallback)
    monkeypatch.setattr(toolsets, "resolve_toolset", resolve)


def _client():
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx ships with the repo's dev deps
        pytest.skip("httpx not installed")

    from hermes_cli import web_server

    return httpx, web_server


def test_toolsets_resolution_does_not_block_the_event_loop(monkeypatch):
    """A slow registry build must not stall the gateway's other requests."""
    httpx, web_server = _client()

    started = threading.Event()
    finished = threading.Event()
    release = threading.Event()

    def _slow_resolve(_name):
        # The build the first resolve_toolset() call pays for. It ends when the test
        # releases it, or after the safety bound if the release never comes.
        started.set()
        release.wait(3.0)
        finished.set()
        return []

    _stub_toolsets(monkeypatch, _slow_resolve)

    async def _run():
        transport = httpx.ASGITransport(app=web_server.app)
        headers = {
            web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN,
        }
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=headers
        ) as client:
            slow = asyncio.create_task(client.get("/api/tools/toolsets"))
            try:
                for _ in range(500):
                    if started.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert started.is_set(), "the toolsets request never reached resolve_toolset"
                t0 = time.perf_counter()
                probe = await asyncio.wait_for(client.get("/api/health"), timeout=1.0)
                latency = time.perf_counter() - t0
                # Was the registry build still running when the probe was answered?
                resolved_before_probe = finished.is_set()
            finally:
                release.set()
            toolsets = await asyncio.wait_for(slow, timeout=30)
            return latency, probe.status_code, toolsets.status_code, toolsets.json(), resolved_before_probe

    latency, probe_status, toolsets_status, payload, resolved_before_probe = asyncio.run(_run())

    assert toolsets_status == 200
    assert isinstance(payload, list) and payload and payload[0]["name"] == "test"
    assert not resolved_before_probe, (
        "the toolset resolution had already finished when the probe was answered: "
        "the gateway's event loop was blocked by resolve_toolset instead of serving "
        "the probe while it ran"
    )
    assert latency < 0.5, (
        f"the gateway's event loop was blocked by the toolset resolution: "
        f"/api/health took {latency:.3f}s while resolve_toolset was running"
    )
    assert probe_status in (200, 404), probe_status


def test_the_fork_route_answers_the_shared_path(monkeypatch):
    """The fork's route must win the path (mounted before upstream's router)."""
    httpx, web_server = _client()

    _stub_toolsets(monkeypatch, lambda _name: ["tool-a", "tool-b"])

    async def _run():
        transport = httpx.ASGITransport(app=web_server.app)
        headers = {
            web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN,
        }
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers=headers
        ) as client:
            return await client.get("/api/tools/toolsets")

    response = asyncio.run(_run())

    assert response.status_code == 200
    rows = response.json()
    assert rows and rows[0]["name"] == "test"
    assert rows[0]["tools"] == ["tool-a", "tool-b"]

    # The response came from the FORK's route, not upstream's.
    owners = {
        route.endpoint.__module__
        for route in web_server.app.routes
        if getattr(route, "path", None) == "/api/tools/toolsets"
        and "GET" in getattr(route, "methods", set())
    }
    assert "hermes_cli.web_routers.tools_fork" in owners, owners
