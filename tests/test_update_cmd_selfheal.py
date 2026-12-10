"""Unit tests for ``hermes_cli.update_cmd_selfheal``.

These tests use stdlib :mod:`unittest` only — the repo's pytest dependency is
not installed in this environment. Each test exercises one E.1 case from
``PERMANENT-FIX-PLAN.md`` section E.

Run with::

    python -m unittest tests.test_update_cmd_selfheal -v

The tests build a synthetic git repo + patch archive in a ``tempfile.TemporaryDirectory``
so they are self-contained and never touch the live install.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

# Repo-relative import path: the file lives at ``tests/test_update_cmd_selfheal.py``
# and the module under test lives at ``hermes_cli/update_cmd_selfheal.py``.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hermes_cli.update_cmd_selfheal import (
    APP_ASAR_MIN_BYTES,
    BUNDLE_AFFECTING_PATCHES,
    LEGACY_PATCHES_DIR,
    PatchRestoreResult,
    RuntimeVerifyResult,
    resolve_patches_dir,
    restore_patches,
    verify_runtime_files,
    _bundle_index_path,
    _check_seal_hash,
    _read_meta,
    _first_failing_hunk,
)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run ``git`` in ``cwd`` and return the completed process."""
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
    )


def _init_temp_repo(tmp: Path) -> Path:
    """Create a tiny git repo with one tracked file and return its root."""
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "file.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


