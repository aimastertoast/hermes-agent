"""The `{just}` template in lefthook.yml must survive the Windows command line.

lefthook renders a job on Windows as `sh.exe -c "<command>"`, and the Windows
command line does not survive nested double quotes: the inner ones were dropped,
the substitution was cut short, and every python job died with
`unexpected EOF while looking for matching ')'` -- the hooks could not commit
anything. The template therefore carries no double quote, and hands the checkout
path to `sh` as ONE argument (`xargs -I{}`) so a path with spaces stays intact.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _just_template() -> str:
    lines = (REPO_ROOT / "lefthook.yml").read_text(encoding="utf-8").splitlines()
    line = next(line for line in lines if line.strip().startswith("just:"))
    return line.partition(":")[2].strip()


def test_just_template_carries_no_double_quote():
    """The Windows command line eats nested quotes; the template must not have any."""
    assert '"' not in _just_template()


def test_just_template_resolves_the_checkout_root_as_one_argument():
    """`env -u GIT_DIR` (git exports GIT_DIR to hooks in a linked worktree) plus
    `xargs -I{}` (one argv element, so a checkout path with spaces survives)."""
    template = _just_template()
    assert template.startswith("env -u GIT_DIR git rev-parse --show-toplevel")
    assert "xargs -I{} sh {}/scripts/hook-just" in template
