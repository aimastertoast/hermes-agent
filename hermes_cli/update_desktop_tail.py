"""FORK: the commands the Desktop spawns for itself leave an owed source-update tail alone.

The completion tail (product builds + post-build maintenance) runs under the update lock.
The lock's marker is what the gateway watches, and a live marker fences the gateway
(``update_paused``). The Desktop's own commands travel the same launch path as a user's
shell, so they used to run the tail inline -- and the tail outlived the Desktop's own
timeouts:

    02:39:21  hermes gateway ensure produced no result (exit 7): ... timed out
    02:40:44  Desktop boot failed: hermes gateway ensure produced no result (exit 7)
    02:41:25  Gateway draining (update_paused). Use hermes gateway restart for recovery.
    02:41:26  update in progress (marker); deferring backend start until it finishes

The ``gateway ensure`` the Desktop spawned ran the owed tail inline; the tail took the
update lock, so the marker went live, the gateway the Desktop was starting fenced
itself, and the Desktop's boot gate then parked on the marker its own boot had created.
The repair meant to fix the install was the thing that broke it.

Upstream already exempts the Desktop's recovery diagnostic (``gateway status``) from the
inline tail for exactly this reason. These are the rest of the Desktop's own commands:
the backend boot, the owner restart, the gateway stop the update runs first, the
read-only pre-update config read, the read-only verifications the update hand-off runs,
the update check, and the state.db pre-flight snapshot. The tail belongs to ``hermes
update``: a Desktop-spawned command leaves it owed, and the launch says so where an
operator will read it.

The gateway's own launch is in the list in EVERY shape, and that is not about the
Desktop. The update lock's marker is what fences the gateway, so a gateway that claims
the lock fences ITSELF: upstream's ordinary path claims it for a stale install, which
made an installed service's ``gateway run`` drain the very gateway it was starting --
the same trap, with no Desktop in sight.

Two of those are the update's own front door: the pre-flight snapshot runs the tail with a
30 second timeout, so an inline tail cancels the update it was meant to protect, and the
pre-update gateway stop takes the update lock the update itself is about to take.

The Desktop's plugin installer is the same trap in a different costume, because it is not
a command the Desktop can name. ``hermes_cli.default_plugins`` runs as a MODULE, in three
launch shapes:

    -P -m hermes_cli.default_plugins ensure --json --timeout 30      (the preflight)
    --run-module hermes_cli.default_plugins ensure                    (the launcher script)
    -I -c "... runpy.run_module('hermes_cli.default_plugins', ...)"   (the detached child)

So this module's exemption reads the module identity off the RAW command line, which is
where it survives in the ``-m`` and the baked-in shape: the parsed command does not carry
it there (``command_argv`` sees ``['ensure', '--json', ...]`` and ``[]``). The launcher's
shape does keep the name in the parsed command, but that helps nothing -- the published
``.cmd`` launcher hides its interpreter options behind a base64 payload, takes
``--run-module <module>`` as its FIRST argument and runs the module in the same process,
so that name never reaches the interpreter's record at all.

The module's FILE is the identity that survives EVERY shape, a relaunch included (the
relaunch rebuilds the command line around a repr of the module's body, where the module
name is escaped): ``runpy`` puts the module's own file in ``sys.argv[0]``. So the
exemption reads that as well.

On 2026-12-14 the
detached installer child (pid 30856) ran the owed tail inline: it took the update lock at
16:29, the marker went live, the Desktop's boot gate parked on the marker its own boot had
created, and every plugin showed disconnected for as long as the tail's product build ran
(a web build plus a desktop bundle build, half an hour). The user saw a first start that
failed and a retry that "succeeded" with every plugin disconnected.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence

#: The Desktop's own commands, as ``hermes_cli._parser.command_argv`` returns them. Each one
#: boots or judges the very gateway an inline tail would fence, or reads state the Desktop
#: needs while an update is owed.
_OWNS_TAIL_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("gateway", "ensure"),
    ("gateway", "restart"),
    ("gateway", "stop"),
    ("config", "get"),
    ("hermes_cli.desktop_update_verify",),
    ("hermes_cli.update_verification",),
    ("hermes_cli.source_check",),
    ("hermes_cli.source_check_fork",),
    ("hermes_cli.backup_sqlite",),
)

#: The gateway's own launch, in every shape. The command alone cannot tell the Desktop's
#: child from an installed service's, and it does not have to: BOTH owe the tail, because
#: both would otherwise claim the update lock, and the lock's marker fences the gateway.
_GATEWAY_RUN_COMMAND: tuple[str, ...] = ("gateway", "run")

#: The flag the Desktop's own children carry. The ``gateway ensure`` child keeps it (the
#: gateway stays up for the app's lifetime) and so does the on-demand client, which adds
#: ``--idle-exit``. An installed service and an operator's own ``hermes gateway run`` do
#: not carry it, and they keep the repair of a stale install.
_DESKTOP_CHILD_FLAG = "--quiet"

#: The modules the Desktop spawns for itself, named by module identity. The plugin installer
#: is here because it is the one Desktop launch that also runs while the Desktop's boot gate
#: is watching: it takes the update lock, and the marker that follows fences the gateway the
#: Desktop is trying to start.
_OWNS_TAIL_MODULES: tuple[str, ...] = (
    "hermes_cli.default_plugins",
)

#: The module FILES the Desktop's own children run as, mapped to their module names.
#: ``runpy`` puts the module's own file in ``sys.argv[0]``, and that is the one module
#: identity that survives a RELAUNCH: the relaunch rebuilds the command line around a
#: repr of the module's body, where the module name is escaped and the raw scan cannot
#: see it.
_MODULE_FILES: dict[str, str] = {
    "hermes_cli/default_plugins.py": "hermes_cli.default_plugins",
}

#: ``runpy.run_module('hermes_cli.default_plugins', ...)`` inside a ``-c`` launcher script.
_RUNPY_MODULE_RE = re.compile(r"runpy\.run_module\(\s*['\"]([A-Za-z_][\w.]*)['\"]")

#: The flags that name a module: ``-m`` (the interpreter's own) and ``--run-module`` (the
#: Hermes launcher's).
_MODULE_FLAGS = ("-m", "--run-module")

#: Interpreter options that take their value as the NEXT token. Their value is not a flag
#: and not a module name, so the scan has to step over it.
_VALUE_OPTIONS = ("-X", "-W", "--check-hash-based-pycs")


def process_argv() -> list[str]:
    """This process's raw command line, interpreter included.

    ``sys.argv`` has already lost the module identity in the ``-m`` and baked-in forms: it
    starts at the command, not at the module. ``sys.orig_argv`` is the interpreter's own
    record of what it was asked to run, and it exists on every Python this project
    supports (3.11+).

    Without it the scan has nothing trustworthy to read: ``sys.argv`` starts at the
    COMMAND, so its first element is an ordinary argument, and reading an argument as a
    module flag would exempt an ordinary launch from the tail. So the absence of the
    record is reported as "no raw command line" rather than as a guess.
    """
    original = getattr(sys, "orig_argv", None)
    return list(original) if original else []


def launched_module(
    raw_argv: Sequence[str] | None = None,
    script_argv: Sequence[str] | None = None,
) -> str | None:
    """The Hermes module this process was launched as, read from the raw command line.

    Returns ``None`` when the launch names no module: an ordinary command, a script, or a
    launch shape this does not recognise.

    The scan reads the interpreter's options until the command begins: every option is a
    token that starts with ``-``, and the first token that is not one ends the options (the
    script, or the module's own arguments, starts there). Options that take their value as
    the next token (``-X``, ``-W``, ``--check-hash-based-pycs``) step over it. A fixed
    window would be wrong in both directions: too short to reach a module named after
    several options, and long enough to read an ordinary ARGUMENT as a flag.

    *script_argv* is this process's own ``sys.argv``; it defaults to the running process's,
    and the tests pass it in so every launch shape can be exercised.

    Two shapes do not name the module on the raw command line at all, and both are read
    from *script_argv* instead: the published launcher's ``--run-module`` first argument,
    and the module's own FILE in ``sys.argv[0]`` (``runpy`` puts it there, and it is the
    identity that survives a relaunch).
    """
    argv = list(raw_argv) if raw_argv is not None else process_argv()

    index = 1
    while index < len(argv):
        token = argv[index]
        if token == "--":
            break
        if token in _MODULE_FLAGS:
            if index + 1 < len(argv):
                return argv[index + 1]
            break
        if token == "-c":
            # Everything after the script belongs to the program, not to the interpreter.
            if index + 1 < len(argv):
                match = _RUNPY_MODULE_RE.search(argv[index + 1])
                if match:
                    return match.group(1)
            break
        if token in _VALUE_OPTIONS:
            index += 2
            continue
        if not token.startswith("-"):
            break
        index += 1

    # The published .cmd launcher hides its interpreter options behind a base64 payload, so
    # the module name never reaches the interpreter's own record: the launcher takes it as
    # its FIRST argument (`--run-module <module>`) and runs the module in this same process.
    # Only that first-argument position counts -- a `--run-module` further along is an
    # ordinary argument, and reading it would exempt an ordinary launch from the tail.
    script = list(script_argv) if script_argv is not None else list(sys.argv)
    if script[1:2] == ["--run-module"] and len(script) > 2:
        return script[2]

    # ``runpy`` sets ``sys.argv[0]`` to the module's own file, and that identity survives
    # a RELAUNCH: the relaunch rebuilds the command line around a repr of the module's
    # body, where the module name is escaped and the raw scan above cannot see it. The
    # Desktop's plugin installer is relaunched whenever the install is stale -- and the
    # install was stale -- so without this the installer lost its exemption, ran the owed
    # tail inline, took the update lock and fenced the gateway it was installing plugins
    # for. That is the 2026-12-14 failure, one relaunch away.
    for suffix, name in _MODULE_FILES.items():
        if script and script[0].replace("\\", "/").endswith(suffix):
            return name

    return None


def _is_prefix(command: list[str], prefix: tuple[str, ...]) -> bool:
    """Whether *command* starts with *prefix*."""
    return tuple(command[: len(prefix)]) == prefix


def is_gateway_run(command: list[str]) -> bool:
    """Whether *command* is the gateway's own launch, in any shape."""
    return _is_prefix(command, _GATEWAY_RUN_COMMAND)


