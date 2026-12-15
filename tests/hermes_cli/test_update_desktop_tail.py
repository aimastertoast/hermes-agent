"""A Desktop-spawned command must leave an owed source-update tail to ``hermes update``.

The tail holds the update lock, and the lock's live marker fences the gateway
(``update_paused``). A Desktop command that ran the tail inline fenced the very gateway it
was booting, so the Desktop could not start at all -- the repair meant to fix the install
was the thing that broke it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from hermes_cli import venv_sync
from hermes_cli.update_desktop_tail import desktop_owes_tail


@pytest.mark.parametrize(
    "command",
    [
        ["gateway", "ensure"],
        ["gateway", "ensure", "--json"],
        ["gateway", "restart"],
        ["gateway", "stop", "--all"],
        ["gateway", "run", "--quiet"],
        ["config", "get", "updates.pre_update_backup", "--json"],
        ["hermes_cli.desktop_update_verify"],
        ["hermes_cli.update_verification"],
        ["hermes_cli.source_check"],
        ["hermes_cli.source_check_fork"],
        ["hermes_cli.backup_sqlite"],
    ],
)
def test_desktop_commands_own_the_tail(command: list[str]) -> None:
    # The raw command line and the script's own argv are passed empty: the module
    # identity is read off them, and the test runner's own argv must not decide
    # whether a launch is exempt.
    assert desktop_owes_tail(command, raw_argv=[], script_argv=[]) is True


@pytest.mark.parametrize(
    "command",
    [
        [],
        ["update"],
        ["chat"],
        ["pm", "repair"],
        ["gateway", "status"],
        ["config", "set"],
        ["desktop"],
    ],
)
def test_other_commands_keep_the_tail(command: list[str]) -> None:
    assert desktop_owes_tail(command, raw_argv=[], script_argv=[]) is False


@pytest.mark.parametrize(
    "command",
    [
        # The gateway's own launch, in EVERY shape. The update lock's marker is what
        # fences the gateway, so a gateway that claims the lock fences ITSELF -- and the
        # Desktop's child and an installed service's launch are the same command.
        ["gateway", "run"],
        ["gateway", "run", "--quiet"],
        ["gateway", "run", "--quiet", "--idle-exit"],
        ["gateway", "run", "--idle-exit"],
        ["gateway", "run", "--replace"],
    ],
)
def test_every_gateway_run_owes_the_tail(command: list[str]) -> None:
    assert desktop_owes_tail(command, raw_argv=[], script_argv=[]) is True


#: The Desktop's plugin installer runs as a MODULE. The parsed command carries the name in
#: the ``--run-module`` launcher shape but not in the ``-m``/baked-in shapes (``command_argv``
#: sees ``['ensure', '--json', ...]`` or ``[]`` there), so the exemption reads the raw command
#: line -- and the module's FILE in ``sys.argv[0]`` (``script_argv``), which is the one
#: identity that survives every shape, INCLUDING a relaunch.
_PLUGIN_INSTALLER_LAUNCHES: list[tuple[list[str], list[str]]] = [
    # the preflight: `python -P -m hermes_cli.default_plugins ensure --json --timeout 30`
    (
        ["ensure", "--json", "--timeout", "30"],
        [
            r"C:\python\python.exe", "-P", "-m", "hermes_cli.default_plugins",
            "ensure", "--json", "--timeout", "30",
        ],
    ),
    # the launcher script: `python -I --run-module hermes_cli.default_plugins ensure`
    (
        ["ensure"],
        [
            r"C:\python\python.exe", "-I", "--run-module", "hermes_cli.default_plugins",
            "ensure",
        ],
    ),
    # the detached installer child: the module is baked into a `-c` script
    (
        [],
        [
            r"C:\python\python.exe", "-I", "-c",
            "import os, sys, runpy; os.environ.pop('PYTHONHOME', None); "
            "sys.path.insert(0, 'C:\\\\checkout'); import hermes_bootstrap; "
            "runpy.run_module('hermes_cli.default_plugins', run_name='__main__', alter_sys=True)",
        ],
    ),
]


@pytest.mark.parametrize(("command", "raw_argv"), _PLUGIN_INSTALLER_LAUNCHES)
def test_the_desktops_plugin_installer_owns_the_tail(
    command: list[str], raw_argv: list[str]
) -> None:
    """The plugin installer the Desktop spawns must leave the owed tail to ``hermes update``.

    It is the same trap as the Desktop's own commands: it took the update lock on
    2026-12-14, the live marker fenced the gateway, and the Desktop's boot gate parked on
    the marker its own boot had created -- every plugin disconnected for the length of the
    tail's product build.
    """
    assert desktop_owes_tail(command, raw_argv=raw_argv, script_argv=[]) is True


def test_the_relaunched_installer_is_still_exempt() -> None:
    """The relaunch rewrites the command line, and the module name is lost in it.

    The relaunch rewrites the launch into ``python -I -c "<prefix>exec(<repr of the
    module's body>)"``, and the repr escapes the module name, so the raw scan cannot see
    it. The module's own FILE is still in ``sys.argv[0]`` (``runpy`` puts it there), and
    that is what the exemption reads. Without it the Desktop's plugin installer --
    relaunched because the install was stale -- would run the owed tail inline, take the
    update lock and fence the gateway it was installing plugins for.
    """
    raw_argv = [
        r"C:\python\python.exe", "-I", "-c",
        "exec('...runpy.run_module(\\'hermes_cli.default_plugins\\', run_name=\\'__main__\\')')",
    ]
    script_argv = [r"C:\checkout\hermes_cli\default_plugins.py", "ensure"]

    assert desktop_owes_tail(["ensure"], raw_argv=raw_argv, script_argv=script_argv) is True


def test_an_ordinary_script_path_is_not_a_module_name() -> None:
    """``sys.argv[0]`` is the script's path for every script launch, not a module name."""
    script_argv = [r"C:\checkout\hermes_cli\main.py", "chat"]

    assert desktop_owes_tail(["chat"], raw_argv=[], script_argv=script_argv) is False