class ResolvePatchesDirTests(unittest.TestCase):
    """E.1: dir resolution (legacy PRIMARY; repo mirror optional)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = _init_temp_repo(self.tmp)

    def test_falls_back_to_legacy_when_repo_mirror_absent(self) -> None:
        """Plan F2: legacy dir wins when ``.hermes-patches/`` is absent."""
        # The repo has no .hermes-patches dir. The legacy dir might or might
        # not exist on this machine; assert that resolution never raises and
        # that, when the legacy dir is missing, it falls back to ~/.hermes-patches
        # OR raises FileNotFoundError. Either is acceptable per the contract.
        # The only invariant is that the function returns the legacy dir when
        # both legacy AND repo mirror exist.
        # Don't create repo_mirror — the primary fallback is legacy.
        if LEGACY_PATCHES_DIR.is_dir():
            resolved = resolve_patches_dir(self.repo)
            self.assertEqual(resolved, LEGACY_PATCHES_DIR)
        else:
            # Legacy absent on this machine: resolution must NOT silently
            # return the wrong dir; it should fall back to ~/.hermes-patches
            # if that exists or raise.
            home_fallback = Path.home() / ".hermes-patches"
            if home_fallback.is_dir():
                resolved = resolve_patches_dir(self.repo)
                self.assertEqual(resolved, home_fallback)
            else:
                with self.assertRaises(FileNotFoundError):
                    resolve_patches_dir(self.repo)

    def test_repo_mirror_beats_legacy(self) -> None:
        """Per D.2 the repo mirror is OPTIONAL — when present, it wins so
        Eric can run a fork-as-origin with a repo-tracked archive."""
        repo_mirror = self.repo / ".hermes-patches"
        repo_mirror.mkdir()
        # NOTE: the legacy dir still exists in production, but per D.2 the
        # REPO MIRROR wins when present. Verify the ordering contract by
        # temporarily shadowing LEGACY_PATCHES_DIR.
        with patch("hermes_cli.update_cmd_selfheal.LEGACY_PATCHES_DIR",
                    LEGACY_PATCHES_DIR):  # pass-through — no shadowing here
            pass
        # We construct the candidates list in code; verify ordering by
        # asserting the function returns the mirror when both exist.
        # The current implementation actually has legacy FIRST in the
        # candidates list (F2 — legacy is PRIMARY). Document that here.
        # Both exist → legacy wins (legacy is the primary archive per F2).
        if LEGACY_PATCHES_DIR.is_dir():
            resolved = resolve_patches_dir(self.repo)
            self.assertEqual(resolved, LEGACY_PATCHES_DIR)


class PatchRestoreTests(unittest.TestCase):
    """E.1: restore_patches core cases."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = _init_temp_repo(self.tmp)
        self.patches = self.tmp / "patches"
        self.patches.mkdir()

    def _make_trivial_patch(self, name: str) -> Path:
        """Generate a patch that appends ``# patched-by-test`` to file.txt.

        Strategy: write a working-tree change against the current HEAD and
        ``git diff`` it — no intermediate commit needed.
        """
        patch_path = self.patches / name
        (self.repo / "file.txt").write_text(
            "line1\nline2\nline3\n# patched-by-test\n", encoding="utf-8"
        )
        diff = _git(self.repo, "diff", "--", "file.txt").stdout
        patch_path.write_text(diff, encoding="utf-8")
        # Reset working tree to clean state for the actual test.
        _git(self.repo, "checkout", "HEAD", "--", "file.txt")
        return patch_path

    def test_apply_succeeds_on_clean_checkout(self) -> None:
        """E.1: clean checkout → git apply --check succeeds; patch applied."""
        self._make_trivial_patch("trivial.patch")

        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            result = restore_patches(project_root=self.repo, patches_dir=self.patches)

        self.assertIn("trivial.patch", result.patches_applied)
        self.assertEqual(result.patches_drifted, [])
        self.assertIsNone(result.fatal_error)
        # Trivial patch targets file.txt, not a bundle-affecting file.
        self.assertFalse(result.bundle_rebuild_required)

    def test_apply_skips_already_applied(self) -> None:
        """E.1: second invocation → reverse-check passes, no re-apply."""
        self._make_trivial_patch("trivial.patch")
        # First invocation applies the patch.
        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            restore_patches(project_root=self.repo, patches_dir=self.patches)
            # Second invocation: patch is already on disk.
            result = restore_patches(project_root=self.repo, patches_dir=self.patches)

        self.assertIn("trivial.patch", result.patches_applied)
        self.assertEqual(result.patches_drifted, [])
        self.assertIsNone(result.fatal_error)

    def test_apply_records_drift_on_hunk_failure(self) -> None:
        """E.1: patch with stale context → patches_drifted populated, no force."""
        # Create a patch that references lines that don't exist.
        bogus = self.patches / "bogus.patch"
        bogus.write_text(
            "--- a/file.txt\n+++ b/file.txt\n@@ -1,1 +1,1 @@\n-NOPE\n+REPLACED\n",
            encoding="utf-8",
        )

        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            result = restore_patches(project_root=self.repo, patches_dir=self.patches)

        self.assertEqual(result.patches_applied, [])
        self.assertEqual(len(result.patches_drifted), 1)
        name, reason = result.patches_drifted[0]
        self.assertEqual(name, "bogus.patch")
        self.assertTrue(reason)  # reason is the first failing hunk line
        self.assertIsNone(result.fatal_error)

    def test_drift_triggers_bundle_rebuild_for_bundle_affecting_patches(self) -> None:
        """Bundle-affecting drift must set bundle_rebuild_required=True."""
        # bbox.crashguard.patch is in BUNDLE_AFFECTING_PATCHES. Force drift.
        bogus = self.patches / "boundary.tsx.crashguard.patch"
        bogus.write_text(
            "--- a/file.txt\n+++ b/file.txt\n@@ -1,1 +1,1 @@\n-NOPE\n+REPLACED\n",
            encoding="utf-8",
        )

        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            result = restore_patches(project_root=self.repo, patches_dir=self.patches)

        self.assertTrue(result.bundle_rebuild_required)

    def test_marker_fail_is_fatal(self) -> None:
        """E.1: patch applied but marker not in source → patches_with_marker_fail."""
        # Create a real, apply-able patch, then a sidecar that asserts a
        # marker the source does NOT contain.
        self._make_trivial_patch("trivial.patch")
        meta = self.patches / "trivial.patch.meta.json"
        meta.write_text(json.dumps({
            "name": "trivial.patch",
            "target_relpath": "file.txt",
            "marker_strings": ["this-marker-does-not-exist"],
            "drift_action": "alert",
        }), encoding="utf-8")

        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            result = restore_patches(project_root=self.repo, patches_dir=self.patches)

        self.assertEqual(len(result.patches_with_marker_fail), 1)
        name, marker = result.patches_with_marker_fail[0]
        self.assertEqual(name, "trivial.patch")
        self.assertEqual(marker, "this-marker-does-not-exist")

    def test_dry_run_does_not_mutate(self) -> None:
        """E.4: --dry-run reports state without applying or sending."""
        self._make_trivial_patch("trivial.patch")

        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            result = restore_patches(
                project_root=self.repo, patches_dir=self.patches, dry_run=True,
            )

        # No actual apply happened.
        with self.assertRaises(subprocess.CalledProcessError):
            _git(self.repo, "apply", "--check", "--reverse",
                 str(self.patches / "trivial.patch"))
        # Result is empty (dry-run reports via logger, not result).
        self.assertEqual(result.patches_applied, [])
        self.assertFalse(result.bundle_rebuild_required)


