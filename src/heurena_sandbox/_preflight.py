"""Check the host can actually run a sandbox, before it starts doing things.

Everything here is a condition that cannot be fixed by retrying, so failing
early with a specific message beats failing at the first spawn -- which would
look like a task-specific problem rather than a machine-wide one.

Read-only. Nothing is created, nothing is repaired.

**No root check.** The old sandbox refused to start unless it was root, because
unisolate created cgroups itself. isolate is setuid root: the driver is an
ordinary user, and *should* be -- losing root here is most of the migration's
value (`最终架构-isolate.md` §3.7). What replaces the check is a check that the
service account can actually use isolate, which is the condition that would
otherwise fail silently at the first spawn.
"""

from __future__ import annotations

import os
import subprocess

from . import config


class PreflightError(Exception):
    """The host cannot run the sandbox. `hint` says what to change."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint

    def __str__(self) -> str:
        base = super().__str__()
        return f"{base}\n  hint: {self.hint}" if self.hint else base


def check(*, token_file_mode_checked: bool = False) -> None:
    """Raise PreflightError on the first condition that fails.

    First failure only, on purpose: a list of eight things wrong is harder to
    act on than the first one, and fixing it usually reveals whether the rest
    were real.
    """
    _check_cgroup_v2()
    _check_isolate()
    _check_tmp_root()
    _check_box_root()
    # token_file_mode_checked: token.load_or_create already validated it, and
    # re-reading here would duplicate a rule that must stay in one place.


def _check_cgroup_v2() -> None:
    controllers = os.path.join("/sys/fs/cgroup", "cgroup.controllers")
    if not os.path.exists(controllers):
        raise PreflightError(
            "cgroup v2 is not mounted (no /sys/fs/cgroup/cgroup.controllers)",
            hint="this version of isolate supports cgroup v2 only; check that "
                 "this is WSL and not a container with cgroup v1")

    try:
        with open(controllers) as f:
            available = set(f.read().split())
    except OSError as e:
        raise PreflightError(f"cannot read {controllers}: {e}") from e

    needed = {"memory", "pids", "cpu"}
    missing = needed - available
    if missing:
        raise PreflightError(
            f"cgroup v2 lacks controller(s): {', '.join(sorted(missing))}",
            hint="the kernel must be built with these; WSL2's default kernel has all three")


def _check_isolate() -> None:
    """isolate must be installed, executable by us, and able to run a box.

    Three separate conditions, and each fails in a different way:

      not there          FileNotFoundError at the first spawn
      not executable     EPERM -- the service account is not in `isolate`
      cannot make a box  either no `isolate` group, or the cgroup root is not
                         delegated

    The third is the one worth paying for: a `--cleanup` on a box that does not
    exist is idempotent and costs nothing (`调研` §二), so it doubles as the
    cheapest possible proof that the whole mechanism works.
    """
    path = config.ISOLATE_BIN
    if not os.path.exists(path):
        raise PreflightError(
            f"{path} does not exist",
            hint="apt install isolate (IOI isolate, version >= 2.6; 2.7 is "
                 "what this was measured on)")
    if not os.access(path, os.X_OK):
        raise PreflightError(
            f"{path} is not executable by uid {os.geteuid()}",
            hint="isolate is 4754 root:isolate -- add the service account to "
                 "the isolate group:  usermod -aG isolate <user>")

    try:
        result = subprocess.run(
            [path, f"--box-id={config.BOX_ID_FIRST}", "--cg", "--cleanup"],
            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PreflightError(f"cannot run {path}: {e}") from e
    if result.returncode != 0:
        raise PreflightError(
            f"{path} cannot manage a box: "
            f"{(result.stderr or result.stdout).strip()[:400]}",
            hint="usually the cgroup delegation: check that isolate.service is "
                 "active and /run/isolate/cgroup exists")


def _check_tmp_root() -> None:
    parent = os.path.dirname(config.TMP_ROOT.rstrip("/")) or "/"
    if not os.path.isdir(parent):
        raise PreflightError(f"{parent} does not exist")

    # /mnt is 9p and costs about 4x per file operation. TMP_ROOT is created per
    # evaluation, so the check has to be on its parent, not on TMP_ROOT itself
    # (which may not exist yet).
    if parent.startswith("/mnt/"):
        raise PreflightError(
            f"temporary root {config.TMP_ROOT} is on a 9p mount",
            hint="evaluations would pay 4x on every file operation; point "
                 "--tmp-root at a native path")


def _check_box_root() -> None:
    """The box root must exist and be readable, or the startup sweep is blind.

    Not fatal if it is missing -- `--init` creates it -- but a sweep that
    silently finds nothing is worse than one that says it could not look, so
    this is checked rather than assumed.
    """
    if not os.path.isdir(config.ISOLATE_BOX_ROOT):
        return
    if not os.access(config.ISOLATE_BOX_ROOT, os.R_OK | os.X_OK):
        raise PreflightError(
            f"{config.ISOLATE_BOX_ROOT} is not readable by uid {os.geteuid()}",
            hint="the startup sweep and leak detection both need to list it; "
                 "isolate creates it 0755 root:root, so a failure here means "
                 "the permissions were changed")