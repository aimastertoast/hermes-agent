"""Hermes' lazy-MCP manifest floor must survive upstream touching the same code.

Upstream persists every MCP server's tool manifest so the next startup can
register the server's tools WITHOUT spawning it -- the ``mcp_servers.<name>.lazy``
path. The manifest carries the TTL the server advertised, and a server that
answers ``ttlMs: 0`` makes upstream's ``get_cached_entry`` treat the entry as
expired the instant it is written, so the lazy path falls back to an EAGER
connect on every boot and the operator's ``lazy: true`` never engages.

That fallback is what a slow-starting stdio server costs at boot:
play-store-mcp registers 117 fastmcp tools at import (~13 s measured 2026-12-13),
so the eager path held the gateway start for ~20 s (the default profile's MCP
discovery took 32.29 s on the 2026-12-13 cold boot and the play-store connect
was its tail).

The floor travels as a runtime swap of an upstream-owned module's global -- the
same shape as the SSE event-size floor -- so an upstream rewrite of
``tools/mcp/schema.py`` cannot turn it into a merge conflict.

Only servers marked ``lazy: true`` are affected: upstream's ``get_cached_entry``
has exactly one caller, the lazy registration path.
"""

from __future__ import annotations

import asyncio
import importlib
import threading
import types

import pytest

from tools.mcp import schema
from tools.mcp.fork_lazy_cache import (
    apply_lazy_cache_ttl_floor,
    apply_lazy_live_tools_floor,
    apply_lazy_stdio_protocol_floor,
)

FINGERPRINT = "abc123"


def _upstream_lookup():
    """Upstream's own ``get_cached_entry``, unwrapped from the fork's floor."""
    return getattr(
        schema.get_cached_entry, "_hermes_lazy_floor_original", schema.get_cached_entry
    )


def _fake_schema(entries: dict) -> types.SimpleNamespace:
    """A stand-in for ``tools.mcp.schema`` with upstream's lookup shape."""
    return types.SimpleNamespace(
        _load_all=lambda: entries,
        get_cached_entry=_upstream_lookup(),
    )


def _entry(ttl_ms=None, fingerprint: str = FINGERPRINT) -> dict:
    entry = {"fingerprint": fingerprint, "tools": [{"name": "search"}], "utility_tools": []}
    if ttl_ms is not None:
        entry["ttl_ms"] = ttl_ms
        entry["written_at"] = 0.0
    return entry


def test_upstream_rejects_a_zero_ttl_manifest():
    """The root cause, pinned: a server that advertises ``ttlMs: 0`` makes the
    manifest it just wrote look expired, so the lazy path can never use it."""
    fake = _fake_schema({"playstore": _entry(ttl_ms=0)})

    assert fake.get_cached_entry("playstore", FINGERPRINT) is None


def test_the_floor_trusts_a_zero_ttl_manifest():
    """With the floor the same manifest is usable, so a lazy server does not
    have to spawn at boot."""
    fake = _fake_schema({"playstore": _entry(ttl_ms=0)})

    assert apply_lazy_cache_ttl_floor(fake) is True

    entry = fake.get_cached_entry("playstore", FINGERPRINT)
    assert entry is not None
    assert entry["tools"][0]["name"] == "search"


def test_the_floor_still_honours_a_real_ttl():
    """A server that advertises a real TTL keeps upstream's answer: the floor
    must not resurrect an expired manifest."""
    fake = _fake_schema({"cloudflare": _entry(ttl_ms=300000)})

    assert apply_lazy_cache_ttl_floor(fake) is True

    assert fake.get_cached_entry("cloudflare", FINGERPRINT) is None


def test_the_floor_ignores_a_changed_fingerprint():
    """The config fingerprint is the guard that matters: change the command or
    the tool filters and the manifest no longer matches."""
    fake = _fake_schema({"playstore": _entry(ttl_ms=0, fingerprint="other")})

    assert apply_lazy_cache_ttl_floor(fake) is True

    assert fake.get_cached_entry("playstore", FINGERPRINT) is None