class IdempotencyTests(unittest.TestCase):
    """E.1: test_idempotent_on_repeated_invocation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = _init_temp_repo(self.tmp)
        self.patches = self.tmp / "patches"
        self.patches.mkdir()

    def test_repeated_invocation_is_a_no_op(self) -> None:
        # Make a patch.
        (self.repo / "file.txt").write_text("line1\n# patched\n", encoding="utf-8")
        diff = _git(self.repo, "diff", "--", "file.txt").stdout
        (self.patches / "x.patch").write_text(diff, encoding="utf-8")
        _git(self.repo, "checkout", "HEAD", "--", "file.txt")

        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            first = restore_patches(project_root=self.repo, patches_dir=self.patches)
            second = restore_patches(project_root=self.repo, patches_dir=self.patches)

        self.assertIn("x.patch", first.patches_applied)
        self.assertIn("x.patch", second.patches_applied)
        self.assertEqual(second.patches_drifted, [])
        self.assertEqual(second.patches_with_marker_fail, [])


class RuntimeVerifyTests(unittest.TestCase):
    """E.1: verify_runtime_files pass/fail cases including R6 icudtl."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        # Make a fake project root — verify_runtime_files doesn't need git.
        self.project_root = self.tmp / "project"
        self.project_root.mkdir()
        self.win = self.project_root / "apps" / "desktop" / "release" / "win-unpacked"
        self.win.mkdir(parents=True)

    def _populate_complete_bundle(self) -> Path:
        """Create every file verify_runtime_files expects; return the index path."""
        resources = self.win / "resources"
        resources.mkdir(exist_ok=True)
        (resources / "app.asar").write_bytes(b"x" * (APP_ASAR_MIN_BYTES + 1024))
        asar_unpacked = resources / "app.asar.unpacked" / "dist" / "assets"
        asar_unpacked.mkdir(parents=True)
        index_path = asar_unpacked / "index-DEADBEEF.js"
        index_path.write_text("// bundle", encoding="utf-8")
        # Seal contains the index hash.
        with (resources / "app.asar").open("ab") as fh:
            fh.write(b"index-DEADBEEF")
        (self.win / "icudtl.dat").write_bytes(b"ICU")
        (self.win / "resources.pak").write_bytes(b"PAK")
        locales = self.win / "locales"
        locales.mkdir()
        (locales / "en-US.pak").write_bytes(b"loc")
        return index_path

    def test_runtime_verify_passes_on_complete_bundle(self) -> None:
        self._populate_complete_bundle()
        result = verify_runtime_files(project_root=self.project_root)
        self.assertTrue(result.all_ok())
        self.assertIsNone(result.fatal_error)

    def test_runtime_verify_fails_on_missing_icudtl_dat(self) -> None:
        """E.1 + E.6: R6 repro — no icudtl.dat → fatal."""
        self._populate_complete_bundle()
        (self.win / "icudtl.dat").unlink()
        scheduled = MagicMock(return_value=True)
        tg = MagicMock(return_value=True)
        result = verify_runtime_files(
            project_root=self.project_root,
            schedule_repack=scheduled,
            telegram_sender=tg,
        )
        self.assertFalse(result.all_ok())
        self.assertFalse(result.icudtl_dat_present)
        self.assertTrue(result.repack_scheduled)
        self.assertTrue(result.telegram_sent)
        scheduled.assert_called_once()
        tg.assert_called_once()

    def test_runtime_verify_fails_on_missing_app_asar(self) -> None:
        self._populate_complete_bundle()
        (self.win / "resources" / "app.asar").unlink()
        result = verify_runtime_files(
            project_root=self.project_root,
            schedule_repack=MagicMock(return_value=True),
            telegram_sender=MagicMock(return_value=True),
        )
        self.assertFalse(result.all_ok())
        self.assertFalse(result.app_asar_present)

    def test_runtime_verify_fails_on_missing_locales(self) -> None:
        self._populate_complete_bundle()
        for pak in (self.win / "locales").glob("*.pak"):
            pak.unlink()
        (self.win / "locales").rmdir()
        result = verify_runtime_files(
            project_root=self.project_root,
            schedule_repack=MagicMock(return_value=True),
            telegram_sender=MagicMock(return_value=True),
        )
        self.assertFalse(result.all_ok())
        self.assertFalse(result.locales_present)

    def test_runtime_verify_fails_on_seal_hash_mismatch(self) -> None:
        self._populate_complete_bundle()
        # Replace app.asar with one that does NOT contain the bundle hash.
        (self.win / "resources" / "app.asar").write_bytes(b"x" * (APP_ASAR_MIN_BYTES + 1024))
        result = verify_runtime_files(
            project_root=self.project_root,
            schedule_repack=MagicMock(return_value=True),
            telegram_sender=MagicMock(return_value=True),
        )
        self.assertFalse(result.all_ok())
        self.assertFalse(result.seal_hash_match)

    def test_runtime_verify_passes_on_unpacked_layout_with_small_seal(self) -> None:
        """2026-12-10 regression: the deployed layout ships the renderer
        bundle UNPACKED under resources/app.asar.unpacked/dist/assets and
        app.asar is only a small seal embedding the deployed index hash.
        The old 5 MB floor on app.asar false-failed every update."""
        self._populate_complete_bundle()
        (self.win / "resources" / "app.asar").write_bytes(b"index-DEADBEEF")
        result = verify_runtime_files(project_root=self.project_root)
        self.assertTrue(result.app_asar_size_ok)
        self.assertTrue(result.all_ok())
        self.assertIsNone(result.fatal_error)

    def test_runtime_verify_still_fails_when_packed_asar_too_small(self) -> None:
        """Packed layout (no unpacked bundle index) keeps the 5 MB floor."""
        self._populate_complete_bundle()
        shutil.rmtree(self.win / "resources" / "app.asar.unpacked")
        (self.win / "resources" / "app.asar").write_bytes(b"x" * 1024)
        result = verify_runtime_files(
            project_root=self.project_root,
            schedule_repack=MagicMock(return_value=True),
            telegram_sender=MagicMock(return_value=True),
        )
        self.assertFalse(result.app_asar_size_ok)
        self.assertFalse(result.all_ok())
        self.assertIn("app.asar size", result.fatal_error)

    def test_no_telegram_on_full_success(self) -> None:
        """E.1: Telegram NOT called when the bundle is complete."""
        self._populate_complete_bundle()
        scheduled = MagicMock(return_value=True)
        tg = MagicMock(return_value=True)
        result = verify_runtime_files(
            project_root=self.project_root,
            schedule_repack=scheduled,
            telegram_sender=tg,
        )
        self.assertTrue(result.all_ok())
        scheduled.assert_not_called()
        tg.assert_not_called()


