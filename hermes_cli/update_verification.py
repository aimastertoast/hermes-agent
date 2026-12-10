"""Post-update verification for ``hermes update`` — G3 guard rail.

Before an update reports success, three checks run against the pre-update
state captured by :func:`capture_pre_state`:

* config parity — every pre-update user-data root key still exists on disk;
* gateway liveness — ``gateway_state.json`` reports ``running`` and the
  webhook listener port accepts connections (bounded polling);
* MCP fingerprint parity — each profile's MCP server shape (name, enabled,
  command/url — never secret values) is unchanged.

An update never intentionally removes keys, so ANY missing pre-state key is a
verification failure by definition (spec §5.1). Failure rolls the update back:
``git reset --hard`` to the recorded pre-update SHA, config snapshots
restored, gateway restarted best-effort.

Run standalone after a desktop update:
``<python> -m hermes_cli.update_verification [--pre-state PATH] [--timeout S]``
"""
from __future__ import annotations

import argparse
import json
import logging
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

import yaml

# MUST exceed this host's structural cold boot (~200 s: two sequential
# MCP-discovery passes) or a healthy update false-fails and rolls back
# (2026-12-09 GUI rollbacks). 300 s matches the fork's own ceiling
# MAX_ADAPTIVE_TIMEOUT in gateway_runtime_progress.py.
LIVENESS_TIMEOUT_SECONDS = 300.0
LIVENESS_POLL_INTERVAL_SECONDS = 2.0
PRE_STATE_FILENAME = "pre-state-latest.json"