def test_the_cmd_launcher_shape_names_its_module_in_the_first_argument() -> None:
    """The published ``.cmd`` launcher hides its interpreter options behind base64.

    It takes ``--run-module <module>`` as its FIRST argument and runs the module in the
    same process, so the module name never reaches the interpreter's own record: the
    exemption has to read it from the script's argv or the installer is not exempt at all
    (and it takes the update lock, which fences the gateway).
    """
    raw_argv = [
        r"C:\python\python.exe", "-I", "-c", "import base64; exec(base64.b64decode('...'))",
        "--run-module", "hermes_cli.default_plugins", "ensure", "--json", "--timeout", "30",
    ]
    script_argv = ["-c", "--run-module", "hermes_cli.default_plugins", "ensure",
                   "--json", "--timeout", "30"]

    assert desktop_owes_tail(["ensure", "--json", "--timeout", "30"], raw_argv=raw_argv,
                              script_argv=script_argv) is True


def test_a_module_flag_further_along_is_not_the_launchers_protocol() -> None:
    """``--run-module`` as an ordinary argument is not the launcher naming a module."""
    script_argv = ["-c", "chat", "--run-module", "hermes_cli.default_plugins"]

    assert desktop_owes_tail(["chat"], raw_argv=[], script_argv=script_argv) is False


def test_hermes_update_still_runs_the_tail() -> None:
    """The control: the tail's own owner must not be exempted."""
    raw_argv = [
        r"C:\python\python.exe", "-I", "-c",
        "import os, sys, runpy; import hermes_bootstrap; "
        "runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)",
        "update", "--yes",
    ]

    assert desktop_owes_tail(["update"], raw_argv=raw_argv, script_argv=[]) is False


def test_a_later_argument_is_not_read_as_a_module_flag() -> None:
    """A value that happens to look like the launcher's flag is not the launch itself.

    Module identity lives in the interpreter's own options, at the head of the command line.
    Scanning the whole argv would let an ordinary argument exempt a launch from the tail.
    """
    raw_argv = [
        r"C:\python\python.exe",
        "-m",
        "hermes_cli.main",
        "chat",
        "--run-module",
        "hermes_cli.default_plugins",
    ]

    assert desktop_owes_tail(["chat"], raw_argv=raw_argv, script_argv=[]) is False


