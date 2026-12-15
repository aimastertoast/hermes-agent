"""FORK: the launch policy that keeps the Desktop's own commands out of the update lock.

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
update lock, so the marker went live, the gateway the Desktop was starting fenced itself,
and the Desktop's boot gate then parked on the marker its own boot had created. The repair
meant to fix the install was the thing that broke it.

**Why this module exists (fork policy).** The policy is a few dozen lines, and
``hermes_cli/venv_sync.py`` is upstream's hottest launch-path file: upstream rewrites it
often, and it is union-listed, so every line the fork keeps in it is a line upstream has to
edit in the same place to collide (a collision aborts ``hermes update`` -- the GUI's
"Update failed (exit 1)" banner). The policy therefore lives HERE, and only a thin call
site stays in the upstream file.

The gateway's own launch is in the policy in EVERY shape, and that is not about the
Desktop. The update lock's marker is what fences the gateway, so a gateway that claims the
lock fences ITSELF: upstream's ordinary path claims it for a stale install, which made an
installed service's ``gateway run`` drain the very gateway it was starting -- the same
trap, with no Desktop in sight.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ForkLaunchPolicy:
    """What the fork's launch policy decided about one launch.

    *owed_to_cli*: the launch leaves an owed source-update tail to ``hermes update``. The
    tail must not run inline: it holds the update lock, and the lock's live marker fences
    the gateway.

    *abort*: the launch stops here and boots on the install it already has. The remedy is
    printed, not raised: the bootstrap swallows an exception from the launch path
    (``hermes_bootstrap.py``), so a raise would leave the user with a vaguer message.
    """

    owed_to_cli: bool = False
    abort: bool = False


def apply_launch_policy(
    root: Path,
    command: Sequence[str],
    *,
    current: bool,
    pending: Path,
    sync_source_dependencies: Callable[..., None],
) -> ForkLaunchPolicy:
    """The fork's launch policy for *command*, applied to the install at *root*.

    *current* is whether the install's dependencies are current; *pending* is the path of
    the completion marker that says the tail is still owed.

    *sync_source_dependencies* is the launch path's own dependency sync, passed in rather
    than imported: this module must not reach back into the upstream file that calls it.
    """
    from hermes_cli.update_desktop_tail import desktop_owes_tail, gateway_run_repairs_install

    if not desktop_owes_tail(list(command)) or not (pending.is_file() or not current):
        return ForkLaunchPolicy()

    if current:
        # The tail is owed and the install is current: leave the tail owed and boot.
        return ForkLaunchPolicy(owed_to_cli=True)

    # The install is stale, so the ordinary path would sync dependencies under that same
    # marker. Boot on the generation this install already has: the repair belongs to
    # `hermes update`, which holds the lock where fencing the gateway is expected.
    from hermes_cli.update_lock import update_in_progress

    if update_in_progress(root):
        # An update IS running against this tree right now -- a live marker OR a held
        # checkout lock (a killed updater's tree still runs). Booting against a tree that
        # is being rewritten is what the ordinary path refuses to do, and it says so with
        # a remedy; this path must not boot blind and fail later with the vaguer
        # "Gateway draining (update_paused)".
        print("hermes: an update is running against this install; booting on the "
              "current dependencies - wait for the update to exit",
              file=sys.stderr, flush=True)
        return ForkLaunchPolicy(owed_to_cli=True, abort=True)

    if gateway_run_repairs_install(list(command)):
        # An installed service's own gateway launch keeps the repair, but without the
        # marker: the dependency sync alone (the tail stays owed to `hermes update`).
        # The sync takes no update lock, so it cannot fence the gateway that is running
        # it; the launch relaunches into the synced generation, exactly as the ordinary
        # path does.
        sync_source_dependencies(root, arm=False)
        import pm

        if not pm.venv_is_current(project_root=root):
            raise RuntimeError("dependency sync left this install out of date")

        return ForkLaunchPolicy(owed_to_cli=True)

    # Every other Desktop child -- in practice the boot's own `gateway ensure` -- boots on
    # the generation the install already has, and says so. It does NOT get the lock-free
    # heal above: that heal is a dependency sync (``pm install``), tens of minutes on a
    # cold tree here, and it would run INSIDE the Desktop boot it is repairing -- past the
    # ensure deadline, past the client timeout, past the renderer's wait. The 2026-12-14
    # incident is that shape with the full tail in the sync's place; a bare sync fails the
    # same boot, just slower. The Desktop's repair is the GUI's own update button
    # (``hermes update``), which runs outside the boot path; until it does, the app boots
    # and works on the dependencies it has.
    print("hermes: this install is out of date; run `hermes update` to finish it",
          file=sys.stderr, flush=True)
    return ForkLaunchPolicy(owed_to_cli=True, abort=True)
