"""Invariants for the FORK-OWNED shared effective-config read — FORK-OWNED.

``hermes_cli/config_effective.py`` is upstream-owned, and upstream rewrote it wholesale
(2026-12-13). A fork delta on an upstream-owned file that CHANGES a line (rather than
adding one) makes every upstream merge conflict, and that conflict aborts both the daily
fork sync and the GUI's "Update failed (exit 1)" banner. The fork's rule
(``tests/hermes_cli/test_fork_merge_policy.py``) is: move the fork's change into a
fork-owned module. This file and ``hermes_cli/config_effective_shared.py`` are that module.

Why the shared read exists at all: a read-only caller that POLLS the config (the gateway's
change watcher, reading the skin and pet signatures) used to pay a deepcopy of the whole
effective config on every poll — 41 KB per tick, and the gateway's single largest idle
cost (47.5% → 7.8% of a core). The shared read hands back the cached object itself.

The contract mirrors upstream's own for the cached payload ("Never mutate
``effective``"): the shared result may be the shared cached object.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from hermes_cli.config_effective import load_user_config_effective
from hermes_cli.config_effective_shared import load_user_config_effective_shared


@pytest.fixture
def homes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setenv("FIXTURE_USER_KEY", "user-secret")
    monkeypatch.setenv("FIXTURE_MANAGED_URL", "https://managed.example")
    _reset_caches()
    return home, managed


def _reset_caches():
    import hermes_cli.config as cfg
    from hermes_cli import config_effective, managed_scope

    cfg._LOAD_CONFIG_CACHE.clear()
    cfg._RAW_CONFIG_CACHE.clear()
    config_effective._EFFECTIVE_CACHE.clear()
    config_effective._LAST_GOOD_USER_RAW.clear()
    config_effective._RAW_RECOVERED.clear()
    managed_scope.invalidate_managed_cache()


def _write(path, body):
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    _reset_caches()


USER_YAML = """
    model:
      name: user/model
      api_key: ${FIXTURE_USER_KEY}
    provider: custom
    display:
      skin: user-skin
    """


def test_a_shared_read_hands_back_the_cached_object_and_a_normal_read_a_copy(homes):
    """A WARM shared read hands back the cached object itself (never mutate it); the normal read
    keeps handing back a private copy, so its callers stay free to mutate what they get.

    The first read of a cold cache has nothing to share, so it returns the normal read's private
    copy — and that copy is what populates the cache for every read after it.
    """
    home, _ = homes
    cfg_path = home / "config.yaml"
    _write(cfg_path, USER_YAML)

    load_user_config_effective_shared(cfg_path)  # cold: populates the cache
    shared = load_user_config_effective_shared(cfg_path)
    again = load_user_config_effective_shared(cfg_path)
    private = load_user_config_effective(cfg_path)

    assert shared is again
    assert private is not shared
    assert private == shared


def test_a_shared_read_expands_env_and_the_managed_overlay_like_the_normal_read(homes):
    """The shared path is the SAME config, not a cheaper approximation of it: ``${VAR}`` expanded,
    the managed layer applied, the root ``provider`` migrated under ``model``."""
    home, managed = homes
    cfg_path = home / "config.yaml"
    _write(cfg_path, USER_YAML)
    _write(managed / "config.yaml", """
        model:
          base_url: ${FIXTURE_MANAGED_URL}
        display:
          skin: managed-skin
        """)

    shared = load_user_config_effective_shared(cfg_path)
    private = load_user_config_effective(cfg_path)

    assert shared == private
    assert shared["model"]["api_key"] == "user-secret"
    assert shared["model"]["base_url"] == "https://managed.example"
    assert shared["display"]["skin"] == "managed-skin"


def test_a_shared_read_of_a_cold_cache_still_returns_the_right_config(homes):
    """The first read of a cold cache has nothing to share, so it falls back to the normal read:
    the values are still correct, and every read after it is the cached one."""
    home, _ = homes
    cfg_path = home / "config.yaml"
    _write(cfg_path, USER_YAML)

    first = load_user_config_effective_shared(cfg_path)
    second = load_user_config_effective_shared(cfg_path)
    third = load_user_config_effective_shared(cfg_path)

    assert first["display"]["skin"] == "user-skin"
    assert second == first
    assert third is second


def test_a_shared_read_follows_an_env_change(homes, monkeypatch):
    """The cached object is only handed out while it is still current: a changed ``${VAR}``
    invalidates the cache, so the next shared read re-reads and returns the NEW value."""
    home, _ = homes
    cfg_path = home / "config.yaml"
    _write(cfg_path, USER_YAML)

    assert load_user_config_effective_shared(cfg_path)["model"]["api_key"] == "user-secret"

    monkeypatch.setenv("FIXTURE_USER_KEY", "rotated-secret")

    assert load_user_config_effective_shared(cfg_path)["model"]["api_key"] == "rotated-secret"


def test_a_shared_read_of_a_missing_config_returns_an_empty_mapping(homes):
    """No config file is not an error for a polling reader: it gets an empty mapping."""
    home, _ = homes

    assert load_user_config_effective_shared(home / "config.yaml") == {}