def test_a_module_named_after_several_options_is_read() -> None:
    """The scan reaches a module named behind options a fixed window stopped short of.

    ``python -I -X utf8 -m hermes_cli.default_plugins`` names the module after three
    interpreter options. The exemption missed it, so the installer took the update lock
    and fenced the gateway it was installing plugins for.
    """
    raw_argv = [
        r"C:\python\python.exe", "-I", "-X", "utf8", "-m", "hermes_cli.default_plugins",
        "ensure",
    ]

    assert desktop_owes_tail(["ensure"], raw_argv=raw_argv, script_argv=[]) is True


def test_the_value_of_an_option_is_not_read_as_a_module_flag() -> None:
    """``-W`` takes its value as the next token, so that token is a value, not a flag."""
    raw_argv = [
        r"C:\python\python.exe", "-W", "--run-module", "hermes_cli.default_plugins",
        "ensure",
    ]

    assert desktop_owes_tail(["ensure"], raw_argv=raw_argv, script_argv=[]) is False


def test_a_script_name_ends_the_option_scan() -> None:
    """Everything after the script belongs to the program, not to the interpreter.

    Reading it would exempt an ordinary launch from the tail on the strength of an
    argument the program happened to be given.
    """
    raw_argv = [
        r"C:\python\python.exe",
        r"C:\checkout\hermes_cli\main.py",
        "--run-module",
        "hermes_cli.default_plugins",
    ]

    assert desktop_owes_tail(["chat"], raw_argv=raw_argv, script_argv=[]) is False


