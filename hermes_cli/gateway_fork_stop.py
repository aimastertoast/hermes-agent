"""Make a successful ``gateway stop`` tell the truth when Hermes Desktop is attached — FORK-OWNED.

**The bug (measured 2026-12-14, 03:45–03:48).** With the Desktop open, `hermes gateway stop -y`
run during a gateway cold boot drained/reaped the booting gateways and printed
``✓ Stopped gateway for this profile`` (rc 0). The Desktop then re-ensured its backend — the
renderer's API calls fail, so its dial loop spawns a replacement — and a fresh gateway was up
23 s later (ready at 03:47:46). From the user's chair the command is a no-op: it *claims* the
gateway is stopped, and the gateway runs anyway. The revival is the Desktop's deliberate
policy (the local backend must be up for the UI), so the CLI cannot cancel it — but it must
not imply otherwise. Nothing else on this host supervises the gateway: with no
``Hermes_Gateway`` Scheduled Task and no Startup entry, an unattached stop really does stay
down, and the boot window is already covered by the unsupervised-orphan reaper.

The fork's ``hermes_cli/main.py`` calls this after every ``gateway stop`` that did not exit in
a failure path. ``--all`` is exempt: the Desktop's own uninstall/update drain runs
``gateway stop --all`` with that flag, and it restarts the backend afterwards by design.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

# Executable-path markers of a Hermes Desktop MAIN process (the window owner, not an Electron
# helper). The packaged app lives under `<install>/apps/desktop/release/win-unpacked/Hermes.exe`;
# the CLI entry point (`<install>/bin/hermes.exe`) deliberately matches none of these.
_DESKTOP_EXE_MARKERS = (
    "win-unpacked/hermes",
    "apps/desktop/release",
    "hermes.app/contents/macos",  # macOS bundle: .../Hermes.app/Contents/MacOS/Hermes
    "hermes-desktop",  # Linux package / AppImage entry
)
_ELECTRON_EXE_SUFFIXES = ("/electron.exe", "/electron")
_ELECTRON_HELPER_TYPE_PREFIX = "--type="


@dataclass(frozen=True)
class DesktopProcess:
    """A running Hermes Desktop main process."""

    pid: int
    executable: str


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _same_home(left: str | Path, right: str | Path) -> bool:
    return _norm(left) == _norm(right)


def _is_desktop_main(executable: str, cmdline: list[str]) -> bool:
    """Whether *executable*/*cmdline* name the Desktop's main process (helpers excluded)."""
    if any(arg.startswith(_ELECTRON_HELPER_TYPE_PREFIX) for arg in cmdline):
        return False
    exe_norm = str(executable).replace("\\", "/").lower()
    if any(marker in exe_norm for marker in _DESKTOP_EXE_MARKERS):
        return True
    if exe_norm.endswith(_ELECTRON_EXE_SUFFIXES):
        # Dev launch (`electron apps/desktop/...`): the app directory rides in the arguments.
        return any("apps/desktop" in arg.replace("\\", "/").lower() for arg in cmdline)
    return False


def _effective_home(environ: dict[str, str]) -> Path:
    """The home a Desktop process would manage, from its own environment."""
    raw = str(environ.get("HERMES_HOME") or "").strip()
    if raw:
        return Path(os.path.expanduser(os.path.expandvars(raw)))
    from hermes_constants import _platform_default_hermes_home

    return _platform_default_hermes_home(environ, Path.home)


def _manages_home(proc, our_home: Path) -> bool:
    """Whether *proc* (a Desktop main) manages OUR home — a Desktop for another HERMES_HOME
    (e2e sandboxes) must not produce this warning."""
    try:
        environ = proc.environ()
    except Exception:
        # Environment unreadable (e.g. cross-user): assume the platform default, which is
        # where an env-less Desktop lands, and only warn when that is our home.
        from hermes_constants import _platform_default_hermes_home

        return _same_home(_platform_default_hermes_home(os.environ, Path.home), our_home)
    return _same_home(_effective_home(environ), our_home)


def desktop_main_processes(
    *,
    our_home: Path | None = None,
    iter_processes: Callable[..., object] | None = None,
) -> list[DesktopProcess]:
    """Every Hermes Desktop main process managing this install's home."""
    try:
        import psutil  # type: ignore
    except ImportError:
        return []
    if our_home is None:
        from hermes_constants import get_hermes_home

        our_home = get_hermes_home()
    iter_processes = iter_processes or psutil.process_iter
    found: list[DesktopProcess] = []
    for proc in iter_processes(attrs=["pid", "name", "exe", "cmdline"]):
        try:
            info = proc.info
            executable = str(info.get("exe") or "")
            cmdline = [str(part) for part in (info.get("cmdline") or [])]
            if not _is_desktop_main(executable, cmdline) or not _manages_home(proc, our_home):
                continue
            found.append(DesktopProcess(pid=int(info["pid"]), executable=executable or cmdline[0]))
        except Exception:
            continue
    return found


def note_stop_outcome(args, *, desktops: list[DesktopProcess] | None = None) -> None:
    """Append the truth to a ``gateway stop``: a running Desktop restarts the gateway anyway.

    Advisory only — it must never turn a successful stop into a traceback (a psutil hiccup,
    an unreadable environment), hence the blanket guard.
    """
    try:
        _note_stop_outcome(args, desktops=desktops)
    except Exception:  # pragma: no cover - defensive: a stop that worked stays a stop that worked
        logger.debug("gateway stop desktop note failed", exc_info=True)


def _note_stop_outcome(args, *, desktops: list[DesktopProcess] | None = None) -> None:
    if getattr(args, "gateway_command", None) != "stop":
        return
    if getattr(args, "all", False):
        return
    if desktops is None:
        desktops = desktop_main_processes()
    if not desktops:
        return
    from hermes_cli.cli_output import print_warning

    desktop = desktops[0]
    print_warning(
        f"gateway stop does not hold while Hermes Desktop (PID {desktop.pid}) is running: "
        "the Desktop re-ensures its local backend whenever that gateway exits."
    )
    print("  The Desktop starts a replacement as soon as it notices, so the stop is usually")
    print("  undone within ~30 s — from the GUI this reads as a no-op. To keep the gateway")
    print("  stopped, quit Hermes Desktop first (tray menu → Quit Hermes, or the app menu),")
    print("  then run the stop again.")
