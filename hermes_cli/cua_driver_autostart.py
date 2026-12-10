"""Re-point the Windows cua-driver autostart task at the pinned binary.

The driver registers a logon scheduled task whose action points at a *versioned*
binary path, so every PM pin bump leaves that task targeting a directory Hermes
no longer installs. Upstream defers the re-registration to a manual elevated
command; this module repairs the existing task in place and swaps a stale
resident, and never creates a task the user never asked for.

Re-registration goes through the driver's own ``autostart enable``: it is the
only writer that stores the action verbatim. ``schtasks /Change /TR`` re-quotes
the action, which breaks the nested quoting the driver's launcher needs.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass

from hermes_cli._subprocess_compat import windows_hide_flags

TASK_NAME = "cua-driver-serve"
_QUERY_TIMEOUT = 15
_DRIVER_TIMEOUT = 120
_XML_DECLARATION = re.compile(r"<\?xml.*?\?>", re.DOTALL)
_FILE_PATH = re.compile(r"""-FilePath\s+(?:'([^']+)'|"([^"]+)"|(\S+))""")
# Hosts that merely wrap another program; their path is never the driver.
_INTERPRETERS = frozenset(
    {
        "cmd.exe",
        "cscript.exe",
        "explorer.exe",
        "mshta.exe",
        "powershell.exe",
        "pwsh.exe",
        "regsvr32.exe",
        "rundll32.exe",
        "wscript.exe",
    }
)


@dataclass(frozen=True)
class TaskAction:
    """The action a scheduled task runs."""

    command: str
    arguments: str
    binary: str | None


@dataclass(frozen=True)
class AutostartRepair:
    """Outcome of a repair attempt.

    ``ok`` means there is nothing left for the caller to do (either the task is
    correct, or there is no task at all). ``changed`` says whether the machine
    was actually touched.
    """

    ok: bool
    changed: bool
    message: str