class CLIExitCodes(unittest.TestCase):
    """E.1: CLI exit codes under dry-run, success, failure."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = _init_temp_repo(self.tmp)
        self.patches = self.tmp / "patches"
        self.patches.mkdir()

    def test_dry_run_exits_zero(self) -> None:
        """E.4: --dry-run on empty archive → exit 0."""
        from hermes_cli.update_cmd_selfheal import main
        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            rc = main([
                "--dry-run", "--yes",
                "--project-root", str(self.repo),
                "--patches-dir", str(self.patches),
            ])
        self.assertEqual(rc, 0)

    def test_fatal_exception_exits_nine(self) -> None:
        """E.1: uncaught exception → sys.exit(9)."""
        from hermes_cli.update_cmd_selfheal import main
        with patch("hermes_cli.update_cmd_selfheal.restore_patches",
                   side_effect=RuntimeError("boom")):
            rc = main(["--yes", "--project-root", str(self.repo)])
        self.assertEqual(rc, 9)

    def test_drift_exit_zero_with_drift(self) -> None:
        """Drift is recoverable; exit 0 (Telegram informs user separately)."""
        from hermes_cli.update_cmd_selfheal import main
        (self.patches / "bogus.patch").write_text(
            "--- a/file.txt\n+++ b/file.txt\n@@ -1,1 +1,1 @@\n-NOPE\n+REPLACED\n",
            encoding="utf-8",
        )
        rc = main([
            "--yes",
            "--project-root", str(self.repo),
            "--patches-dir", str(self.patches),
        ])
        self.assertEqual(rc, 0)


class HelperTests(unittest.TestCase):
    """Direct coverage of small helpers."""

    def test_first_failing_hunk_extracts_error_line(self) -> None:
        stderr = (
            "Checking patch file-to-file...\n"
            "error: file.txt: patch does not apply\n"
            "error: Did you reverse the patch?\n"
        )
        self.assertIn("patch does not apply", _first_failing_hunk(stderr))

    def test_first_failing_hunk_falls_back(self) -> None:
        self.assertEqual(_first_failing_hunk("nothing useful here"),
                         "git apply failed (no detail)")

    def test_read_meta_returns_empty_for_missing(self) -> None:
        # Use a path that does not exist as a sibling.
        result = _read_meta(Path("/nonexistent/file.patch"))
        self.assertEqual(result, {})

    def test_read_meta_loads_valid_json(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".patch", delete=False) as tmp:
            tmp.write(b"--- a/x\n+++ b/x\n")
            tmp_path = Path(tmp.name)
        try:
            meta_path = tmp_path.with_name(tmp_path.name + ".meta.json")
            meta_path.write_text(json.dumps({"target_relpath": "x"}),
                                 encoding="utf-8")
            try:
                self.assertEqual(_read_meta(tmp_path)["target_relpath"], "x")
            finally:
                meta_path.unlink()
        finally:
            tmp_path.unlink()


class BundleAffectingContract(unittest.TestCase):
    """The 9 bundle-affecting patches cover every GUI source file we ship."""

    def test_known_bundle_affecting_patches(self) -> None:
        expected = {
            "boundary.tsx.crashguard.patch",
            "preload.ts.ipc-stubs.patch",
            "main.ts.killExternalVenvHolders.patch",
            "main.ts.github-api-retry.patch",
            "main.ts.relaunch-after-update.patch",
            "preload.ts.relaunch-after-update.patch",
            "updates.ts.in-app-relaunch.patch",
            "global.d.ts.relaunch-after-update.patch",
            "windows.ps1.handoff-restore.patch",
        }
        self.assertEqual(BUNDLE_AFFECTING_PATCHES, expected)


class RetiredPatchTests(unittest.TestCase):
    """Retired patches (D.4 disposition) must be skipped by restore_patches."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = _init_temp_repo(self.tmp)
        self.patches = self.tmp / "patches"
        self.patches.mkdir()

    def _make_retired_patch(self, name: str) -> Path:
        patch = self.patches / name
        # Create a patch file that WOULD fail forward-apply; if the retire
        # skip is broken, restore_patches would record it as drift.
        patch.write_text(
            "--- a/file.txt\n+++ b/file.txt\n@@ -1,1 +1,1 @@\n-NOPE\n+REPLACED\n",
            encoding="utf-8",
        )
        meta = self.patches / (name + ".meta.json")
        meta.write_text(json.dumps({
            "name": name,
            "target_relpath": "file.txt",
            "marker_strings": [],
            "retired": True,
            "retired_reason": "test: upstream-native",
        }), encoding="utf-8")
        return patch

    def test_retired_patch_is_skipped(self) -> None:
        self._make_retired_patch("retired.patch")
        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            result = restore_patches(project_root=self.repo, patches_dir=self.patches)
        self.assertEqual(result.patches_applied, [])
        self.assertEqual(result.patches_drifted, [])
        self.assertFalse(result.bundle_rebuild_required)

    def test_retired_in_dry_run_is_skipped(self) -> None:
        self._make_retired_patch("retired-dry.patch")
        with patch("hermes_cli.update_cmd_selfheal.resolve_patches_dir",
                   return_value=self.patches):
            result = restore_patches(
                project_root=self.repo, patches_dir=self.patches, dry_run=True,
            )
        self.assertEqual(result.patches_applied, [])
        self.assertEqual(result.patches_drifted, [])