def _owing_checkout(tmp_path: Path, monkeypatch) -> Path:
    """A checkout whose dependencies are current and whose completion tail is still owed."""
    import hermes_cli._launchers
    import pm
    import pm.environments

    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='example'\n", encoding="utf-8")
    (root / "install-stamp.json").write_text('{"updateMechanism": "self"}', encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.setattr(pm, "venv_is_current", lambda **kw: True)
    monkeypatch.setattr(pm.environments, "owning_home_root", lambda _root: None)
    monkeypatch.setattr(
        hermes_cli._launchers, "resolve_store_python",
        lambda _root, *, publication=False: Path(sys.executable),
    )
    monkeypatch.setattr(venv_sync, "_tree_matches_completed_stamp", lambda _root: False)
    venv_sync.arm_completion(root)
    return root


def test_desktop_backend_boot_leaves_the_tail_owed(tmp_path, monkeypatch, capsys) -> None:
    """The Desktop's backend boot must not take the update lock or run the tail."""
    root = _owing_checkout(tmp_path, monkeypatch)
    ran: list[tuple] = []
    monkeypatch.setattr(venv_sync, "_finish_source_update", lambda *a, **k: ran.append(a))

    assert venv_sync.prepare_launch(root, ["gateway", "ensure", "--json"]) is None

    assert ran == [], "the Desktop's backend boot ran the completion tail inline"
    assert "a source update is unfinished" in capsys.readouterr().err
    assert venv_sync.completion_pending_path(root).is_file(), "the tail was dropped instead of owed"


def test_the_desktops_pre_update_snapshot_leaves_the_tail_owed(tmp_path, monkeypatch) -> None:
    """The state.db pre-flight runs the tail with a 30s timeout: an inline tail cancels
    the update it was supposed to protect."""
    root = _owing_checkout(tmp_path, monkeypatch)
    ran: list[tuple] = []
    monkeypatch.setattr(venv_sync, "_finish_source_update", lambda *a, **k: ran.append(a))

    venv_sync.prepare_launch(root, ["--run-module", "hermes_cli.backup_sqlite", str(tmp_path / "home")])

    assert ran == [], "the pre-update snapshot ran the completion tail inline"


def test_the_desktops_pre_update_gateway_stop_leaves_the_tail_owed(tmp_path, monkeypatch) -> None:
    """``gateway stop --all`` runs before the update: an inline tail there holds the
    update lock the update itself is about to take."""
    root = _owing_checkout(tmp_path, monkeypatch)
    ran: list[tuple] = []
    monkeypatch.setattr(venv_sync, "_finish_source_update", lambda *a, **k: ran.append(a))

    venv_sync.prepare_launch(root, ["gateway", "stop", "--all"])

    assert ran == [], "the pre-update gateway stop ran the completion tail inline"


def test_an_ordinary_command_still_runs_the_tail(tmp_path, monkeypatch) -> None:
    """The control: a command the user ran in a shell still completes the owed tail."""
    root = _owing_checkout(tmp_path, monkeypatch)
    ran: list[tuple] = []
    monkeypatch.setattr(venv_sync, "_finish_source_update", lambda *a, **k: ran.append(a))

    venv_sync.prepare_launch(root, ["chat"])

    assert ran, "the completion tail stopped running for ordinary launches"


def test_the_desktops_plugin_installer_leaves_the_tail_owed(tmp_path, monkeypatch) -> None:
    """The Desktop's plugin installer must not take the update lock or run the tail.

    This is the launch that broke the 2026-12-14 cold boot: the installer child ran the
    owed tail inline, so the marker the Desktop's own boot created fenced the gateway and
    parked the boot gate.
    """
    root = _owing_checkout(tmp_path, monkeypatch)
    ran: list[tuple] = []
    monkeypatch.setattr(venv_sync, "_finish_source_update", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(
        sys,
        "orig_argv",
        [
            sys.executable, "-I", "-c",
            "import os, sys, runpy; import hermes_bootstrap; "
            "runpy.run_module('hermes_cli.default_plugins', run_name='__main__', alter_sys=True)",
        ],
        raising=False,
    )

    venv_sync.prepare_launch(root, [])

    assert ran == [], "the Desktop's plugin installer ran the completion tail inline"
    assert venv_sync.completion_pending_path(root).is_file(), "the tail was dropped instead of owed"


def test_a_stale_install_does_not_make_a_desktops_command_claim_the_update_lock(
    tmp_path, monkeypatch
) -> None:
    """A stale install must not push the Desktop's own command into the update lock.

    The claim writes the live update marker, and the marker fences the gateway the Desktop
    is starting -- the Desktop then boots into "Gateway draining (update_paused)" and every
    plugin shows disconnected. On 2026-12-14 the Desktop's own ``gateway ensure`` claimed
    the marker 18 seconds into its run, because the exemption only applied to an install
    whose dependencies were already current, and this install was not.
    """
    import pm
    from hermes_cli import update_lock

    root = _owing_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "venv_is_current", lambda **kw: False)

    claims: list[str] = []
    real_acquire = update_lock.UpdateLock.acquire

    def recording_acquire(self) -> bool:
        claims.append(str(self.path))
        return real_acquire(self)

    monkeypatch.setattr(update_lock.UpdateLock, "acquire", recording_acquire)
    ran: list[tuple] = []
    monkeypatch.setattr(venv_sync, "_finish_source_update", lambda *a, **k: ran.append(a))

    venv_sync.prepare_launch(root, ["gateway", "ensure", "--json"])

    assert claims == [], "the Desktop's command claimed the update lock (and fenced the gateway)"
    assert ran == [], "the Desktop's command ran the completion tail inline"
    assert venv_sync.completion_pending_path(root).is_file(), "the tail was dropped instead of owed"


def test_the_gateways_own_launch_does_not_claim_the_update_lock(tmp_path, monkeypatch) -> None:
    """The gateway the Desktop starts must not fence itself either.

    The Desktop's ``gateway ensure`` spawns ``gateway run``; that child runs the same
    launch path, so a stale install would have the child claim the marker and drain
    itself. The gateway is the child of the Desktop's boot, so it is a Desktop command.
    """
    import pm
    from hermes_cli import update_lock

    root = _owing_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "venv_is_current", lambda **kw: False)

    claims: list[str] = []
    real_acquire = update_lock.UpdateLock.acquire

    def recording_acquire(self) -> bool:
        claims.append(str(self.path))
        return real_acquire(self)

    monkeypatch.setattr(update_lock.UpdateLock, "acquire", recording_acquire)
    ran: list[tuple] = []
    monkeypatch.setattr(venv_sync, "_finish_source_update", lambda *a, **k: ran.append(a))

    venv_sync.prepare_launch(root, ["--profile", "default", "gateway", "run", "--quiet"])

    assert claims == [], "the gateway's own launch claimed the update lock (and drained itself)"
    assert ran == [], "the gateway's own launch ran the completion tail inline"


