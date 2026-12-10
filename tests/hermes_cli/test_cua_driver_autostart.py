"""Tests for the Windows cua-driver autostart repair."""

from __future__ import annotations

import pytest

from hermes_cli import cua_driver_autostart as cda

DRIVER_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Date>2026-12-10T00:00:00</Date></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>KE\\KE</UserId><LogonType>InteractiveToken</LogonType>
    <RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy></Settings>
  <Actions Context="Author">
    <Exec>
      <Command>powershell.exe</Command>
      <Arguments>-NoProfile -WindowStyle Hidden -NonInteractive -Command "Start-Process -FilePath '{driver}' -ArgumentList 'serve' -WindowStyle Hidden -WorkingDirectory 'C:\\Users\\KE'"</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _xml(driver: str, encoding: str = "utf-8") -> bytes:
    body = DRIVER_XML.format(driver=driver)
    if encoding == "utf-16-le":
        return body.encode("utf-16-le")
    return body.encode(encoding)


def test_parses_task_binary_out_of_arguments() -> None:
    action = cda.parse_task_action(_xml(r"C:\pinned\cua-driver.exe"))
    assert action is not None
    assert action.binary == r"C:\pinned\cua-driver.exe"
    assert action.command == "powershell.exe"


def test_parses_utf16_bytes_with_a_false_declaration() -> None:
    """schtasks emits UTF-16 bytes but declares UTF-16 while the shell sees UTF-8."""
    action = cda.parse_task_action(_xml(r"C:\pinned\cua-driver.exe", encoding="utf-16-le"))
    assert action is not None
    assert action.binary == r"C:\pinned\cua-driver.exe"


def test_uses_command_when_arguments_carry_no_file_path() -> None:
    raw = (
        b'<?xml version="1.0" encoding="UTF-16"?>'
        b"<Task><Actions><Exec><Command>C:\\pinned\\cua-driver.exe</Command>"
        b"<Arguments>serve</Arguments></Exec></Actions></Task>"
    )
    action = cda.parse_task_action(raw)
    assert action is not None
    assert action.binary == r"C:\pinned\cua-driver.exe"


def test_interpreter_command_is_not_treated_as_the_driver() -> None:
    raw = (
        b'<?xml version="1.0" encoding="UTF-16"?>'
        b"<Task><Actions><Exec><Command>powershell.exe</Command>"
        b"<Arguments>serve</Arguments></Exec></Actions></Task>"
    )
    action = cda.parse_task_action(raw)
    assert action is not None
    assert action.binary is None


def test_repair_does_nothing_when_no_task_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cda, "query_task", lambda name: (False, None))
    monkeypatch.setattr(
        cda, "_driver_autostart", lambda *a, **k: pytest.fail("must not touch a missing task")
    )
    repair = cda.repair_autostart_registration(binary=r"C:\pinned\cua-driver.exe")
    assert repair.ok
    assert not repair.changed
    assert "No 'cua-driver-serve' scheduled task" in repair.message


def test_repair_reports_a_current_task_as_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    action = cda.parse_task_action(_xml(r"C:\pinned\cua-driver.exe"))
    monkeypatch.setattr(cda, "query_task", lambda name: (True, action))
    monkeypatch.setattr(cda, "_kill_stale_residents", lambda pin: 0)
    repair = cda.repair_autostart_registration(binary=r"C:\pinned\cua-driver.exe")
    assert repair.ok
    assert not repair.changed
    assert "already targets the pinned binary" in repair.message