def _mcp_fingerprint(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """names + enabled + command/url. Secret values (env, args, headers) never
    enter the fingerprint."""
    fingerprint: dict[str, dict[str, Any]] = {}
    for name, server in (config.get("mcp_servers") or {}).items():
        if not isinstance(server, dict):
            continue
        fingerprint[str(name)] = {
            "enabled": bool(server.get("enabled", True)),
            "command": server.get("command"),
            "url": server.get("url"),
        }
    return fingerprint


def _read_raw_config(config_path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _read_gateway_state() -> dict[str, Any]:
    from hermes_constants import get_hermes_home
    try:
        state = json.loads(
            (get_hermes_home() / "gateway_state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return state if isinstance(state, dict) else {}


def _listener_port(state: dict[str, Any]) -> Optional[int]:
    webhook = (state.get("platforms") or {}).get("webhook") or {}
    base = webhook.get("listener_base") or ""
    try:
        return int(str(base).rsplit(":", 1)[-1])
    except (ValueError, AttributeError):
        return None


def _port_accepts(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((host, port)) == 0


def hermes_checkout() -> Path:
    """The Hermes source checkout this module was loaded from.

    ``update_verification`` is spawned as a completion child by
    ``scripts/desktop-update/windows.ps1`` and re-invoked by hand for retries,
    in both cases from an arbitrary working directory. Every git call in this
    module must be pinned to the checkout, never to the process cwd."""
    return Path(__file__).resolve().parent.parent


def _head_sha(checkout: Optional[Path] = None) -> str:
    """HEAD of the Hermes checkout — never of the caller's cwd.

    Regression: this ran ``git rev-parse HEAD`` with no ``cwd=``, so a verifier
    launched from an unrelated repository recorded THAT repository's HEAD into
    ``pre_sha``; ``rollback_update`` then reset the Hermes checkout to a
    meaningless SHA. Pin the cwd to the checkout and return ``""`` on any
    failure (an empty ``pre_sha`` disables the code rollback rather than
    guessing)."""
    target = Path(checkout) if checkout is not None else hermes_checkout()
    try:
        result = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                                text=True, check=False, cwd=str(target))
        return result.stdout.strip() if result.returncode == 0 else ""
    except OSError:
        return ""


def capture_pre_state(homes: list[tuple[str, Path]], *, backup: bool = True) -> dict[str, Any]:
    """Snapshot every served profile's config BEFORE the update mutates anything.

    Per profile: home path, root-key set, MCP fingerprint, and (``backup``) a
    ``backup_config`` snapshot path used by rollback restore. Never raises on
    per-profile read problems — a profile that cannot be read records empty
    state, and config parity will flag the drift later."""
    from hermes_cli.config_backups import backup_config

    state: dict[str, Any] = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "gateway_was_running": bool(_read_gateway_state()),
        "profiles": {},
    }
    for name, home in homes:
        config_path = Path(home) / "config.yaml"
        raw = _read_raw_config(config_path)
        snapshot_path: Optional[str] = None
        if backup and config_path.exists():
            snapshot = backup_config(config_path, "pre-update-verification")
            snapshot_path = str(snapshot) if snapshot else None
        state["profiles"][str(name)] = {
            "home": str(home),
            "root_keys": sorted(raw),
            "mcp_fingerprint": _mcp_fingerprint(raw),
            "config_snapshot": snapshot_path,
        }
    return state


def _pre_state_path(path: Optional[Path] = None) -> Path:
    from hermes_constants import get_hermes_home
    return path or (get_hermes_home() / "logs" / "update_receipts" / PRE_STATE_FILENAME)


def save_pre_state(state: dict[str, Any]) -> Path:
    """Spec §5.1 — persist the captured pre-state to logs/update_receipts/."""
    path = _pre_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    return path


def load_pre_state(path: Optional[Path] = None) -> dict[str, Any]:
    """Spec §5.2 — load a persisted pre-state for verification."""
    return json.loads(_pre_state_path(path).read_text(encoding="utf-8"))


def check_config_parity(pre_state: dict[str, Any]) -> tuple[bool, str]:
    """Spec §5.1 — verify every pre-state root key still exists on disk."""
    missing_all: list[str] = []
    for name, snapshot in pre_state.get("profiles", {}).items():
        raw = _read_raw_config(Path(snapshot["home"]) / "config.yaml")
        missing = sorted(set(snapshot["root_keys"]) - set(raw) - {"_config_version"})
        if missing:
            missing_all.append(f"{name}: missing {missing}")
    if missing_all:
        return False, "; ".join(missing_all)
    return True, f"{len(pre_state.get('profiles', {}))} profile(s) intact"


def check_mcp_fingerprint_parity(pre_state: dict[str, Any]) -> tuple[bool, str]:
    """Spec §5.3 — verify each profile's MCP server shape (name/enabled/command/url) is unchanged."""
    diffs: list[str] = []
    for name, snapshot in pre_state.get("profiles", {}).items():
        raw = _read_raw_config(Path(snapshot["home"]) / "config.yaml")
        before = snapshot.get("mcp_fingerprint") or {}
        after = _mcp_fingerprint(raw)
        if before == after:
            continue
        removed = sorted(set(before) - set(after))
        added = sorted(set(after) - set(before))
        changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
        diffs.append(f"{name}: removed={removed} added={added} changed={changed}")
    if diffs:
        return False, "; ".join(diffs)
    return True, "MCP fingerprints match pre-state"


def check_gateway_liveness(timeout: float = LIVENESS_TIMEOUT_SECONDS) -> tuple[bool, str]:
    """Bounded polling of gateway_state.json + listener port. Never waits
    forever: the deadline is absolute (spec §5.3)."""
    deadline = time.monotonic() + timeout
    last_state: dict[str, Any] = {}
    while True:
        last_state = _read_gateway_state()
        if last_state.get("gateway_state") == "running":
            port = _listener_port(last_state)
            if port is None:
                return True, "gateway_state=running (no listener port recorded)"
            if _port_accepts(port):
                return True, f"gateway_state=running, port {port} accepting"
        if time.monotonic() >= deadline:
            detail = f"gateway not live within {timeout:.0f}s"
            if last_state:
                detail += f"; last gateway_state={last_state.get('gateway_state')!r}"
            return False, detail
        time.sleep(LIVENESS_POLL_INTERVAL_SECONDS)


def run_verification(pre_state: dict[str, Any], *,
                     timeout: float = LIVENESS_TIMEOUT_SECONDS) -> list[dict[str, Any]]:
    """Spec §5 — run all three verification checks and return per-check results."""
    results: list[dict[str, Any]] = []
    ok, detail = check_config_parity(pre_state)
    results.append({"name": "config_parity", "passed": ok, "detail": detail})
    ok, detail = check_mcp_fingerprint_parity(pre_state)
    results.append({"name": "mcp_fingerprint_parity", "passed": ok, "detail": detail})
    if pre_state.get("gateway_was_running"):
        ok, detail = check_gateway_liveness(timeout)
        results.append({"name": "gateway_liveness", "passed": ok, "detail": detail})
    return results


def rollback_update(pre_state: dict[str, Any], *, checkout: Path, pre_sha: str,
                    failed_check: str) -> dict[str, Any]:
    """git reset --hard to the pre-update SHA, restore config snapshots from
    their backup_config copies, restart the gateway best-effort.

    An empty ``pre_sha`` disables the code rollback: ``git reset --hard ""``
    cannot succeed, and running it anyway would only produce a confusing
    error. The config restore below still runs, but ``reset_ok`` stays False
    so the receipt cannot claim the code was rolled back."""
    reset_ok = False
    reset_detail: str
    if not pre_sha:
        reset_detail = "no pre_sha recorded; code rollback skipped (checkout untouched)"
    else:
        reset = subprocess.run(["git", "reset", "--hard", pre_sha], cwd=str(checkout),
                               capture_output=True, text=True, check=False)
        reset_ok = reset.returncode == 0
        reset_detail = (reset.stderr or reset.stdout).strip()
    restored: list[str] = []
    restore_errors: list[str] = []
    for name, snapshot in pre_state.get("profiles", {}).items():
        snapshot_file = snapshot.get("config_snapshot")
        if snapshot_file and Path(snapshot_file).exists():
            try:
                (Path(snapshot["home"]) / "config.yaml").write_bytes(
                    Path(snapshot_file).read_bytes())
                restored.append(str(name))
            except OSError as exc:
                restore_errors.append(f"{name}: {exc}")
    gateway_restart = ""
    if reset_ok or restored:
        try:
            subprocess.run([sys.executable, "-m", "hermes_cli.main", "gateway", "start", "--all"],
                           capture_output=True, timeout=60, check=False)
            gateway_restart = "attempted"
        except (OSError, subprocess.TimeoutExpired, RuntimeError):
            # RuntimeError covers the tests/conftest.py live-system guard that
            # refuses to spawn a real gateway from inside a pytest worker.
            gateway_restart = "failed"
    return {"reset_ok": reset_ok,
            "reset_detail": reset_detail,
            "restored_profiles": restored, "restore_errors": restore_errors,
            "gateway_restart": gateway_restart, "failed_check": failed_check}


def capture_and_record_pre_state(checkout: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """G3 §5.1 Pre hook for _cmd_update_impl. Best-effort: the guard rail must
    never break the update, so any failure returns None (verification is then
    skipped for this run and the receipt records the skip)."""
    try:
        from hermes_cli.update_receipt import _profile_homes
        state = capture_pre_state(_profile_homes())
        state["pre_sha"] = _head_sha(checkout)
        save_pre_state(state)
        return state
    except Exception:
        logging.getLogger(__name__).exception(
            "pre-state capture failed; verification disabled this run")
        return None


def verify_or_rollback(pre_state: dict[str, Any], *, checkout: Path,
                       timeout: float = LIVENESS_TIMEOUT_SECONDS) -> int:
    """G3 §5.1 Post-verify hook. Returns 0 when every check passes; otherwise
    rolls back, records the receipt section, prints the failed check, returns 1."""
    from hermes_cli.update_receipt_fork import record_verification

    checks = run_verification(pre_state, timeout=timeout)
    failed = next((check for check in checks if not check["passed"]), None)
    rolled_back = False
    if failed is not None:
        outcome = rollback_update(pre_state, checkout=checkout,
                                  pre_sha=pre_state.get("pre_sha", ""),
                                  failed_check=failed["name"])
        # rolled_back tracks the CODE, not the config files. Restoring config
        # snapshots with the checkout still on the unverified commit is a
        # partial recovery, and the receipt must say so.
        rolled_back = outcome["reset_ok"]
        print(f"☤ Update verification FAILED ({failed['name']}): {failed['detail']}")
        if rolled_back:
            print(f"  Rolled back to {pre_state.get('pre_sha', '')[:12] or 'pre-update state'} "
                  f"(configs restored: {outcome['restored_profiles'] or 'none'})")
        else:
            print(f"  Rollback INCOMPLETE — checkout left at "
                  f"{outcome['reset_detail'] or 'the unverified commit'}; "
                  f"configs restored: {outcome['restored_profiles'] or 'none'}")
            print(f"  Recover manually: git -C {checkout} reset --hard "
                  f"{pre_state.get('pre_sha') or '<pre-update sha>'}")
    record_verification(checks, rolled_back=rolled_back,
                        failed_check=failed["name"] if failed else "")
    for check in checks:
        print(f"  {'PASS' if check['passed'] else 'FAIL'} {check['name']}: {check['detail']}")
    return 1 if failed is not None else 0


def main(argv: Optional[list[str]] = None) -> int:
    """Spec §5 — CLI entry point: verify or roll back, exit 0 on success, 1 on failure."""
    parser = argparse.ArgumentParser(
        description="Verify the post-update state; roll back and exit 1 on failure.")
    parser.add_argument("--pre-state", type=Path, default=None,
                        help=f"pre-state JSON (default: logs/update_receipts/{PRE_STATE_FILENAME})")
    parser.add_argument("--timeout", type=float, default=LIVENESS_TIMEOUT_SECONDS)
    parser.add_argument("--checkout", type=Path,
                        default=hermes_checkout(),
                        help="git checkout to reset on rollback")
    args = parser.parse_args(argv)

    # Standalone CLI may run after the parent update already finalized its receipt (windows.ps1,
    # Task 11), but tests + manual retries must persist verification data even when no receipt is
    # active — record_verification mirrors record_step and no-ops otherwise. Open a fresh receipt
    # only when none is active, and finalize exactly the one we opened so a live parent receipt is
    # untouched.
    from hermes_cli.update_receipt import (
        _current, begin_update_receipt, finalize_update_receipt,
    )
    # ``_current`` is a ContextVar OBJECT, never None — the identity check
    # ``_current is None`` is always False, so begin_update_receipt() never ran
    # and a standalone verification wrote no receipt at all. Ask the ContextVar
    # for its value, matching every other reader in update_receipt.py.
    opened_here = _current.get() is None
    if opened_here:
        begin_update_receipt()
    pre_state = load_pre_state(args.pre_state)
    rc = verify_or_rollback(pre_state, checkout=args.checkout, timeout=args.timeout)
    if opened_here:
        finalize_update_receipt("failed" if rc else "success")
    return rc


if __name__ == "__main__":
    sys.exit(main())