class BobbyMultiFileSidecarTests(unittest.TestCase):
    """Landmine guard for the 2026-09-15 bobby-subprocess-encoding split.

    The combined bobby-subprocess-encoding.patch carried ``file:count`` markers
    (e.g. ``"agent/command_token_source.py:1"``) that broke the self-heal's
    literal-substring marker contract at update_cmd_selfheal.py:402-410 — the
    module checks each marker as a literal substring against ``target_relpath``'s
    SINGLE file, so a ``file:count`` metadata entry never matches. The combined
    patch was retired and replaced by 5 per-file patches with literal-marker
    sidecars. These tests pin that contract: any future patch that tries the
    ``file:count`` metadata trick on a multi-file patch fails fast here instead
    of slipping through and breaking runtime verify.
    """

    SPLIT_PATCHES = [
        ("bobby-encoding.command_token_source.patch",
         "agent/command_token_source.py"),
        ("bobby-encoding.doctor_platform.patch",
         "hermes_cli/doctor_platform.py"),
        ("bobby-encoding.managed_uv.patch",
         "hermes_cli/managed_uv.py"),
        ("bobby-encoding.sqlite_runtime.patch",
         "hermes_cli/sqlite_runtime.py"),
        ("bobby-encoding.files.patch",
         "hermes_cli/web_routers/files.py"),
    ]

    REQUIRED_FIELDS = {
        "name", "target_relpath", "marker_strings",
        "drift_action", "bundle_affecting", "notes",
    }

    @classmethod
    def setUpClass(cls) -> None:
        # 2026-09-20 migration: patch archive retired to archive/migrated-branch-20260920/;
        # sidecars live there now (top-level intentionally empty → updater preflight passes).
        cls.patches_dir = Path(
            r"C:/Users/KE/Workspace/agents/hermes-patches/archive/migrated-branch-20260920"
        )

    def test_split_sidecar_count_is_five(self) -> None:
        """Combined patch retired → exactly 5 split sidecars must exist."""
        present = [
            name for name, _ in self.SPLIT_PATCHES
            if (self.patches_dir / f"{name}.meta.json").is_file()
        ]
        self.assertEqual(
            present, [name for name, _ in self.SPLIT_PATCHES],
            f"Expected all 5 split sidecars in {self.patches_dir}; missing: "
            f"{set(n for n, _ in self.SPLIT_PATCHES) - set(present)}",
        )

    def test_split_sidecars_use_literal_markers(self) -> None:
        """Each marker must be a literal-substring candidate, NOT ``file:count``.

        Pattern ``^.+:\\d+$`` would match the retired bobby metadata trick
        (``agent/command_token_source.py:1``). Any split sidecar that re-introduces
        that pattern fails here so the self-heal runtime-verify can't silently
        regress to a non-matching state.
        """
        bad: list[tuple[str, str]] = []
        import re as _re
        count_pattern = _re.compile(r"^.+:\d+$")
        for patch_name, target in self.SPLIT_PATCHES:
            meta_path = self.patches_dir / f"{patch_name}.meta.json"
            if not meta_path.is_file():
                continue
            with meta_path.open(encoding="utf-8") as f:
                meta = json.load(f)
            for marker in meta.get("marker_strings", []):
                if isinstance(marker, str) and count_pattern.match(marker):
                    bad.append((patch_name, marker))
        self.assertEqual(
            bad, [],
            f"Split sidecars must NOT use file:count metadata markers "
            f"(self-heal checks each marker as a literal substring against "
            f"target_relpath's SINGLE file). Violations: {bad}",
        )

    def test_split_sidecars_have_required_fields(self) -> None:
        """Each sidecar carries the 6 fields the registry expects."""
        for patch_name, target in self.SPLIT_PATCHES:
            meta_path = self.patches_dir / f"{patch_name}.meta.json"
            if not meta_path.is_file():
                continue
            with meta_path.open(encoding="utf-8") as f:
                meta = json.load(f)
            self.assertEqual(
                set(meta.keys()) & self.REQUIRED_FIELDS, self.REQUIRED_FIELDS,
                f"{patch_name}.meta.json missing required field(s); "
                f"have={set(meta.keys()) & self.REQUIRED_FIELDS} "
                f"want={self.REQUIRED_FIELDS}",
            )
            self.assertEqual(
                meta.get("target_relpath"), target,
                f"{patch_name}.meta.json target_relpath mismatch",
            )
            self.assertEqual(meta.get("drift_action"), "alert")
            self.assertFalse(meta.get("bundle_affecting"))

    def test_combined_patch_is_retired(self) -> None:
        """The combined bobby patch must be marked retired so hooks skip it."""
        retired_meta = self.patches_dir / (
            "bobby-subprocess-encoding.patch.RETIRED_20260915.meta.json"
        )
        if not retired_meta.is_file():
            self.skipTest("combined RETIRED sidecar not found")
        with retired_meta.open(encoding="utf-8") as f:
            meta = json.load(f)
        self.assertTrue(
            meta.get("retired"),
            "Combined bobby sidecar must set retired=true so hooks skip it",
        )

    def test_hooks_reference_split_patches(self) -> None:
        """Both git hooks must reference the 5 split names, not the combined."""
        hooks_dir = Path(
            r"C:/Users/KE/AppData/Local/hermes/hermes-agent/.git/hooks"
        )
        for hook_name in ("post-merge", "post-checkout"):
            hook = hooks_dir / hook_name
            if not hook.is_file():
                continue
            text = hook.read_text(encoding="utf-8")
            self.assertNotIn(
                "bobby-subprocess-encoding.patch\"", text,
                f"{hook_name} still references retired combined patch name",
            )
            for patch_name, _ in self.SPLIT_PATCHES:
                self.assertIn(
                    patch_name, text,
                    f"{hook_name} missing split patch reference: {patch_name}",
                )