def _decode_xml(raw: bytes) -> str:
    """Decode schtasks output.

    schtasks writes UTF-16 bytes but its XML declaration can claim a different
    encoding, so the declaration is dropped before parsing (a byte parser would
    reject the mismatch).
    """
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16", errors="replace")
    elif b"\x00" in raw[:64]:
        text = raw.decode("utf-16-le", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    return _XML_DECLARATION.sub("", text, count=1)


def _binary_from_arguments(arguments: str) -> str | None:
    """The binary a ``Start-Process -FilePath '...'`` argument launches."""
    match = _FILE_PATH.search(arguments)
    if not match:
        return None
    return next((group for group in match.groups() if group), None)


def parse_task_action(raw: bytes) -> TaskAction | None:
    """Read a task's action out of ``schtasks /Query /XML`` output."""
    from defusedxml import ElementTree as SafeET

    try:
        root = SafeET.fromstring(_decode_xml(raw))
    except (ValueError, SyntaxError):
        return None
    exec_node = root.find(".//{*}Exec")
    if exec_node is None:
        return None
    command = (exec_node.findtext("{*}Command") or "").strip()
    arguments = (exec_node.findtext("{*}Arguments") or "").strip()
    binary = _binary_from_arguments(arguments)
    if binary is None:
        candidate = command.strip('"').lower()
        if candidate.endswith(".exe") and candidate not in _INTERPRETERS:
            binary = command.strip('"')
    return TaskAction(command=command, arguments=arguments, binary=binary)


def _run(cmd: list[str], *, timeout: int, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        timeout=timeout,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        creationflags=windows_hide_flags(),
        check=False,
    )


def query_task(task_name: str = TASK_NAME) -> tuple[bool, TaskAction | None]:
    """Return ``(exists, action)`` for a scheduled task."""
    try:
        result = _run(
            ["schtasks.exe", "/Query", "/TN", task_name, "/XML"],
            timeout=_QUERY_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return False, None
    if result.returncode:
        return False, None
    return True, parse_task_action(result.stdout)


def pinned_binary() -> str | None:
    """The PM-pinned cua-driver binary path.

    Deliberately not ``resolve_cua_driver_cmd()``: that honours the
    ``HERMES_CUA_DRIVER_CMD`` override, and this module only ever touches an
    install Hermes manages, never a user-selected external binary.
    """
    import pm

    installed = pm.installed_package("cua-driver")
    if installed is None or installed.binary is None:
        return None
    return str(installed.binary)


def _same_path(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    normalize = lambda value: os.path.normcase(os.path.normpath(value.strip().strip('"')))
    return normalize(left) == normalize(right)


def _driver_autostart(binary: str, verb: str) -> bool:
    """Run the driver's own ``autostart <verb>`` from its pinned directory."""
    try:
        result = _run(
            [binary, "autostart", verb],
            timeout=_DRIVER_TIMEOUT,
            cwd=os.path.dirname(binary),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _kill_stale_residents(pin: str) -> int:
    """Kill running cua-driver processes that are not the pinned binary."""
    try:
        import psutil
    except ImportError:
        return 0
    killed = 0
    for proc in psutil.process_iter(["name", "exe"]):
        try:
            if (proc.info.get("name") or "").lower() != "cua-driver.exe":
                continue
            if _same_path(proc.info.get("exe"), pin):
                continue
            proc.kill()
            killed += 1
        except (psutil.Error, OSError):
            continue
    return killed


def repair_autostart_registration(
    *, task_name: str = TASK_NAME, binary: str | None = None
) -> AutostartRepair:
    """Repair an existing cua-driver autostart task so it runs the pinned binary.

    Never creates a task, never prompts for elevation, and never raises.
    """
    if sys.platform != "win32":
        return AutostartRepair(ok=True, changed=False, message="")

    pin = binary or pinned_binary()
    if not pin:
        return AutostartRepair(
            ok=False,
            changed=False,
            message="cua-driver's pinned binary is missing; cannot repair its autostart task.",
        )

    exists, action = query_task(task_name)
    if not exists or action is None:
        return AutostartRepair(
            ok=True,
            changed=False,
            message=f"No '{task_name}' scheduled task; nothing to repair.",
        )

    if _same_path(action.binary, pin):
        killed = _kill_stale_residents(pin)
        message = "cua-driver autostart task already targets the pinned binary."
        if killed:
            _driver_autostart(pin, "kick")
            message += f" Replaced {killed} stale cua-driver process(es)."
        return AutostartRepair(ok=True, changed=bool(killed), message=message)

    if task_name != TASK_NAME:
        # The driver only registers its own task; rewriting an arbitrary task
        # would need `schtasks`, whose /Change re-quotes the action and breaks
        # the nested PowerShell quoting the driver relies on.
        return AutostartRepair(
            ok=False,
            changed=False,
            message=f"'{task_name}' is not the driver's own autostart task; only '{TASK_NAME}' can be re-registered.",
        )

    # The driver's own `autostart enable` is the only writer that stores the
    # action verbatim. It runs from the pinned directory and registers the
    # pinned path, keeping the quoting its own launch wrapper needs.
    _driver_autostart(pin, "enable")
    _, repaired_action = query_task(task_name)
    if not (repaired_action and _same_path(repaired_action.binary, pin)):
        stale = action.binary or "an unknown binary"
        return AutostartRepair(
            ok=False,
            changed=False,
            message=f"cua-driver autostart task still targets {stale}; re-registration failed.",
        )

    killed = _kill_stale_residents(pin)
    if killed:
        _driver_autostart(pin, "kick")
    message = "Re-registered the cua-driver autostart task for the pinned binary."
    if killed:
        message += f" Replaced {killed} stale cua-driver process(es)."
    return AutostartRepair(ok=True, changed=True, message=message)


def _refresh_cua_driver_on_windows() -> None:
    """Reconcile the pinned cua-driver and repair its autostart task.

    Upstream's Windows branch only prints a deferral: re-registering a logon
    task needs elevation, so it asks the user to run a command by hand. The
    driver's own ``autostart enable`` needs no elevation of its own, so the
    fork repairs the task in place instead of deferring.
    """
    import pm

    from hermes_cli import update_cmd_maint as maint

    if not maint._load_updates_cfg().get("refresh_cua_driver", True):
        return
    if os.environ.get("HERMES_CUA_DRIVER_CMD", "").strip():
        return
    if pm.installed_package("cua-driver", allow_outdated=True) is None:
        return

    pin = pinned_binary()
    if pin is None:
        # Installed but not at the pin: bring it forward so the task can be
        # re-pointed at the binary the lockfile actually names.
        print("\n→ Upgrading pinned cua-driver (Computer Use)...")
        pm.ensure("cua-driver", explicit=True)
        pin = pinned_binary()

    repair = repair_autostart_registration(binary=pin)
    if repair.message:
        print(f"  {repair.message}")
    if not repair.ok and pin:
        print("  Re-register it with:")
        print(f'    cd "{os.path.dirname(pin)}" && cua-driver.exe autostart enable')


def install_autostart_repair() -> None:
    """Make the post-update notices repair the cua-driver autostart task.

    Upstream's ``_refresh_cua_driver_after_update`` stays untouched: upstream
    tests call it directly, and its bytes must survive every merge. The fork
    swaps it only for the duration of the post-update notices, which is the
    one caller that matters, and restores whatever was there afterwards.
    """
    import importlib

    maint = importlib.import_module("hermes_cli.update_cmd_maint")
    notices = getattr(maint, "_print_post_update_notices_and_self_heals", None)
    if notices is None or getattr(notices, "_fork_cua_autostart_repair", False):
        return

    def _notices_with_repair() -> None:
        original = maint._refresh_cua_driver_after_update

        def _refresh() -> None:
            if sys.platform != "win32":
                original()
                return
            _refresh_cua_driver_on_windows()

        maint._refresh_cua_driver_after_update = _refresh
        try:
            notices()
        finally:
            maint._refresh_cua_driver_after_update = original

    _notices_with_repair._fork_cua_autostart_repair = True  # type: ignore[attr-defined]
    maint._print_post_update_notices_and_self_heals = _notices_with_repair