def test_an_installed_services_gateway_run_repairs_without_claiming_the_lock(
    tmp_path, monkeypatch
) -> None:
    """A ``gateway run`` that is NOT the Desktop's own must repair a stale install -- and
    must not claim the update lock to do it.

    The update lock's marker is what fences the gateway ("Gateway draining
    (update_paused)"), so upstream's ordinary path made an installed service's own
    ``gateway run`` drain the very gateway it was starting: it claimed the lock, wrote
    the live marker, and then could not serve.

    The repair that survives is the dependency sync ALONE -- no marker, no tail -- and
    the launch relaunches into the synced generation, exactly as the ordinary path does.
    """
    import pm
    from hermes_cli import update_lock

    root = _owing_checkout(tmp_path, monkeypatch)
    current = {"value": False}
    syncs: list[tuple] = []

    def recording_sync(root_arg, *, arm, borrowed_from=None):
        syncs.append((root_arg, arm))
        current["value"] = True

    monkeypatch.setattr(pm, "venv_is_current", lambda **kw: current["value"])
    monkeypatch.setattr(venv_sync, "_sync_source_dependencies", recording_sync)
    monkeypatch.setattr(venv_sync, "publish_launchers", lambda *a, **k: None)

    claims: list[str] = []
    real_acquire = update_lock.UpdateLock.acquire

    def recording_acquire(self) -> bool:
        claims.append(str(self.path))
        return real_acquire(self)

    monkeypatch.setattr(update_lock.UpdateLock, "acquire", recording_acquire)
    ran: list[tuple] = []
    monkeypatch.setattr(venv_sync, "_finish_source_update", lambda *a, **k: ran.append(a))

    venv_sync.prepare_launch(root, ["gateway", "run"])

    assert claims == [], "the service's gateway launch claimed the update lock (and drained itself)"
    assert ran == [], "the service's gateway launch ran the completion tail inline"
    assert syncs == [(root, False)], "the service's gateway launch did not sync the dependencies"


def test_the_desktops_own_gateway_child_does_not_sync_the_install(tmp_path, monkeypatch) -> None:
    """The Desktop's boot must not wait on a dependency sync.

    The sync takes minutes, and the Desktop's boot gate waits for its ``gateway ensure``
    child. A child that synced would make the boot as slow as the repair -- the symptom
    the user reported -- and a sync that failed would fail the boot with it. The child
    boots on the generation the install already has, and the remedy is printed.
    """
    import pm

    root = _owing_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "venv_is_current", lambda **kw: False)

    syncs: list[tuple] = []
    monkeypatch.setattr(
        venv_sync, "_sync_source_dependencies", lambda *a, **k: syncs.append(a)
    )

    venv_sync.prepare_launch(root, ["gateway", "run", "--quiet"])

    assert syncs == [], "the Desktop's gateway child waited on a dependency sync"


def test_a_held_checkout_lock_stops_the_stale_path_even_without_a_marker(
    tmp_path, monkeypatch, capsys
) -> None:
    """A killed updater's tree still runs, and it holds the checkout lock without a marker.

    The fork must read the lock, not just the marker: booting against a tree that is
    being rewritten is what the ordinary path refuses to do. And the remedy is printed,
    not raised: the bootstrap swallows an exception from here, so a raise would leave the
    user with a vaguer message than this one.
    """
    import pm
    from hermes_cli import update_lock

    root = _owing_checkout(tmp_path, monkeypatch)
    monkeypatch.setattr(pm, "venv_is_current", lambda **kw: False)
    monkeypatch.setattr(update_lock, "read_live_update", lambda *a, **k: None)
    monkeypatch.setattr(update_lock, "checkout_lock_held", lambda *a, **k: True)

    syncs: list[tuple] = []
    monkeypatch.setattr(
        venv_sync, "_sync_source_dependencies", lambda *a, **k: syncs.append(a)
    )

    assert venv_sync.prepare_launch(root, ["gateway", "ensure", "--json"]) is None

    assert syncs == [], "the launch synced a tree an update was still rewriting"
    assert "an update is running against this install" in capsys.readouterr().err