def test_the_floor_is_idempotent():
    """Applying the floor twice must not stack wrappers."""
    fake = _fake_schema({"playstore": _entry(ttl_ms=0)})

    assert apply_lazy_cache_ttl_floor(fake) is True
    assert apply_lazy_cache_ttl_floor(fake) is False

    assert fake.get_cached_entry("playstore", FINGERPRINT) is not None


def test_the_floor_survives_an_upstream_rename():
    """An upstream rename leaves the cache lookup untouched instead of raising."""
    fake = types.SimpleNamespace(_load_all=dict)

    assert apply_lazy_cache_ttl_floor(fake) is False


def test_importing_the_connection_module_applies_the_floor():
    """The wiring: ``tools.mcp.manager`` imports ``tools.mcp.connection`` before
    any server is registered, so the swap has to be in place by then."""
    importlib.import_module("tools.mcp.connection")

    assert getattr(schema.get_cached_entry, "_hermes_lazy_floor", False) is True


def _fake_store(
    *,
    lazy_configs=None,
    lazy_fingerprints=None,
    connect_errors=None,
):
    return types.SimpleNamespace(
        lock=threading.Lock(),
        lazy_configs=dict(lazy_configs or {}),
        lazy_fingerprints=dict(lazy_fingerprints or {}),
        connect_errors=dict(connect_errors or {}),
    )


def _fake_live_schema(entries: dict, *, live_result=None):
    calls = []

    def _orig_live(name: str, *, include_runtime: bool = True):
        calls.append((name, include_runtime))
        return live_result

    return (
        types.SimpleNamespace(
            _load_all=lambda: entries,
            get_cached_entry=_upstream_lookup(),
            get_live_mcp_server_tools=_orig_live,
            format_mcp_tool_rows=schema.format_mcp_tool_rows,
            config_fingerprint=schema.config_fingerprint,
        ),
        calls,
    )


def test_live_tools_floor_prefers_live_result():
    """Live connected servers take precedence over cached lazy manifests."""
    live = {"tools": [{"name": "live_tool", "description": "from runtime", "schema_chars": 42}]}
    fake, calls = _fake_live_schema({"playstore": _entry(ttl_ms=0)}, live_result=live)
    store = _fake_store(
        lazy_configs={"playstore": {"command": "playstore-mcp", "lazy": True}},
        lazy_fingerprints={"playstore": FINGERPRINT},
    )

    assert apply_lazy_live_tools_floor(fake, store=store, resolve_server_key=lambda n: n) is True
    assert fake.get_live_mcp_server_tools("playstore") is live
    assert calls == [("playstore", True)]


def test_live_tools_floor_respects_include_runtime_false():
    """Explicit ``include_runtime=False`` must not fall back to the lazy cache."""
    fake, calls = _fake_live_schema({"playstore": _entry(ttl_ms=0)}, live_result=None)
    store = _fake_store(
        lazy_configs={"playstore": {"command": "playstore-mcp", "lazy": True}},
        lazy_fingerprints={"playstore": FINGERPRINT},
    )

    assert apply_lazy_live_tools_floor(fake, store=store, resolve_server_key=lambda n: n) is True
    assert fake.get_live_mcp_server_tools("playstore", include_runtime=False) is None
    assert calls == [("playstore", False)]


