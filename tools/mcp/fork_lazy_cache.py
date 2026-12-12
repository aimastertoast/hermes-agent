"""Hermes' lazy-MCP manifest floor -- FORK-OWNED.

Upstream persists every MCP server's tool manifest (the SEP-2549 cache hints a
server returns with its last ``tools/list``) so the NEXT startup can register the
server's tools without spawning it: the ``mcp_servers.<name>.lazy`` path
(``tools.mcp.manager._register_lazy_from_cache`` -> ``tools.mcp.schema.get_cached_entry``).

The manifest carries the TTL the SERVER advertised. A server that answers
``ttlMs: 0`` -- "this manifest is never fresh" -- makes upstream's
``get_cached_entry`` treat the entry as expired the instant it is written (the
elapsed time is >= 0), so the lazy path silently falls back to an EAGER connect
on every boot and the operator's ``lazy: true`` never engages.

That fallback is what a slow-starting stdio server costs at boot.
play-store-mcp registers 117 fastmcp tools at import (~13 s measured 2026-12-13)
and only then answers, so the eager path held the whole gateway start: the
default profile's MCP discovery took 32.29 s on a cold boot and the play-store
connect was its tail (registered at 00:09:25.405, discovery finished 29 ms
later). With the floor the server is registered from the manifest and the first
real tool call connects it.

The floor: a manifest whose TTL is not a positive number is trusted until the
server's CONFIG changes. The config fingerprint (command/args/url/transport and
the tool include/exclude filters) is the guard that matters -- change the
command or the filters and the entry no longer matches, so the server
reconnects eagerly and rewrites the manifest.

Only servers the operator marked ``lazy: true`` are affected: upstream's
``get_cached_entry`` has exactly ONE caller, the lazy registration path.

The floor travels as a runtime swap of an upstream-owned module's global -- the
same shape as the SSE event-size floor in ``tools.mcp.connection`` -- so an
upstream rewrite of ``tools/mcp/schema.py`` cannot turn it into a merge
conflict (a fork edit there once broke the GUI update).
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def _manifest_under_floor(schema_mod, server_name: str, fingerprint: str):
    """The cached manifest for ``server_name`` when its TTL is not a positive number.

    One cache read, and upstream's own expiry logic still decides every entry
    that carries a real TTL.
    """
    raw = schema_mod._load_all().get(server_name)
    if not isinstance(raw, dict) or raw.get("fingerprint") != fingerprint:
        return None
    ttl_ms = raw.get("ttl_ms")
    if isinstance(ttl_ms, (int, float)) and float(ttl_ms) > 0:
        return None  # a real TTL: upstream's own answer stands
    return raw


def apply_lazy_cache_ttl_floor(schema_mod=None) -> bool:
    """Swap ``tools.mcp.schema.get_cached_entry`` for the fork's floor.

    Idempotent and best-effort: an upstream rename leaves the cache lookup
    untouched. ``schema_mod`` is injectable for tests.
    """
    if schema_mod is None:
        try:
            from tools.mcp import schema as schema_mod
        except Exception:  # pragma: no cover -- the split modules always import
            logger.debug("MCP schema module not importable", exc_info=True)
            return False
    original = getattr(schema_mod, "get_cached_entry", None)
    if original is None or getattr(original, "_hermes_lazy_floor", False):
        return False
    loader = getattr(schema_mod, "_load_all", None)
    if loader is None:  # pragma: no cover -- upstream always has the loader
        return False

    def get_cached_entry(server_name: str, fingerprint: str):
        raw = loader().get(server_name)
        if not isinstance(raw, dict) or raw.get("fingerprint") != fingerprint:
            return None
        ttl_ms = raw.get("ttl_ms")
        if not (isinstance(ttl_ms, (int, float)) and float(ttl_ms) <= 0):
            return original(server_name, fingerprint)
        logger.info(
            "MCP server '%s': trusting its cached manifest (the server advertised ttl<=0), "
            "so a lazy server does not have to spawn at boot",
            server_name,
        )
        return raw

    get_cached_entry._hermes_lazy_floor = True
    get_cached_entry._hermes_lazy_floor_original = original
    schema_mod.get_cached_entry = get_cached_entry
    return True
