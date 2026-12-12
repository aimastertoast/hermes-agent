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

import importlib
import types

import pytest

from tools.mcp import schema
from tools.mcp.fork_lazy_cache import apply_lazy_cache_ttl_floor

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