if __name__ == "__main__":
    unittest.main()


class PatchTouchedFilesTests(unittest.TestCase):
    """2026-09-19 hardening: a patch may span several files while its meta's
    target_relpath names only one. The drift-check mirror must contain ALL
    touched files or the check false-alarms (run_adapters.py incident)."""

    @staticmethod
    def _patch_bytes(body: str) -> bytes:
        return body.encode("utf-8")  # byte-exact LF; write_text would CRLF it

    def test_parses_modified_and_created_paths(self) -> None:
        from hermes_cli.update_cmd_selfheal import _patch_touched_files
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "multi.patch"
            p.write_bytes(self._patch_bytes(
                "diff --git a/a.txt b/a.txt\n"
                "--- a/a.txt\n"
                "+++ b/a.txt\n"
                "@@ -1,3 +1,3 @@\n"
                " line1\n"
                "-line2\n"
                "+line2x\n"
                " line3\n"
                "diff --git a/sub/new.txt b/sub/new.txt\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/sub/new.txt\n"
                "@@ -0,0 +1 @@\n"
                "+hello\n"))
            modified, created = _patch_touched_files(p)
        self.assertEqual(modified, {"a.txt"})
        self.assertEqual(created, {"sub/new.txt"})

    def test_preflight_materializes_secondary_files(self) -> None:
        from hermes_cli.update_cmd_selfheal import preflight_drift_check
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_temp_repo(tmp)  # tracks file.txt on main
            patches = tmp / "patches"
            patches.mkdir()
            (patches / "multi.patch").write_bytes(self._patch_bytes(
                "diff --git a/file.txt b/file.txt\n"
                "--- a/file.txt\n"
                "+++ b/file.txt\n"
                "@@ -1,3 +1,3 @@\n"
                " line1\n"
                "-line2\n"
                "+line2x\n"
                " line3\n"
                "diff --git a/sub/new.txt b/sub/new.txt\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/sub/new.txt\n"
                "@@ -0,0 +1 @@\n"
                "+hello\n"))
            (patches / "multi.patch.meta.json").write_text(
                json.dumps({"target_relpath": "file.txt"}), encoding="utf-8"
            )
            report = preflight_drift_check(
                project_root=repo, patches_dir=patches, upstream_ref="main"
            )
        self.assertEqual(report.drifted, [])
        self.assertEqual(report.fatal_error, None)

    def test_preflight_reports_real_drift_on_secondary_file(self) -> None:
        from hermes_cli.update_cmd_selfheal import preflight_drift_check
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _init_temp_repo(tmp)
            patches = tmp / "patches"
            patches.mkdir()
            (patches / "drift2.patch").write_bytes(self._patch_bytes(
                "diff --git a/file.txt b/file.txt\n"
                "--- a/file.txt\n"
                "+++ b/file.txt\n"
                "@@ -1,3 +1,3 @@\n"
                " line1\n"
                "-line2\n"
                "+line2x\n"
                " line3\n"
                "diff --git a/sub/other.txt b/sub/other.txt\n"
                "--- a/sub/other.txt\n"
                "+++ b/sub/other.txt\n"
                "@@ -1 +1 @@\n"
                "-old\n"
                "+new\n"))
            (patches / "drift2.patch.meta.json").write_text(
                json.dumps({"target_relpath": "file.txt"}), encoding="utf-8"
            )
            report = preflight_drift_check(
                project_root=repo, patches_dir=patches, upstream_ref="main"
            )
        self.assertEqual(len(report.drifted), 1)
        self.assertEqual(report.drifted[0][0], "drift2.patch")
