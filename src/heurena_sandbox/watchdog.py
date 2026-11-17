#!/usr/bin/env python3
"""Kill the whole sandbox tree when the sandbox process dies.

A separate process, started by the sandbox, holding the read end of a pipe
whose write end lives in the sandbox's fd table:

    sandbox  ──write end──►  (pipe)  ──read end──►  this process
       dies      fd table gone         read returns 0     cgroup.kill

The write end is the whole mechanism. It lives in the fd table, not in a
thread, so it survives any single thread exiting and closes only when the
entire process is gone. That is why a pipe rather than `PR_SET_PDEATHSIG`,
which fires on parent *thread* death and would kill the tree every time a
worker thread finished its evaluation.

**Why not unisolate's watchdog.** unisolate guards one `cgroup_parent` per
watchdog, and its parent is chosen per evaluation -- so there would be one
watchdog per evaluation, each guarding a subtree, and none of them guarding
the *judge*. The judge is ours: the sandbox starts it, not unisolate. Guarding
our whole root in one process covers the judge and every player of every
evaluation in a single `cgroup.kill`.

**Why it must also notice its own tree disappearing.** If it only watched the
pipe, it would live until the sandbox exits -- correct, but it would outlive
every individual evaluation, one process per sandbox. It checks its root
periodically and exits when the tree is gone, which is what happens on a clean
shutdown.

Usage (from supervisor.py, never from a shell):

    watchdog.py <cgroup-dir-to-kill> <read-fd>
"""

from __future__ import annotations

import errno
import os
import select
import sys
import time

#: How often to look at the tree. One second is fast enough that a finished
#: evaluation's watchdog is gone before anyone counts processes, and slow
#: enough that a stat per second costs nothing.
TREE_POLL_S = 1.0

#: How long to wait for the cgroup to empty after cgroup.kill before giving
#: up on removing it. Measured: ~50 ms is typical, 2 s is generous.
DRAIN_TIMEOUT_S = 2.0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        sys.stderr.write("usage: watchdog.py <cgroup_dir> <read_fd>\n")
        return 2

    cgroup_dir = argv[0]
    try:
        read_fd = int(argv[1])
    except ValueError:
        sys.stderr.write(f"watchdog: bad fd {argv[1]!r}\n")
        return 2

    # Its own session: a process-group kill aimed at the sandbox must not take
    # down the thing that cleans up after it.
    try:
        os.setsid()
    except OSError:
        pass

    if not _watch(read_fd, cgroup_dir):
        return 0                        # tree is gone; nothing to guard

    _kill(cgroup_dir)
    return 0


def _watch(read_fd: int, cgroup_dir: str) -> bool:
    """Wait for the sandbox to die OR for the tree to be removed.

    True means the sandbox is gone and the tree must be killed. False means the
    tree disappeared first -- a clean shutdown -- so there is nothing to do.

    Two signals race, and either ending the wait is correct:

      the pipe closes    the sandbox vanished; its children are orphans
      the tree goes      the evaluation ended; someone else cleaned up

    A read of 0 bytes means every writer has closed, and the sandbox's write
    end is the only one (children must not inherit it -- see supervisor.py), so
    0 means the whole process is gone. Bytes are not part of the protocol;
    anything arriving is ignored rather than acted on, because exiting on a
    stray write would leave children unkilled.
    """
    while True:
        try:
            ready, _, _ = select.select([read_fd], [], [], TREE_POLL_S)
        except OSError as e:
            if e.errno == errno.EINTR:
                continue
            return False                # fd closed under us; nothing to guard
        except ValueError:
            return False                # fd already closed

        if ready:
            try:
                chunk = os.read(read_fd, 4096)
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                return False
            if not chunk:
                return True             # every writer gone: the sandbox died

        if not os.path.isdir(cgroup_dir):
            return False                # evaluated, cleaned up, nothing to guard


def _kill(cgroup_dir: str) -> None:
    """Kill everything under the tree, then remove what can be removed.

    Recursive by definition: `cgroup.kill` takes the cgroup and every
    descendant. No pid enumeration, so a process forking during the kill still
    dies, and one started a microsecond before the sandbox died is covered.

    Also removes what it killed. An empty cgroup is harmless but it is one more
    thing the next startup has to notice, and the point of this process is that
    the next startup should find nothing.
    """
    kill_path = os.path.join(cgroup_dir, "cgroup.kill")
    try:
        with open(kill_path, "w") as f:
            f.write("1")
    except OSError:
        return

    deadline = time.monotonic() + DRAIN_TIMEOUT_S
    while time.monotonic() < deadline:
        if _empty(cgroup_dir):
            break
        time.sleep(0.01)

    _remove_tree(cgroup_dir)


def _empty(cgroup_dir: str) -> bool:
    """True when nothing is left anywhere in this subtree."""
    try:
        with open(os.path.join(cgroup_dir, "cgroup.procs")) as f:
            if f.read().strip():
                return False
    except OSError:
        return True                     # already gone

    try:
        names = os.listdir(cgroup_dir)
    except OSError:
        return True

    for name in names:
        sub = os.path.join(cgroup_dir, name)
        if os.path.isdir(sub) and not _empty(sub):
            return False
    return True


def _remove_tree(cgroup_dir: str) -> None:
    """Remove bottom-up. Gives up quietly on anything stubborn."""
    try:
        names = os.listdir(cgroup_dir)
    except OSError:
        return
    for name in names:
        sub = os.path.join(cgroup_dir, name)
        if os.path.isdir(sub):
            _remove_tree(sub)
    try:
        os.rmdir(cgroup_dir)
    except OSError:
        pass


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))