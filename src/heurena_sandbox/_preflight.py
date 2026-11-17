"""Check the host can actually run a sandbox, before it starts doing things.

Everything here is a condition that cannot be fixed by retrying, so failing
early with a specific message beats failing at the first spawn -- which would
look like a task-specific problem rather than a machine-wide one.

Read-only. Nothing is created, nothing is repaired.
"""

from __future__ import annotations

import os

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
    _check_root()
    _check_cgroup_v2()
    _check_tmp_root()
    _check_unisolate()
    _check_pool_size()
    # token_file_mode_checked: token.load_or_create already validated it, and
    # re-reading here would duplicate a rule that must stay in one place.


def _check_root() -> None:
    if os.geteuid() != 0:
        raise PreflightError(
            "must run as root",
            hint=f"sudo python3 -m heurena_sandbox ...")


def _check_cgroup_v2() -> None:
    controllers = os.path.join("/sys/fs/cgroup", "cgroup.controllers")
    if not os.path.exists(controllers):
        raise PreflightError(
            "cgroup v2 is not mounted (no /sys/fs/cgroup/cgroup.controllers)",
            hint="WSL2 provides it; check that this is WSL and not a container "
                 "with cgroup v1")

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


def _check_tmp_root() -> None:
    parent = os.path.dirname(config.TMP_ROOT.rstrip("/")) or "/"
    if not os.path.isdir(parent):
        raise PreflightError(f"{parent} does not exist")

    # /mnt is 9p and costs about 4x per spawn. TMP_ROOT is created per
    # evaluation, so the check has to be on its parent, not on TMP_ROOT itself
    # (which may not exist yet).
    if parent.startswith("/mnt/"):
        raise PreflightError(
            f"temporary root {config.TMP_ROOT} is on a 9p mount",
            hint="evaluations would pay 4x on every file operation; point "
                 "--tmp-root at a native path")


def _check_unisolate() -> None:
    try:
        import unisolate  # noqa: F401
    except ImportError as e:
        raise PreflightError(
            f"cannot import unisolate: {e}",
            hint="sudo ./install.sh in the unisolate repository (it must be a "
                 "native filesystem, never /mnt)")


def _check_pool_size() -> None:
    """The pool size has to have been read by unisolate at import time.

    If the environment was set after unisolate was imported -- a mistake that
    is invisible otherwise -- the pool silently keeps its default. Detect it
    here rather than discovering it when the 17th player fails to spawn.
    """
    import unisolate

    if unisolate.POOL_SIZE != config.POOL_SIZE:
        raise PreflightError(
            f"unisolate's pool is {unisolate.POOL_SIZE}, expected {config.POOL_SIZE}",
            hint="UNISOLATE_POOL_SIZE must be set before unisolate is imported; "
                 "__main__ does this, so something imported unisolate earlier")