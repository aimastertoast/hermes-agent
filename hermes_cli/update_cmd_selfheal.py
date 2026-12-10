"""Hermes update self-heal: in-process patch restore + runtime-file verification.

PERMANENT FIX (2026-09-15): ``hermes update`` previously depended on an
external ``.git/hooks/post-merge`` script + the ``post_update_qa.py`` Windows
Task-Scheduler job to re-apply local source patches the update stripped and to
catch a partial Desktop bundle (missing ``icudtl.dat`` / ``resources.pak`` /
``locales/*.pak`` — observed in the v0.21.2 ICU crash class). Both are fragile
(see ``PERMANENT-FIX-PLAN.md`` in the legacy archive):
- the hook never fires on the divergence ``reset --hard origin/main`` path
  (``update_cmd.py:_reconcile_diverged_checkout``) or on the ZIP-overlay
  install path (``update_cmd.py:_update_via_zip``)
- ``post_update_qa.py`` is a 15-min one-shot and silently no-ops on a slow
  install

This module ships IN-PROCESS. It exposes two entry points:

- :func:`restore_patches` — idempotent patch restore + marker verify. Called
  from ``update_cmd._apply_pulled_update`` BEFORE
  ``_sync_python_dependencies_after_pull`` (F1 ordering; see plan D.1.1) so
  the subsequent ``_rebuild_desktop_after_update`` rebuilds from patched
  source — the 2026-09-13 regression.

- :func:`verify_runtime_files` — reads-only runtime-file check. Called from
  ``windows.ps1`` AFTER the in-Python rebuild completes (D.2 + m3) so the PS1
  hand-off can still verify even when the in-Python self-heal was skipped
  (e.g. ZIP-overlay install). On any failure it schedules
  ``scripts/desktop-repack/repack-once.ps1`` via ``schtasks`` and Telegrams
  the user, then exits 9.

Both functions support a ``--dry-run`` mode (E.4) that reports what WOULD
happen without mutating anything and without sending Telegram.

Idempotency contract (E.1 test ``test_idempotent_on_repeated_invocation``):
- ``git apply --check --reverse`` returns 0 for any patch already on disk;
  we record it under ``patches_applied`` and skip the forward-apply.
- This makes repeat invocations cheap and safe.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

logger = logging.getLogger("hermes_cli.update_cmd_selfheal")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[selfheal] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


# ---------------------------------------------------------------------------
# Constants (paths come from constants.py when available; fall back to defaults)
# ---------------------------------------------------------------------------

# PRIMARY patch archive (F2): legacy dir survives ``git reset --hard origin/main``
# because it lives OUTSIDE the repo. Repo-tracked ``.hermes-patches/`` is an
# OPTIONAL mirror that only works with fork-as-origin.
LEGACY_PATCHES_DIR = Path("C:/Users/KE/Workspace/agents/hermes-patches")

# Bundle-affecting patches: re-applying any of these (or drifting any of them)
# sets ``bundle_rebuild_required=True`` so the subsequent
# ``_rebuild_desktop_after_update`` rebuilds from patched source. Files that
# end up in the renderer bundle (apps/desktop/src/**, electron/main.ts,
# electron/preload.ts) plus ``windows.ps1`` itself (the hand-off runs the new
# file on the next update).
BUNDLE_AFFECTING_PATCHES = frozenset({
    "boundary.tsx.crashguard.patch",
    "preload.ts.ipc-stubs.patch",
    "main.ts.killExternalVenvHolders.patch",
    "main.ts.github-api-retry.patch",
    "main.ts.relaunch-after-update.patch",
    "preload.ts.relaunch-after-update.patch",
    "updates.ts.in-app-relaunch.patch",
    "global.d.ts.relaunch-after-update.patch",
    "windows.ps1.handoff-restore.patch",
})

# Minimum sane bundle size (5 MB). Anything smaller means the build was
# truncated — Electron will segfault on first launch with the missing ICU/PAK
# files (R6).
APP_ASAR_MIN_BYTES = 5 * 1024 * 1024

# Schedule the rebuild this many minutes out, so a partial bundle gets
# reconstructed without Eric having to intervene.
REPACK_DELAY_MINUTES = 5

# Telegram (post_update_qa.py uses the same chat_id).
TELEGRAM_CHAT_ID = "1885377332"

# Path to the repack template (R4). Once moved into the repo, this resolves
# from ``project_root``. We keep the legacy scratch-dir fallback so the
# self-heal still works during the transition update.
REPO_REPACK_SCRIPT = "scripts/desktop-repack/repack-once.ps1"
LEGACY_REPACK_SCRIPT = Path("C:/Users/KE/Workspace/scratch/repack-once.ps1")


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class PatchRestoreResult:
    """Outcome of :func:`restore_patches`.

    Attributes:
        patches_applied: Names of patches that are now (or already were) on
            disk. Includes both newly-applied and already-applied patches —
            the caller's idempotency contract says both states are valid.
        patches_drifted: ``(name, reason)`` tuples for patches whose context
            no longer matches upstream. ``reason`` is the first hunk's header
            line so the user can locate the drift quickly.
        patches_with_marker_fail: ``(name, missing_marker)`` for patches that
            were applied (or already on disk) but whose marker string is not
            in the resulting source. This is the "stripped patch but no
            error" trap (E.3).
        bundle_rebuild_required: True if any patch in ``BUNDLE_AFFECTING_PATCHES``
            was newly applied OR drifted. Caller passes this to
            ``_rebuild_desktop_after_update``.
        fatal_error: Set when the restore could not proceed (git missing,
            patches_dir unreadable, etc.). The caller is expected to exit
            non-zero — a fatal here means the next update will be broken.
    """

    patches_applied: list[str] = dataclasses.field(default_factory=list)
    patches_drifted: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    patches_with_marker_fail: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    bundle_rebuild_required: bool = False
    fatal_error: str | None = None

    def ok(self) -> bool:
        """True when there is no drift, no marker failure, and no fatal error."""
        return not (self.patches_drifted or self.patches_with_marker_fail or self.fatal_error)


@dataclasses.dataclass
class RuntimeVerifyResult:
    """Outcome of :func:`verify_runtime_files`. Mirrors the fields ``windows.ps1``
    needs to decide whether to exit 9.

    Attributes:
        app_asar_present: True when ``resources/app.asar`` exists.
        app_asar_size_ok: True when ``app.asar`` is at least 5 MB.
        bundle_index_present: True when at least one
            ``app.asar.unpacked/dist/assets/index-*.js`` exists.
        icudtl_dat_present: True when ``icudtl.dat`` exists at win-unpacked
            root (R6 — v0.21.2 ICU crash class).
        resources_pak_present: True when ``resources.pak`` exists.
        locales_present: True when at least one ``locales/*.pak`` exists.
        seal_hash_match: True when the sealed ``app.asar`` contains the
            bundle-hash string of the deployed ``index-*.js``.
        repack_scheduled: True when a schtasks job was scheduled (mocked in
            tests).
        telegram_sent: True when Telegram was invoked (mocked in tests).
        fatal_error: Set when a hard programming error prevented verification.
    """

    app_asar_present: bool = False
    app_asar_size_ok: bool = False
    bundle_index_present: bool = False
    icudtl_dat_present: bool = False
    resources_pak_present: bool = False
    locales_present: bool = False
    seal_hash_match: bool = False
    repack_scheduled: bool = False
    telegram_sent: bool = False
    fatal_error: str | None = None

    def all_ok(self) -> bool:
        for field in dataclasses.fields(self):
            if field.name in {"repack_scheduled", "telegram_sent", "fatal_error"}:
                continue
            if not getattr(self, field.name):
                return False
        return self.fatal_error is None


# ---------------------------------------------------------------------------
# Path resolution (D.2: legacy primary; repo mirror optional)
# ---------------------------------------------------------------------------


def resolve_patches_dir(project_root: Path) -> Path:
    """Return the canonical patch archive to read from.

    Order (F2 corrected):
      1. Legacy dir ``C:/Users/KE/Workspace/agents/hermes-patches/`` (PRIMARY)
      2. ``<project_root>/.hermes-patches/`` (OPTIONAL mirror; only viable
         when Eric runs a fork-as-origin so ``reset --hard origin/main`` does
         not wipe it)
      3. ``~/.hermes-patches/`` (per-user fallback)

    Raises ``FileNotFoundError`` when no archive exists — the caller should
    treat this as a fatal_error (no patches means no self-heal, but the
    update itself can still complete).
    """
    candidates: list[Path] = [
        LEGACY_PATCHES_DIR,
        project_root / ".hermes-patches",
        Path.home() / ".hermes-patches",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(
        "no patch archive found (looked in "
        + ", ".join(str(c) for c in candidates)
        + ")"
    )


def find_win_unpacked(project_root: Path) -> Path:
    """Return ``apps/desktop/release/win-unpacked`` (the deployed bundle)."""
    return project_root / "apps" / "desktop" / "release" / "win-unpacked"


def find_repo_repack_script(project_root: Path) -> Path | None:
    """Resolve the repack template, preferring the repo-tracked copy (R4)."""
    repo = project_root / REPO_REPACK_SCRIPT
    if repo.is_file():
        return repo
    if LEGACY_REPACK_SCRIPT.is_file():
        return LEGACY_REPACK_SCRIPT
    return None


# ---------------------------------------------------------------------------
# Meta sidecar (D.6 step 4)
# ---------------------------------------------------------------------------


def _read_meta(patch_path: Path) -> dict:
    """Load ``<patch>.patch.meta.json`` if present; else return empty dict.

    The meta sidecar records the target file's relative path and a list of
    marker strings the self-heal can grep for to confirm the patch actually
    took effect (E.3 — "stripped patch but no error").
    """
    meta_path = patch_path.with_name(patch_path.name + ".meta.json")
    if not meta_path.is_file():
        return {}
    try:
        with meta_path.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("meta sidecar unreadable for %s: %s", patch_path.name, exc)
        return {}


def _first_failing_hunk(stderr: str) -> str:
    """Extract the first ``error:`` line from ``git apply`` stderr."""
    for line in stderr.splitlines():
        line = line.strip()
        if line.startswith("error:") or line.startswith("patch failed:"):
            return line[:200]
    return "git apply failed (no detail)"

# ---------------------------------------------------------------------------
# Preflight drift check (Task 1 — AGNESCODE-UPDATE-HARDENING-FOLLOWUP 2026-09-19)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class PreflightDriftReport:
    """Outcome of :func:`preflight_drift_check`.

    Attributes:
        drifted: ``(patch_name, target_relpath, reason)`` tuples for patches
            whose context no longer matches the upstream (origin/<branch>)
            version of their target file. The updater must abort when this is
            non-empty.
        skipped_no_meta: Names of patches skipped because no ``.meta.json``
            sidecar was found (or it lacked ``target_relpath``). Skipped, not
            failed: a legacy patch without meta is still applied by the
            post-merge hook, and we don't want a missing sidecar to brick
            update.
        skipped_no_upstream: ``(patch_name, target_relpath)`` for patches whose
            target file does not exist upstream. These are local-ONLY file
            additions; ``git show origin/main:<path>`` returning empty means
            the patch must CREATE the file, so against the (empty) upstream
            blob there is nothing to drift-check. Forward-apply check at
            restore time is the real defense for these.
        fatal_error: Set when the preflight could not proceed (git missing,
            patches_dir unreadable, temp dir unwritable, etc.).
    """

    drifted: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    skipped_no_meta: list[str] = dataclasses.field(default_factory=list)
    skipped_no_upstream: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    fatal_error: str | None = None

    @property
    def is_blocking(self) -> bool:
        """True when the preflight detected upstream drift that requires aborting."""
        return bool(self.drifted)


def _resolve_target_relpath(patch_path: Path) -> str | None:
    """Return the upstream target file path for a patch, or None.

    Reads the sidecar at ``<patch>.patch.meta.json`` and returns the
    ``target_relpath`` field. Returns None if the sidecar is missing or
    does not declare a target (callers should skip rather than fail).
    """
    meta = _read_meta(patch_path)
    target = meta.get("target_relpath")
    if not (isinstance(target, str) and target):
        return None
    return target


def _ordered_patch_paths(patch_paths: list[Path]) -> list[Path]:
    """Order patches so stacked same-file patches apply in dependency order.

    Reads each sidecar meta's optional ``apply_after`` field (a patch FILENAME)
    and orders same-target chains topologically: a patch that declares
    ``apply_after`` sorts after its dependency (depth = chain length). Within a
    target, patches without ``apply_after`` keep name order; groups are ordered
    by target_relpath. Consumers: the pre-update drift check (which applies each
    successful patch to its per-target mirror so the next patch for the same
    file is checked against the stacked result) and restore_patches. Example:
    update_cmd.py.gateway-jobobject-fix.patch declares
    ``apply_after: update_cmd.py.permanent-fix.patch`` because its hunk context
    includes permanent-fix's inserted preflight block.
    """
    metas: dict[str, dict] = {}
    for p in patch_paths:
        try:
            metas[p.name] = _read_meta(p) or {}
        except OSError:
            metas[p.name] = {}

    def depth(name: str) -> int:
        seen: set[str] = set()
        cur = name
        while True:
            after = metas.get(cur, {}).get("apply_after")
            if not isinstance(after, str) or after in seen or after not in metas:
                break
            seen.add(after)
            cur = after
        return len(seen)

    return sorted(
        patch_paths,
        key=lambda p: (
            str(metas.get(p.name, {}).get("target_relpath") or ""),
            depth(p.name),
            p.name,
        ),
    )


def _patch_touched_files(patch_path: Path) -> tuple[set[str], set[str]]:
    """``(modified, created)`` repo paths a patch touches, from its headers.

    ``+++ b/<path>`` with a ``--- /dev/null`` source = creation; every other
    ``+++ b/<path>`` = modification. Deletions (``+++ /dev/null``) are ignored
    -- there is nothing to materialize for them. Needed because a patch may
    span several files while its meta's ``target_relpath`` names only one;
    the drift check must dry-run against a mirror containing ALL of them
    (2026-09-19: run_adapters.py missing from the mirror false-alarmed drift
    for gateway-run.py.token-conflict-attention.patch).
    """
    modified: set[str] = set()
    created: set[str] = set()
    last_src: str | None = None
    try:
        text = patch_path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return modified, created
    for line in text.splitlines():
        if line.startswith("--- "):
            last_src = line[4:].strip()
        elif line.startswith("+++ "):
            dst = line.removeprefix("+++ ").strip()
            if dst == "/dev/null":
                last_src = None
                continue
            if dst.startswith("b/"):
                dst = dst.removeprefix("b/")
            dst = dst.rstrip("\r")
            if last_src in (None, "/dev/null"):
                created.add(dst)
            else:
                modified.add(dst)
            last_src = None
    return modified, created


def preflight_drift_check(
    *,
    project_root: Path,
    git_cmd: list[str] | None = None,
    patches_dir: Path | None = None,
    upstream_ref: str = "origin/main",
    timeout: int = 15,
) -> PreflightDriftReport:
    """Dry-run ``git apply --check`` against the upstream version of each patch's target.

    Called from ``update_cmd._cmd_update_impl`` AFTER ``git fetch origin <branch>``
    succeeds but BEFORE ``_prepare_checkout_for_update`` merges the new HEAD in.
    For each active patch in the archive:

      1. Read its ``target_relpath`` from the sidecar meta.
      2. Materialize the upstream blob (``git show <upstream_ref>:<target>``)
         into a per-run temp mirror at ``<temp>/<target>``.
      3. Run ``git apply --check --directory <temp> <patch>``.
      4. On success, apply the patch to the mirror too, so the NEXT patch for
         the same target is checked against the stacked result (patches are
         ordered per target by each meta's ``apply_after`` dependency first).
         This mirrors restore-time sequential application exactly.

    If any check fails, the upstream has rewritten the file in a way our local
    patch can no longer accommodate — this is the drift class that caused the
    09-16 and 09-19 incidents. Abort the update with a per-patch report so the
    user can regenerate the patch against new upstream before re-running.

    The check is read-only: ``--check`` mutates nothing, the temp mirror is
    deleted in a ``finally`` block. Normal-case cost is N ``git show`` + N
    ``git apply --check`` invocations (~1-2s for the 21-patch archive).

    Args:
        project_root: Repository root (used as ``cwd`` for ``git show``).
        git_cmd: Git command vector (defaults to ``["git"]``).
        patches_dir: Patch archive root (defaults to :func:`resolve_patches_dir`).
        upstream_ref: Ref to inspect; defaults to ``origin/main`` (must already
            be fetched by the caller).
        timeout: Per-subprocess timeout in seconds.

    Returns:
        :class:`PreflightDriftReport` with ``drifted`` populated on upstream
        rewrite. ``fatal_error`` is set when the preflight itself could not
        run (vs. detected drift); callers should treat both as abort-worthy
        — drifted = upstream has changed our target; fatal = we can't tell.
    """
    report = PreflightDriftReport()
    git_cmd = list(git_cmd) if git_cmd else ["git"]
    if not shutil.which(git_cmd[0]):
        report.fatal_error = f"git not found on PATH: {git_cmd[0]}"
        return report

    if patches_dir is None:
        try:
            patches_dir = resolve_patches_dir(project_root)
        except FileNotFoundError as exc:
            # No archive means no local patches to drift-check; the post-merge
            # hook will be a no-op and the update can proceed normally.
            logger.info("preflight: no patch archive (%s) -- skipping drift check", exc)
            return report

    try:
        patch_paths = sorted(
            p for p in patches_dir.iterdir()
            if p.is_file() and p.suffix == ".patch"
        )
        # Stacked same-file patches must be checked in dependency order:
        # gateway-jobobject-fix's hunks use permanent-fix's inserted preflight
        # block as context, so it must be checked AFTER permanent-fix, against
        # the mirror state that includes permanent-fix's application.
        patch_paths = _ordered_patch_paths(patch_paths)
    except OSError as exc:
        report.fatal_error = f"cannot list patches_dir {patches_dir}: {exc}"
        return report

    if not patch_paths:
        return report

    # Single temp mirror per run. Each unique target_relpath is populated once
    # from the upstream blob, then every patch against that target is checked
    # against the same materialized content. 21 patches collapse to ~13
    # unique targets (apps/desktop/electron/main.ts has 3 patches, etc.).
    temp_mirror: Path | None = None
    populated_targets: set[str] = set()
    try:
        import tempfile
        temp_mirror = Path(tempfile.mkdtemp(prefix="hermes-preflight-"))
        logger.info("preflight: temp mirror at %s", temp_mirror)

        for patch_path in patch_paths:
            name = patch_path.name
            meta = _read_meta(patch_path)
            if meta.get("retired") is True:
                continue
            target_relpath = meta.get("target_relpath")
            if not (isinstance(target_relpath, str) and target_relpath):
                report.skipped_no_meta.append(name)
                logger.info("preflight: skip %s -- no target_relpath in meta", name)
                continue

            # Materialize the upstream blob for EVERY file this patch touches
            # (once per unique path). HARDENING 2026-09-19: a patch may span
            # several files while target_relpath names only one (the
            # token-conflict patch carries run.py AND run_adapters.py hunks);
            # a missing secondary file false-alarmed drift with a confusing
            # "No such file or directory" instead of testing the real hunks.
            touched = {target_relpath}
            _mod, _created = _patch_touched_files(patch_path)
            touched |= _mod | _created
            target_missing_upstream = False
            for relpath in sorted(touched):
                if relpath in populated_targets:
                    continue
                target_in_mirror = temp_mirror / relpath
                target_in_mirror.parent.mkdir(parents=True, exist_ok=True)
                show = subprocess.run(
                    [*git_cmd, "show", f"{upstream_ref}:{relpath}"],
                    cwd=str(project_root),
                    capture_output=True,
                    text=False,
                    timeout=timeout,
                    check=False,
                )
                if show.returncode != 0:
                    # File does not exist upstream. For the patch's OWN target
                    # that is a local-ONLY addition (forward-apply at restore
                    # time is the only meaningful check -> skip the check).
                    # Secondary files may be patch-created: git apply
                    # materializes creation hunks itself, so leave them
                    # absent from the mirror and let the check decide.
                    if relpath == target_relpath:
                        target_missing_upstream = True
                    report.skipped_no_upstream.append((name, relpath))
                    logger.info(
                        "preflight: skip %s -- %s missing on %s (local addition or patch-created)",
                        name, relpath, upstream_ref)
                    continue
                target_in_mirror.write_bytes(show.stdout)
                populated_targets.add(relpath)
            if target_missing_upstream:
                continue

            # Dry-run the patch against the materialized upstream mirror.
            # --unsafe-paths: the temp mirror lives outside the repo (mkdtemp);
            # git apply refuses absolute paths by default as a safety net.
            # --check makes this strictly read-only -- nothing is mutated.
            # text=False + manual utf-8 decode: subprocess text=True would use
            # the cp950 console codec on this Windows install and mangle
            # non-ASCII paths in git's stderr.
            check = subprocess.run(
                [*git_cmd, "apply", "--check", "--unsafe-paths", "--directory", str(temp_mirror), str(patch_path)],
                cwd=str(project_root),
                capture_output=True,
                text=False,
                timeout=timeout,
                check=False,
            )
            if check.returncode != 0:
                reason = _first_failing_hunk((check.stderr or b"").decode("utf-8", errors="replace"))
                report.drifted.append((name, target_relpath, reason))
                logger.warning(
                    "preflight: DRIFT %s -- upstream %s:%s no longer matches (%s)",
                    name, upstream_ref, target_relpath, reason)
            else:
                # Cumulative stacking: apply the successful patch to the mirror
                # so the next patch for the SAME target is checked against the
                # stacked result -- exactly what restore time does. Required for
                # stacked pairs like gateway-jobobject-fix, whose hunks use
                # permanent-fix's inserted preflight block as context.
                restack = subprocess.run(
                    [*git_cmd, "apply", "--unsafe-paths", "--directory", str(temp_mirror), str(patch_path)],
                    cwd=str(project_root),
                    capture_output=True,
                    text=False,
                    timeout=timeout,
                    check=False,
                )
                if restack.returncode != 0:
                    stderr_text = (restack.stderr or b"").decode("utf-8", errors="replace").strip()[:400]
                    report.fatal_error = f"preflight: mirror restack failed for {name}: {stderr_text}"
                    return report
                logger.info(
                    "preflight: OK %s against %s:%s (mirror restacked)",
                    name, upstream_ref, target_relpath)
    except subprocess.TimeoutExpired as exc:
        report.fatal_error = f"git subprocess timed out: {exc}"
    except OSError as exc:
        report.fatal_error = f"preflight temp-mirror I/O error: {exc}"
    finally:
        if temp_mirror is not None and temp_mirror.is_dir():
            try:
                shutil.rmtree(temp_mirror, ignore_errors=True)
            except OSError:
                pass

    return report




# ---------------------------------------------------------------------------
# restore_patches
# ---------------------------------------------------------------------------


def restore_patches(
    *,
    project_root: Path,
    git_cmd: list[str] | None = None,
    patches_dir: Path | None = None,
    dry_run: bool = False,
    bundle_affecting: Iterable[str] | None = None,
) -> PatchRestoreResult:
    """Idempotently restore every patch in the archive.

    See module docstring for the full contract. Returns a
    :class:`PatchRestoreResult` that the caller is expected to inspect:

      - ``fatal_error`` set → caller exits non-zero (no patches applied,
        update cannot continue safely)
      - ``bundle_rebuild_required=True`` → caller forces a desktop rebuild
        BEFORE the rebuild at ``_apply_pulled_update:1253``
      - ``patches_drifted`` non-empty → caller Telegrams the user with the
        drift reasons (best-effort, never blocks the update)
      - ``patches_with_marker_fail`` non-empty → caller treats as fatal
        (the patch was applied but the marker is missing — the file is in
        an inconsistent state)
    """
    result = PatchRestoreResult()
    git_cmd = list(git_cmd) if git_cmd else ["git"]
    if patches_dir is None:
        try:
            patches_dir = resolve_patches_dir(project_root)
        except FileNotFoundError as exc:
            result.fatal_error = str(exc)
            logger.error("FATAL: %s", exc)
            return result

    if dry_run:
        logger.info("[dry-run] patches_dir=%s project_root=%s", patches_dir, project_root)

    if not shutil.which(git_cmd[0]):
        result.fatal_error = f"git not found on PATH: {git_cmd[0]}"
        logger.error("FATAL: %s", result.fatal_error)
        return result

    patch_files = _ordered_patch_paths(sorted(
        p for p in patches_dir.iterdir()
        if p.is_file() and p.suffix == ".patch"
    ))
    if not patch_files:
        # Empty archive is non-fatal — the repo just has no local patches.
        logger.info("no patches in %s", patches_dir)
        return result

    newly_applied: list[str] = []
    # Resolve once outside the loop: callers may override BUNDLE_AFFECTING_PATCHES
    # via the ``bundle_affecting`` argument; we use that set (or the default)
    # to decide which patch outcomes force a desktop rebuild.
    if bundle_affecting is not None:
        bundle_affecting_set: set[str] = set(bundle_affecting)
    else:
        bundle_affecting_set = set(BUNDLE_AFFECTING_PATCHES)
    for patch_path in patch_files:
        name = patch_path.name
        try:
            meta = _read_meta(patch_path)
            # Skip retired patches (D.4 disposition). A retired patch's intent
            # is upstream-native OR accepted-as-no-op; the archive keeps the
            # file for traceability, but the self-heal must not try to apply
            # or report drift on it.
            if meta.get("retired") is True:
                logger.info("skip retired: %s — %s",
                            name, meta.get("retired_reason", ""))
                continue
            if dry_run:
                state, _ = _dry_run_patch_state(git_cmd, patch_path, project_root)
                if state == "would-apply":
                    newly_applied.append(name)
                    logger.info("[dry-run] WOULD APPLY %s", name)
                elif state == "already-applied":
                    result.patches_applied.append(name)
                    logger.info("[dry-run] already applied: %s", name)
                else:
                    result.patches_drifted.append((name, "would-drift (dry-run)"))
                    logger.info("[dry-run] WOULD DRIFT: %s", name)
                continue

            reverse = subprocess.run(
                [*git_cmd, "apply", "--check", "--reverse", str(patch_path)],
                cwd=str(project_root),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
                check=False,
            )
            if reverse.returncode == 0:
                # Already on disk → idempotent skip, recorded as applied
                result.patches_applied.append(name)
                continue

            check = subprocess.run(
                [*git_cmd, "apply", "--check", str(patch_path)],
                cwd=str(project_root),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
                check=False,
            )
            if check.returncode != 0:
                reason = _first_failing_hunk(check.stderr or "")
                result.patches_drifted.append((name, reason))
                logger.warning("DRIFT: %s — %s", name, reason)
                continue

            apply = subprocess.run(
                [*git_cmd, "apply", str(patch_path)],
                cwd=str(project_root),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
                check=False,
            )
            if apply.returncode != 0:
                reason = _first_failing_hunk(apply.stderr or "")
                result.patches_drifted.append((name, reason))
                logger.warning("APPLY FAIL: %s — %s", name, reason)
                continue

            newly_applied.append(name)
            result.patches_applied.append(name)
            logger.info("✓ applied %s", name)

            # Marker verify (E.3) — read the marker list from the sidecar and
            # confirm the expected string is in the source file. A failed
            # marker means the patch "applied" but the runtime semantics did
            # not land — this is the trap the new sidecar catches.
            for marker in meta.get("marker_strings") or []:
                target_relpath = meta.get("target_relpath")
                if not target_relpath:
                    break
                target = project_root / target_relpath
                if not target.is_file():
                    result.patches_with_marker_fail.append((name, marker))
                    logger.error("MARKER MISSING (no file): %s — %s", name, target)
                    break
                try:
                    with target.open("r", encoding="utf-8", errors="replace") as fh:
                        content = fh.read()
                except OSError:
                    result.patches_with_marker_fail.append((name, marker))
                    break
                if marker not in content:
                    result.patches_with_marker_fail.append((name, marker))
                    logger.error("MARKER MISSING: %s — %r", name, marker)
        except subprocess.TimeoutExpired:
            result.fatal_error = f"git apply timeout for {name}"
            logger.error("FATAL: %s", result.fatal_error)
            return result
        except Exception as exc:
            result.fatal_error = f"unexpected error applying {name}: {exc}"
            logger.exception("FATAL: %s", result.fatal_error)
            return result

    # Bundle-affecting patches re-applied (newly) OR drifted → force rebuild.
    if any(name in bundle_affecting_set for name in newly_applied):
        result.bundle_rebuild_required = True
    if any(name in bundle_affecting_set for name, _ in result.patches_drifted):
        result.bundle_rebuild_required = True

    return result


def _dry_run_patch_state(git_cmd: list[str], patch_path: Path, project_root: Path) -> tuple[str, str]:
    """Return ``(state, detail)`` for a patch under ``--dry-run``.

    States: ``already-applied``, ``would-apply``, ``would-drift``.
    """
    reverse = subprocess.run(
        [*git_cmd, "apply", "--check", "--reverse", str(patch_path)],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
        check=False,
    )
    if reverse.returncode == 0:
        return ("already-applied", "")
    check = subprocess.run(
        [*git_cmd, "apply", "--check", str(patch_path)],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
        check=False,
    )
    if check.returncode == 0:
        return ("would-apply", "")
    return ("would-drift", _first_failing_hunk(check.stderr or ""))


# ---------------------------------------------------------------------------
# verify_runtime_files
# ---------------------------------------------------------------------------


def _bundle_index_path(win_unpacked: Path) -> Path | None:
    """Return the newest ``index-*.js`` under the deployed bundle (or None)."""
    assets = win_unpacked / "resources" / "app.asar.unpacked" / "dist" / "assets"
    if not assets.is_dir():
        return None
    candidates = sorted(assets.glob("index-*.js"))
    return candidates[-1] if candidates else None


def _check_seal_hash(win_unpacked: Path, index_path: Path) -> bool:
    """True when the (binary) sealed ``app.asar`` contains the index hash.

    The hash string used is the file stem (``index-ABC123``), which is the
    same string ``repack-once.ps1:77`` writes into the seal so the QA check
    at ``post_update_qa.py:319-339`` can confirm the sealed archive was
    built FROM the deployed bundle.
    """
    seal = win_unpacked / "resources" / "app.asar"
    if not seal.is_file():
        return False
    try:
        with seal.open("rb") as fh:
            return index_path.stem.encode("utf-8") in fh.read()
    except OSError:
        return False


def _schedule_repack(repack_script: Path | None, dry_run: bool) -> bool:
    """Schedule the repack template +5min out via ``schtasks``.

    Returns True when a job was created (or WOULD be created in dry-run).
    Mocked in unit tests via :func:`schedule_repack_for_tests`.
    """
    if repack_script is None or not repack_script.is_file():
        logger.warning("repack script not found; cannot schedule")
        return False
    if dry_run:
        logger.info("[dry-run] WOULD schedule %s at +%d min", repack_script, REPACK_DELAY_MINUTES)
        return True
    when = (datetime.now() + timedelta(minutes=REPACK_DELAY_MINUTES)).strftime("%H:%M")
    task_name = "Hermes_PostUpdateRepack"
    cmd = [
        "schtasks", "/create", "/tn", task_name, "/tr",
        f'powershell -NoProfile -ExecutionPolicy Bypass -File "{repack_script}"',
        "/sc", "once", "/st", when, "/f",
    ]
    try:
        # errors="replace": schtasks on a Chinese Windows writes cp936 (GBK)
        # bytes; text=True would decode as UTF-8 and raise UnicodeDecodeError
        # in the reader thread (2026-12-09/10 desktop-update-handoff.log).
        result = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=15, check=False)
        if result.returncode != 0:
            logger.warning("schtasks create failed: %s", (result.stderr or "").strip()[:200])
            return False
        logger.info("scheduled %s at %s", task_name, when)
        return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("schtasks scheduling error: %s", exc)
        return False


def _telegram_send(text: str, dry_run: bool = False) -> bool:
    """Best-effort Telegram send. Reads ``TELEGRAM_BOT_TOKEN`` from ``.env``.

    In dry-run mode, logs the message instead of sending.
    """
    if dry_run:
        logger.info("[dry-run] telegram: %s", text.splitlines()[0][:120])
        return True
    env_path = Path(os.environ.get("HERMES_HOME", str(Path.home() / "AppData/Local/hermes"))) / ".env"
    token = None
    try:
        if env_path.is_file():
            with env_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("TELEGRAM_BOT_TOKEN="):
                        token = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
    except OSError:
        pass
    if not token:
        logger.warning("no TELEGRAM_BOT_TOKEN in %s; cannot notify", env_path)
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=15) as r:
            return r.status == 200
    except Exception as exc:
        logger.warning("telegram send failed: %s", exc)
        return False


def verify_runtime_files(
    *,
    project_root: Path | None = None,
    repack_script: Path | None = None,
    dry_run: bool = False,
    schedule_repack: Callable | None = None,
    telegram_sender: Callable | None = None,
) -> RuntimeVerifyResult:
    """Check the deployed Desktop bundle for the v0.21.2 ICU-crash class (R6).

    All checks are independent — a single failure sets the corresponding
    field to False and we exit the loop with the appropriate remediation.

    Remediation ladder (D.2):
      1. Schedule the repack template (R4 fix).
      2. Telegram the user with the missing files.
      3. Set ``fatal_error`` so the caller exits 9 (m3 GUI loud failure).

    The default repack and Telegram helpers are the production paths. Tests
    inject ``schedule_repack`` / ``telegram_sender`` so they can assert on
    the calls without touching real ``schtasks`` / Telegram.
    """
    if project_root is None:
        # Derived default (2026-09-16): defuses bare calls (windows.ps1 selfheal-verify
        # wiring calls this with no args). cwd-independent: resolves to the repo root
        # containing this module (hermes_cli/ -> repo root).
        project_root = Path(__file__).resolve().parent.parent
    result = RuntimeVerifyResult()
    win_unpacked = find_win_unpacked(project_root)
    if not win_unpacked.is_dir():
        result.fatal_error = f"win-unpacked missing: {win_unpacked}"
        logger.error("FATAL: %s", result.fatal_error)
        return result

    index_path = _bundle_index_path(win_unpacked)
    result.bundle_index_present = index_path is not None

    app_asar = win_unpacked / "resources" / "app.asar"
    result.app_asar_present = app_asar.is_file()
    if result.app_asar_present:
        try:
            asar_bytes = app_asar.stat().st_size
        except OSError:
            asar_bytes = 0
        # Two deployed layouts exist (2026-12-10):
        #   packed   — renderer bundle lives INSIDE app.asar  (>= 5 MB)
        #   unpacked — renderer bundle lives under
        #              resources/app.asar.unpacked/dist/assets and app.asar is
        #              only a small seal embedding the deployed index hash.
        # The 5 MB floor only applies to the packed layout; the unpacked
        # layout is covered by bundle_index_present + seal_hash_match.
        result.app_asar_size_ok = (
            asar_bytes >= APP_ASAR_MIN_BYTES if index_path is None else asar_bytes > 0
        )
    result.icudtl_dat_present = (win_unpacked / "icudtl.dat").is_file()
    result.resources_pak_present = (win_unpacked / "resources.pak").is_file()
    locales_dir = win_unpacked / "locales"
    try:
        result.locales_present = locales_dir.is_dir() and any(locales_dir.glob("*.pak"))
    except OSError:
        result.locales_present = False

    if index_path is not None:
        result.seal_hash_match = _check_seal_hash(win_unpacked, index_path)
    else:
        result.seal_hash_match = False

    if result.all_ok():
        logger.info("runtime files verified OK at %s", win_unpacked)
        return result

    # Failure path: schedule + telegram + fatal_error
    scheduler = schedule_repack or (lambda script: _schedule_repack(script, dry_run))
    sender = telegram_sender or (lambda text: _telegram_send(text, dry_run))

    if repack_script is None:
        repack_script = find_repo_repack_script(project_root)
    result.repack_scheduled = bool(scheduler(repack_script))

    missing = [
        name
        for name, ok in (
            ("app.asar", result.app_asar_present),
            ("app.asar size", result.app_asar_size_ok),
            ("icudtl.dat", result.icudtl_dat_present),
            ("resources.pak", result.resources_pak_present),
            ("locales/*.pak", result.locales_present),
            ("app.asar.unpacked/dist/assets/index-*.js", result.bundle_index_present),
            ("sealed app.asar bundle hash", result.seal_hash_match),
        )
        if not ok
    ]
    msg = (
        "Hermes update self-heal: runtime verification FAILED.\n"
        f"Missing or invalid: {', '.join(missing)}\n"
        f"Repack scheduled: {result.repack_scheduled}\n"
        "Run `hermes debug share` if this persists."
    )
    result.telegram_sent = bool(sender(msg))
    result.fatal_error = f"runtime verification failed: {', '.join(missing)}"
    logger.error("FATAL: %s", result.fatal_error)
    return result


# ---------------------------------------------------------------------------
# CLI (E.4 dry-run)
# ---------------------------------------------------------------------------


def _build_argparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hermes_cli.update_cmd_selfheal",
        description="Hermes update self-heal: patch restore + runtime verify.",
    )
    parser.add_argument("--yes", action="store_true",
                        help="auto-confirm (always required; we never prompt in this module)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report only; no mutation, no Telegram, exit 0")
    parser.add_argument("--project-root", type=Path, default=None,
                        help="override PROJECT_ROOT (default: repo containing this module)")
    parser.add_argument("--patches-dir", type=Path, default=None,
                        help="override patches dir (default: legacy primary → repo mirror → ~/.hermes-patches)")
    parser.add_argument("--gateway-mode", action="store_true",
                        help="called from a Windows gateway process; relaxes timeout")
    parser.add_argument("--verify-runtime-files", action="store_true",
                        help="run verify_runtime_files instead of restore_patches")
    return parser


def _default_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    args = _build_argparser().parse_args(argv)
    project_root = args.project_root or _default_project_root()

    if args.dry_run:
        logger.info("[dry-run] project_root=%s patches_dir=%s", project_root, args.patches_dir)

    if args.verify_runtime_files:
        result = verify_runtime_files(
            project_root=project_root,
            dry_run=args.dry_run,
        )
        for field in dataclasses.fields(result):
            value = getattr(result, field.name)
            logger.info("runtime.%s = %s", field.name, value)
        if args.dry_run:
            return 0
        return 0 if result.all_ok() else 9

    patches_dir = args.patches_dir
    if patches_dir is None:
        try:
            patches_dir = resolve_patches_dir(project_root)
        except FileNotFoundError as exc:
            logger.error("FATAL: %s", exc)
            return 9

    try:
        result = restore_patches(
            project_root=project_root,
            patches_dir=patches_dir,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        # Loud failure contract (E.1): any uncaught exception in the
        # self-heal path is fatal. The caller (windows.ps1 / update_cmd)
        # must NOT silently swallow this — exit 9 so the GUI shows the
        # error card and post_update_qa.py Telegrams the user.
        logger.error("FATAL: %s", exc)
        return 9
    for name in result.patches_applied:
        logger.info("applied: %s", name)
    for name, reason in result.patches_drifted:
        logger.info("drifted: %s — %s", name, reason)
    for name, marker in result.patches_with_marker_fail:
        logger.info("marker-fail: %s — %r", name, marker)
    logger.info("bundle_rebuild_required=%s fatal_error=%s",
                result.bundle_rebuild_required, result.fatal_error)

    if args.dry_run:
        return 0
    if result.fatal_error or result.patches_with_marker_fail:
        return 9
    if result.patches_drifted:
        # Drift is recoverable; the user is informed via Telegram from the
        # caller. Exit 0 because the update can still complete safely.
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
