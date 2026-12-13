"""FORK-OWNED: the effective-config read WITHOUT the defensive copy.

**Why this module exists (fork policy).** ``hermes_cli/config_effective.py`` is
upstream-owned, and upstream rewrote it wholesale on 2026-12-13 (versioned cache
entries, an env-snapshot check, ``allow_backup``, ``want_deepcopy``, and a
``ConfigStore``-backed root config). The fork's change to that file — the ``shared=True``
read that skips the per-call deepcopy — CHANGED lines rather than adding them, so every
upstream merge conflicted, and the conflict aborted the daily fork sync
(``hermes_cli/config_effective.py: CONFLICT (content)``, 2026-12-13 05:38) and the GUI's
"Update failed (exit 1)" banner. The fork's rule (``tests/hermes_cli/test_fork_merge_policy.py``)
is to move a fork change on an upstream-owned file into a fork-owned module; this is that
module, and ``hermes_cli/config_effective.py`` is upstream's bytes again.

**What it does.** A read-only caller that POLLS the config — the gateway's change watcher,
reading the skin and pet signatures — used to pay a deepcopy of the whole effective config
on every poll: 41 KB per tick, and the gateway's single largest idle cost (47.5% → 7.8% of
a core). This returns the cached object itself.

**The contract.** The result may be the shared cached object: NEVER MUTATE IT. That is
upstream's own contract for the cached payload ("Never mutate ``effective``" in
``config_effective._effective_cache_hit``). A caller that mutates what it gets must use
``load_user_config_effective`` instead, which hands back a private copy.

**How it stays correct.** The shared object is only handed out while the cached entry is
still current — upstream's own cache-key and env-snapshot checks decide that — and every
failure path (a cold cache, a stale cache, a changed ``${VAR}``, a renamed upstream
private) falls back to the normal read, which repopulates the cache and hands back a
private copy. The read runs under the same ``override_scope_read`` as upstream's, because
the cache signature itself reads env values and is therefore scope-sensitive.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from hermes_cli import config as _config
from hermes_cli import config_effective as _effective
from hermes_cli.config_env_refs import one_override_scope_per_read


@one_override_scope_per_read
def load_user_config_effective_shared(config_path: Optional[Path] = None) -> dict[str, Any]:
    """The effective config WITHOUT the defensive copy.

    Same config as :func:`hermes_cli.config_effective.load_user_config_effective` — user
    ``config.yaml`` with ``${VAR}`` expanded, the managed overlay applied, model keys
    canonicalized, no ``DEFAULT_CONFIG`` merged — but the cached object is handed back
    instead of a copy of it.

    The result may be the shared cached object: never mutate it.
    """
    path = config_path if config_path is not None else _config.get_config_path()
    path_key = str(path)

    cached = _cached_effective(path, path_key)
    if cached is not None:
        return cached

    # Cold, stale, or unusable cache: the normal read is the only way to get a correct
    # effective config, and it repopulates the cache for the next shared read.
    return _effective.load_user_config_effective(path)


def _cached_effective(path: Path, path_key: str) -> Optional[dict[str, Any]]:
    """The cached effective config for *path*, or ``None`` when there is no current entry.

    ``None`` is the honest answer for every case the caller must not see a cached object
    for: no cache entry, a config file that changed, an env value that changed, or an
    upstream private that moved. The caller then falls back to the normal read.
    """
    try:
        _, cache_sig = _config._load_config_cache_sig(path)
        hit = _effective._effective_cache_hit(path_key, cache_sig)
    except Exception:
        # Upstream's privates are not a public contract: a rename or a signature change
        # must degrade to the normal read, never to a wrong answer.
        return None

    if hit is None:
        return None

    try:
        cached = hit[0]
    except (IndexError, TypeError):
        return None

    return cached if isinstance(cached, dict) else None