def test_repair_reregisters_a_stale_task(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = cda.parse_task_action(_xml(r"C:\old\cua-driver.exe"))
    current = cda.parse_task_action(_xml(r"C:\pinned\cua-driver.exe"))
    queries: list[str] = []
    calls: list[str] = []

    def fake_query(name: str) -> tuple[bool, cda.TaskAction | None]:
        queries.append(name)
        return (True, stale if len(queries) == 1 else current)

    def fake_driver(binary: str, verb: str) -> bool:
        calls.append(verb)
        return True

    monkeypatch.setattr(cda, "query_task", fake_query)
    monkeypatch.setattr(cda, "_driver_autostart", fake_driver)
    monkeypatch.setattr(cda, "_kill_stale_residents", lambda pin: 0)

    repair = cda.repair_autostart_registration(binary=r"C:\pinned\cua-driver.exe")
    assert repair.ok
    assert repair.changed
    assert calls == ["enable"]
    assert "Re-registered" in repair.message


def test_repair_refuses_to_rewrite_a_task_the_driver_does_not_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the driver's own task can be re-registered; never touch another one."""
    stale = cda.parse_task_action(_xml(r"C:\old\cua-driver.exe"))
    monkeypatch.setattr(cda, "query_task", lambda name: (True, stale))
    monkeypatch.setattr(
        cda, "_driver_autostart", lambda *a, **k: pytest.fail("must not touch a foreign task")
    )

    repair = cda.repair_autostart_registration(
        task_name="someone-elses-task", binary=r"C:\pinned\cua-driver.exe"
    )
    assert not repair.ok
    assert not repair.changed
    assert "someone-elses-task" in repair.message


def test_repair_failure_reports_the_stale_target(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = cda.parse_task_action(_xml(r"C:\old\cua-driver.exe"))
    monkeypatch.setattr(cda, "query_task", lambda name: (True, stale))
    monkeypatch.setattr(cda, "_driver_autostart", lambda *a, **k: False)

    repair = cda.repair_autostart_registration(binary=r"C:\pinned\cua-driver.exe")
    assert not repair.ok
    assert not repair.changed
    assert r"C:\old\cua-driver.exe" in repair.message


def test_repair_swaps_a_stale_resident(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = cda.parse_task_action(_xml(r"C:\old\cua-driver.exe"))
    current = cda.parse_task_action(_xml(r"C:\pinned\cua-driver.exe"))
    calls: list[str] = []
    queries: list[str] = []

    def fake_query(name: str) -> tuple[bool, cda.TaskAction | None]:
        queries.append(name)
        return (True, stale if len(queries) == 1 else current)

    def fake_driver(binary: str, verb: str) -> bool:
        calls.append(verb)
        return True

    monkeypatch.setattr(cda, "query_task", fake_query)
    monkeypatch.setattr(cda, "_driver_autostart", fake_driver)
    monkeypatch.setattr(cda, "_kill_stale_residents", lambda pin: 2)

    repair = cda.repair_autostart_registration(binary=r"C:\pinned\cua-driver.exe")
    assert repair.ok
    assert calls == ["enable", "kick"]
    assert "2 stale cua-driver process" in repair.message


def _fake_pm(monkeypatch: pytest.MonkeyPatch, binary: str) -> None:
    """PM reports cua-driver installed at ``binary`` (both pinned and outdated lookups)."""
    import pm
    from types import SimpleNamespace

    monkeypatch.setattr(
        pm,
        "installed_package",
        lambda *args, **kwargs: SimpleNamespace(binary=binary),
    )


def test_update_flow_repairs_the_task_instead_of_deferring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The post-update notices must repair the task, not print a deferral."""
    import sys

    from hermes_cli import update_cmd_maint as maint

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(maint, "_load_updates_cfg", lambda: {"refresh_cua_driver": True})
    monkeypatch.delenv("HERMES_CUA_DRIVER_CMD", raising=False)
    _fake_pm(monkeypatch, r"C:\pinned\cua-driver.exe")

    repaired: list[str] = []
    monkeypatch.setattr(
        cda,
        "repair_autostart_registration",
        lambda **kwargs: repaired.append("repair")
        or cda.AutostartRepair(ok=True, changed=True, message="repaired"),
    )
    # The notices function calls the refresh the way upstream's tuple does:
    # resolved from the module globals at call time.
    monkeypatch.setattr(
        maint,
        "_print_post_update_notices_and_self_heals",
        lambda: maint._refresh_cua_driver_after_update(),
    )

    original = maint._refresh_cua_driver_after_update
    cda.install_autostart_repair()
    maint._print_post_update_notices_and_self_heals()

    assert repaired == ["repair"]
    assert maint._refresh_cua_driver_after_update is original


def test_non_windows_refresh_is_left_to_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from hermes_cli import update_cmd_maint as maint

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        maint,
        "_print_post_update_notices_and_self_heals",
        lambda: maint._refresh_cua_driver_after_update(),
    )
    monkeypatch.setattr(
        cda,
        "repair_autostart_registration",
        lambda **kwargs: pytest.fail("must not repair on a non-Windows host"),
    )

    called: list[str] = []
    monkeypatch.setattr(maint, "_refresh_cua_driver_after_update", lambda: called.append("upstream"))

    cda.install_autostart_repair()
    maint._print_post_update_notices_and_self_heals()

    assert called == ["upstream"]


def test_importing_maint_installs_the_repair() -> None:
    """The install call lives at maint's bottom, so importing maint installs it.

    Every update path funnels through ``hermes_cli.update_cmd_maint`` -- including the
    standalone ``source_completion.py`` prepared child, which never imports
    ``hermes_cli.update_cmd`` -- so maint itself is the one install point that
    covers them all.
    """
    from hermes_cli import update_cmd_maint as maint

    notices = getattr(maint, "_print_post_update_notices_and_self_heals", None)
    assert notices is not None, "upstream's notices function disappeared from maint"
    assert getattr(notices, "_fork_cua_autostart_repair", False), (
        "importing update_cmd_maint did not install the cua-driver autostart repair"
    )


def test_missing_notices_function_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    """A renamed/removed notices function must not break maint's import."""
    import importlib

    from hermes_cli import update_cmd_maint as maint

    original = maint._print_post_update_notices_and_self_heals
    monkeypatch.delattr(maint, "_print_post_update_notices_and_self_heals")
    try:
        import hermes_cli.cua_driver_autostart as cda_module

        cda_module.install_autostart_repair()
    finally:
        maint._print_post_update_notices_and_self_heals = original
    assert maint._print_post_update_notices_and_self_heals is original