def test_live_tools_floor_serves_lazy_cached_tools_including_zero_ttl():
    """A registered lazy server with a cached manifest serves formatted rows on non-refresh probes."""
    entry = {
        "fingerprint": FINGERPRINT,
        "ttl_ms": 0,
        "written_at": 0.0,
        "tools": [
            {
                "name": "search",
                "description": "Search apps",
                "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                "annotations": {"readOnlyHint": True},
            },
            {"not": "a tool"},
        ],
    }
    fake, _ = _fake_live_schema({"playstore": entry}, live_result=None)
    store = _fake_store(
        lazy_configs={"playstore": {"command": "playstore-mcp", "lazy": True}},
        lazy_fingerprints={"playstore": FINGERPRINT},
    )

    # Apply TTL floor to get_cached_entry first, then live-tools floor with the fake store.
    ttl_only = types.SimpleNamespace(_load_all=fake._load_all, get_cached_entry=fake.get_cached_entry)
    assert apply_lazy_cache_ttl_floor(ttl_only) is True
    fake.get_cached_entry = ttl_only.get_cached_entry
    assert apply_lazy_live_tools_floor(fake, store=store, resolve_server_key=lambda n: n) is True

    result = fake.get_live_mcp_server_tools("playstore")
    assert result is not None
    assert len(result["tools"]) == 1
    row = result["tools"][0]
    assert row["name"] == "search"
    assert row["description"] == "Search apps"
    assert row["schema_chars"] > 0
    assert row["annotations"] == {"readOnlyHint": True}


def test_live_tools_floor_returns_none_for_eager_error_or_oauth():
    """Eager/unregistered servers, errored servers, and OAuth servers get None."""
    fake, _ = _fake_live_schema({"srv": _entry(ttl_ms=None)}, live_result=None)
    store = _fake_store(
        lazy_configs={
            "errored": {"command": "x", "lazy": True},
            "oauth_srv": {"url": "https://example.com", "auth": "OAuth", "lazy": True},
            "no_fp": {"command": "y", "lazy": True},
        },
        lazy_fingerprints={
            "errored": FINGERPRINT,
            "oauth_srv": FINGERPRINT,
        },
        connect_errors={"errored": "boom"},
    )
    assert apply_lazy_live_tools_floor(fake, store=store, resolve_server_key=lambda n: n) is True

    assert fake.get_live_mcp_server_tools("eager_or_unknown") is None
    assert fake.get_live_mcp_server_tools("errored") is None
    assert fake.get_live_mcp_server_tools("oauth_srv") is None
    assert fake.get_live_mcp_server_tools("no_fp") is None


def test_live_tools_floor_is_idempotent_and_survives_upstream_renames():
    """Applying twice does not stack; missing required attributes returns False."""
    fake, _ = _fake_live_schema({"playstore": _entry(ttl_ms=None)}, live_result=None)
    store = _fake_store()

    assert apply_lazy_live_tools_floor(fake, store=store, resolve_server_key=lambda n: n) is True
    assert apply_lazy_live_tools_floor(fake, store=store, resolve_server_key=lambda n: n) is False

    for incomplete in (
        types.SimpleNamespace(),
        types.SimpleNamespace(get_live_mcp_server_tools=lambda name, *, include_runtime=True: None),
        types.SimpleNamespace(
            get_live_mcp_server_tools=lambda name, *, include_runtime=True: None,
            format_mcp_tool_rows=schema.format_mcp_tool_rows,
        ),
    ):
        assert apply_lazy_live_tools_floor(incomplete) is False


def _make_fake_conn_and_task(cfg: dict, name: str = "playstore"):
    calls = []

    class FakeMCPServerTask:
        def __init__(self, srv_name: str, config: dict):
            self.name = srv_name
            self._config = config

        async def _negotiate_session(self, session, connect_timeout: float):
            calls.append(("original", connect_timeout))
            return await session.discover()

    conn_mod = types.SimpleNamespace(MCPServerTask=FakeMCPServerTask)
    task = FakeMCPServerTask(name, cfg)
    return conn_mod, task, calls


def _fake_session():
    session_calls = []

    class FakeSession:
        async def discover(self):
            session_calls.append("discover")
            return {"mode": "discover"}

        async def initialize(self):
            session_calls.append("initialize")
            return {"mode": "initialize"}

    return FakeSession(), session_calls


