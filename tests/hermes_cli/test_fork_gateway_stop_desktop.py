"""`gateway stop` must tell the truth when Hermes Desktop holds the gateway up.

Measured 2026-12-14: with the Desktop open, a stop during a gateway cold boot printed
``✓ Stopped gateway for this profile`` (rc 0) and the Desktop's re-ensure had a fresh gateway
ready 23 s later. The fork appends ``note_stop_outcome`` to ``hermes_cli.main.cmd_gateway``;
these tests pin both the Desktop detection and the wiring.
"""

from __future__ import annotations

import os
from argparse import Namespace
from pathlib import Path

from hermes_cli.gateway_fork_stop import (
    DesktopProcess,
    _is_desktop_main,
    desktop_main_processes,
    note_stop_outcome,
)

WIN_UNPACKED_MAIN = (
    r"C:\Users\KE\AppData\Local\hermes\hermes-agent\apps\desktop\release\win-unpacked\Hermes.exe"
)
CLI_ENTRY = r"C:\Users\KE\AppData\Local\hermes\bin\hermes.exe"
ELECTRON_EXE = r"C:\Users\KE\AppData\Local\hermes\hermes-agent\node_modules\electron\dist\electron.exe"


def _platform_default() -> Path:
    from hermes_constants import _platform_default_hermes_home

    return _platform_default_hermes_home(os.environ, Path.home)


class _FakeProc:
    """The psutil surface ``desktop_main_processes`` touches: ``.info`` and ``.environ()``."""

    def __init__(self, pid: int, exe: str, cmdline: list[str], environ=None, environ_raises=False):
        self.info = {"pid": pid, "name": os.path.basename(exe), "exe": exe, "cmdline": cmdline}
        self._environ = environ or {}
        self._environ_raises = environ_raises

    def environ(self):
        if self._environ_raises:
            raise PermissionError("environ unreadable")
        return dict(self._environ)


def test_packaged_desktop_main_is_recognised():
    assert _is_desktop_main(WIN_UNPACKED_MAIN, [WIN_UNPACKED_MAIN]) is True


def test_electron_helpers_are_not_the_main_process():
    assert _is_desktop_main(WIN_UNPACKED_MAIN, [WIN_UNPACKED_MAIN, "--type=renderer"]) is False
    assert _is_desktop_main(WIN_UNPACKED_MAIN, [WIN_UNPACKED_MAIN, "--type=gpu-process"]) is False


def test_the_cli_entry_is_not_a_desktop():
    assert _is_desktop_main(CLI_ENTRY, [CLI_ENTRY, "gateway", "stop"]) is False


def test_a_dev_electron_launch_counts_only_with_the_desktop_app_dir():
    assert _is_desktop_main(ELECTRON_EXE, [ELECTRON_EXE, r"C:\hermes\apps\desktop"]) is True
    assert _is_desktop_main(ELECTRON_EXE, [ELECTRON_EXE, r"C:\other\app"]) is False


def test_finds_the_attached_desktop_and_skips_helpers_and_other_homes():
    procs = [
        _FakeProc(5256, WIN_UNPACKED_MAIN, [WIN_UNPACKED_MAIN]),
        _FakeProc(2768, WIN_UNPACKED_MAIN, [WIN_UNPACKED_MAIN, "--type=renderer"]),
        _FakeProc(9001, WIN_UNPACKED_MAIN, [WIN_UNPACKED_MAIN], environ={"HERMES_HOME": r"C:\sandbox-home"}),
        _FakeProc(7000, CLI_ENTRY, [CLI_ENTRY, "gateway", "stop"]),
    ]

    found = desktop_main_processes(our_home=_platform_default(), iter_processes=lambda attrs: procs)

    assert [desktop.pid for desktop in found] == [5256]


def test_an_unreadable_environment_still_counts_when_our_home_is_the_platform_default():
    procs = [_FakeProc(5256, WIN_UNPACKED_MAIN, [WIN_UNPACKED_MAIN], environ_raises=True)]

    assert desktop_main_processes(our_home=_platform_default(), iter_processes=lambda attrs: procs)
    assert not desktop_main_processes(our_home=Path("C:/sandbox-home"), iter_processes=lambda attrs: procs)


def test_stop_with_an_attached_desktop_says_the_stop_will_not_hold(capsys):
    note_stop_outcome(
        Namespace(gateway_command="stop", all=False),
        desktops=[DesktopProcess(pid=5256, executable=WIN_UNPACKED_MAIN)],
    )

    out = capsys.readouterr().out
    assert "does not hold while Hermes Desktop (PID 5256) is running" in out
    assert "Quit Hermes" in out


def test_every_other_verb_and_all_profile_stop_stay_silent(capsys):
    desktops = [DesktopProcess(pid=5256, executable=WIN_UNPACKED_MAIN)]

    note_stop_outcome(Namespace(gateway_command="start", all=False), desktops=desktops)
    note_stop_outcome(Namespace(gateway_command="restart", all=False), desktops=desktops)
    note_stop_outcome(Namespace(gateway_command="stop", all=True), desktops=desktops)
    note_stop_outcome(Namespace(gateway_command="stop", all=False), desktops=[])

    assert capsys.readouterr().out == ""


def test_a_detection_failure_never_turns_a_successful_stop_into_a_traceback(monkeypatch, capsys):
    def boom():
        raise RuntimeError("psutil exploded")

    monkeypatch.setattr("hermes_cli.gateway_fork_stop.desktop_main_processes", boom)

    note_stop_outcome(Namespace(gateway_command="stop", all=False))

    assert capsys.readouterr().out == ""


def test_cmd_gateway_runs_the_stop_note_after_the_gateway_command():
    # Source-level, like the desktop wiring tests: importing hermes_cli.gateway touches the
    # install manifest, which home_io_guard refuses for the real home.
    source = (Path(__file__).resolve().parents[2] / "hermes_cli" / "main.py").read_text(encoding="utf-8")
    start = source.index("def cmd_gateway(args):")
    end = source.index("def cmd_proxy(args):", start)
    body = source[start:end]

    forwarded = body.index("gateway_command(args)")
    imported = body.index("from hermes_cli.gateway_fork_stop import note_stop_outcome")
    noted = body.index("note_stop_outcome(args)")

    assert forwarded < imported < noted