def gateway_run_repairs_install(command: list[str]) -> bool:
    """Whether a ``gateway run`` launch may repair the install's dependencies itself.

    The Desktop's own children carry ``--quiet``: the ``gateway ensure`` child, which
    stays up for the app's lifetime, and the on-demand client, which adds ``--idle-exit``.
    An installed service and an operator's own ``hermes gateway run`` do not carry it, and
    they keep the repair: a launch that skipped it would boot on the previous dependency
    generation for good, and nothing would ever heal it.

    The repair is the dependency sync alone, without the update lock's marker: a marker
    would fence the very gateway doing the syncing.
    """
    return is_gateway_run(command) and _DESKTOP_CHILD_FLAG not in command


def desktop_owes_tail(
    command: list[str],
    raw_argv: Sequence[str] | None = None,
    script_argv: Sequence[str] | None = None,
) -> bool:
    """Whether *command* must leave an owed source-update tail to ``hermes update``.

    Every ``gateway run`` is in this list, in every shape: the update lock's marker is
    what fences the gateway, so a gateway that claims the lock fences itself.

    *raw_argv* is this process's raw command line; it defaults to the running process's own,
    and the tests pass it in so every launch shape can be exercised.
    """
    if any(_is_prefix(command, prefix) for prefix in _OWNS_TAIL_COMMANDS):
        return True

    if is_gateway_run(command):
        return True

    module = launched_module(raw_argv, script_argv=script_argv)

    return module is not None and module in _OWNS_TAIL_MODULES