def test_stdio_protocol_floor_skips_discover_on_cached_zero_ttl():
    """Stdio servers without explicit protocol skip server/discover when cached ttl_ms<=0 matches."""
    cfg = {"command": "playstore-mcp", "args": []}
    fp = schema.config_fingerprint(cfg)
    fake_schema = types.SimpleNamespace(
        _load_all=lambda: {"playstore": _entry(ttl_ms=0, fingerprint=fp)},
        config_fingerprint=schema.config_fingerprint,
    )
    conn_mod, task, orig_calls = _make_fake_conn_and_task(cfg, "playstore")
    session, session_calls = _fake_session()

    assert apply_lazy_stdio_protocol_floor(conn_mod=conn_mod, schema_mod=fake_schema) is True
    result = asyncio.run(task._negotiate_session(session, 5.0))

    assert result == {"mode": "initialize"}
    assert session_calls == ["initialize"]
    assert orig_calls == []


@pytest.mark.parametrize(
    ("cfg", "cache_entries"),
    [
        # Explicit protocol configured
        (
            {"command": "playstore-mcp", "args": [], "protocol": "auto"},
            lambda cfg: {"playstore": _entry(ttl_ms=0, fingerprint=schema.config_fingerprint(cfg))},
        ),
        # HTTP url configured (even if command is present)
        (
            {"command": "playstore-mcp", "url": "http://127.0.0.1:8080/mcp"},
            lambda cfg: {"playstore": _entry(ttl_ms=0, fingerprint=schema.config_fingerprint(cfg))},
        ),
        # Real positive TTL
        (
            {"command": "playstore-mcp", "args": []},
            lambda cfg: {"playstore": _entry(ttl_ms=60000, fingerprint=schema.config_fingerprint(cfg))},
        ),
        # Mismatched fingerprint
        (
            {"command": "playstore-mcp", "args": []},
            lambda cfg: {"playstore": _entry(ttl_ms=0, fingerprint="stale-fp")},
        ),
        # Missing cache entry
        (
            {"command": "playstore-mcp", "args": []},
            lambda cfg: {},
        ),
    ],
)
def test_stdio_protocol_floor_delegates_to_original_when_ineligible(cfg, cache_entries):
    """Explicit protocol, HTTP url, ttl>0, bad fingerprint, or missing cache all keep upstream negotiation."""
    fake_schema = types.SimpleNamespace(
        _load_all=lambda: cache_entries(cfg),
        config_fingerprint=schema.config_fingerprint,
    )
    conn_mod, task, orig_calls = _make_fake_conn_and_task(cfg, "playstore")
    session, session_calls = _fake_session()

    assert apply_lazy_stdio_protocol_floor(conn_mod=conn_mod, schema_mod=fake_schema) is True
    result = asyncio.run(task._negotiate_session(session, 5.0))

    assert result == {"mode": "discover"}
    assert session_calls == ["discover"]
    assert orig_calls == [("original", 5.0)]


def test_stdio_protocol_floor_is_idempotent_and_survives_renames():
    """Applying twice does not stack; missing MCPServerTask or _negotiate_session returns False."""
    conn_mod, _, _ = _make_fake_conn_and_task({"command": "x"})
    fake_schema = types.SimpleNamespace(_load_all=dict, config_fingerprint=schema.config_fingerprint)

    assert apply_lazy_stdio_protocol_floor(conn_mod=conn_mod, schema_mod=fake_schema) is True
    assert apply_lazy_stdio_protocol_floor(conn_mod=conn_mod, schema_mod=fake_schema) is False

    assert apply_lazy_stdio_protocol_floor(conn_mod=types.SimpleNamespace(), schema_mod=fake_schema) is False
    assert (
        apply_lazy_stdio_protocol_floor(
            conn_mod=types.SimpleNamespace(MCPServerTask=types.SimpleNamespace()),
            schema_mod=fake_schema,
        )
        is False
    )


def test_importing_the_connection_module_applies_live_and_proto_floors():
    """Importing ``tools.mcp.connection`` wires Shim A and Shim B onto the live modules."""
    conn_mod = importlib.import_module("tools.mcp.connection")

    assert getattr(schema.get_live_mcp_server_tools, "_hermes_lazy_live_floor", False) is True
    assert getattr(conn_mod.MCPServerTask._negotiate_session, "_hermes_lazy_stdio_proto_floor", False) is True
