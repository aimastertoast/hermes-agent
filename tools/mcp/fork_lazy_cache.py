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

import asyncio
import importlib
import logging
import sys
import types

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


def apply_lazy_live_tools_floor(
    schema_mod=None,
    *,
    store=None,
    resolve_server_key=None,
) -> bool:
    """Swap ``tools.mcp.schema.get_live_mcp_server_tools`` to fall back to cached tools for lazy servers.

    When a server is registered lazily (and has not connected yet, has no
    recorded connect error, and is not OAuth-gated), non-refresh probes
    (``include_runtime=True``) receive the cached tool rows instead of ``None``
    without spawning the server.

    Idempotent and best-effort: an upstream rename leaves the lookup untouched.
    """
    if schema_mod is None:
        try:
            schema_mod = sys.modules.get("tools.mcp.schema") or importlib.import_module("tools.mcp.schema")
        except Exception:  # pragma: no cover -- the split modules always import
            logger.debug("MCP schema module not importable", exc_info=True)
            return False

    original = getattr(schema_mod, "get_live_mcp_server_tools", None)
    if not callable(original) or getattr(original, "_hermes_lazy_live_floor", False):
        return False
    if not callable(getattr(schema_mod, "format_mcp_tool_rows", None)):
        return False
    if not callable(getattr(schema_mod, "get_cached_entry", None)):
        return False

    def get_live_mcp_server_tools(name: str, *, include_runtime: bool = True):
        result = original(name, include_runtime=include_runtime)
        if result is not None or not include_runtime:
            return result

        runtime_store = store
        resolver = resolve_server_key
        if runtime_store is None or resolver is None:
            from tools.mcp import models as _models

            if runtime_store is None:
                runtime_store = _models.get_runtime_store()
            if resolver is None:
                resolver = _models._resolve_server_key

        with runtime_store.lock:
            key = resolver(name)
            lazy_cfg = runtime_store.lazy_configs.get(key)
            lazy_fp = runtime_store.lazy_fingerprints.get(key)
            connect_err = runtime_store.connect_errors.get(key)

        if (
            not isinstance(lazy_cfg, dict)
            or not bool(lazy_fp)
            or connect_err
            or str(lazy_cfg.get("auth") or "").strip().lower() == "oauth"
        ):
            return None

        entry = schema_mod.get_cached_entry(name, lazy_fp)
        if not isinstance(entry, dict) or not isinstance(entry.get("tools"), list):
            return None

        tools = [
            types.SimpleNamespace(
                name=raw["name"],
                description=raw.get("description") or "",
                inputSchema=raw["inputSchema"] if isinstance(raw.get("inputSchema"), dict) else {},
                annotations=raw["annotations"] if isinstance(raw.get("annotations"), dict) else None,
            )
            for raw in entry["tools"]
            if isinstance(raw, dict) and raw.get("name")
        ]
        return {"tools": schema_mod.format_mcp_tool_rows(name, tools)}

    get_live_mcp_server_tools._hermes_lazy_live_floor = True
    get_live_mcp_server_tools._hermes_lazy_live_floor_original = original
    schema_mod.get_live_mcp_server_tools = get_live_mcp_server_tools
    return True


def apply_lazy_stdio_protocol_floor(conn_mod=None, schema_mod=None) -> bool:
    """Skip ``server/discover`` for stdio servers with a cached ``ttl_ms <= 0`` manifest.

    Idempotent and best-effort: an upstream rename leaves ``_negotiate_session``
    untouched. ``conn_mod`` and ``schema_mod`` are injectable for tests.
    """
    if conn_mod is None:
        try:
            conn_mod = sys.modules.get("tools.mcp.connection") or importlib.import_module("tools.mcp.connection")
        except Exception:  # pragma: no cover -- the split modules always import
            logger.debug("MCP connection module not importable", exc_info=True)
            return False
    if schema_mod is None:
        try:
            schema_mod = sys.modules.get("tools.mcp.schema") or importlib.import_module("tools.mcp.schema")
        except Exception:  # pragma: no cover -- the split modules always import
            logger.debug("MCP schema module not importable", exc_info=True)
            return False

    task_cls = getattr(conn_mod, "MCPServerTask", None)
    original = getattr(task_cls, "_negotiate_session", None)
    if not callable(original) or getattr(original, "_hermes_lazy_stdio_proto_floor", False):
        return False

    async def _negotiate_session(self, session, connect_timeout: float):
        cfg = getattr(self, "_config", None) or {}
        if (
            isinstance(cfg, dict)
            and bool(cfg.get("command"))
            and not cfg.get("url")
            and cfg.get("protocol") is None
            and hasattr(session, "initialize")
        ):
            use_legacy = False
            try:
                raw = schema_mod._load_all().get(self.name)
                if isinstance(raw, dict):
                    ttl_ms = raw.get("ttl_ms")
                    ttl_ok = (
                        isinstance(ttl_ms, (int, float))
                        and not isinstance(ttl_ms, bool)
                        and float(ttl_ms) <= 0
                    )
                    fp_ok = (
                        not hasattr(schema_mod, "config_fingerprint")
                        or raw.get("fingerprint") == schema_mod.config_fingerprint(cfg)
                    )
                    use_legacy = ttl_ok and fp_ok
            except Exception:
                logger.debug("Failed to inspect cached manifest for stdio protocol floor", exc_info=True)

            if use_legacy:
                logger.info(
                    "MCP server '%s': skipping server/discover for stdio server with cached ttl<=0 manifest; "
                    "using legacy initialize",
                    self.name,
                )
                return await asyncio.wait_for(session.initialize(), timeout=connect_timeout)

        return await original(self, session, connect_timeout)

    _negotiate_session._hermes_lazy_stdio_proto_floor = True
    _negotiate_session._hermes_lazy_stdio_proto_floor_original = original
    task_cls._negotiate_session = _negotiate_session
    return True


def apply_lazy_cache_ttl_floor(schema_mod=None) -> bool:
    """Swap ``tools.mcp.schema.get_cached_entry`` and related lazy-MCP shims.

    Idempotent and best-effort: an upstream rename leaves the cache lookup
    untouched. ``schema_mod`` is injectable for tests.
    """
    injected = schema_mod is not None
    if schema_mod is None:
        try:
            from tools.mcp import schema as schema_mod
        except Exception:  # pragma: no cover -- the split modules always import
            logger.debug("MCP schema module not importable", exc_info=True)
            return False

    applied_cache = False
    original = getattr(schema_mod, "get_cached_entry", None)
    loader = getattr(schema_mod, "_load_all", None)
    if (
        original is not None
        and not getattr(original, "_hermes_lazy_floor", False)
        and loader is not None
    ):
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
        applied_cache = True

    applied_live = (
        apply_lazy_live_tools_floor(schema_mod)
        if callable(getattr(schema_mod, "get_live_mcp_server_tools", None))
        else False
    )
    applied_proto = (
        apply_lazy_stdio_protocol_floor(schema_mod=schema_mod)
        if not injected
        else False
    )
    return applied_cache or applied_live or applied_proto
