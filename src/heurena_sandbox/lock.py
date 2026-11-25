"""One sandbox per machine, enforced with a lock file.

Why this is a hard refusal and not a warning: the sandbox owns a fixed range
of isolate box ids (config.BOX_ID_FIRST..LAST), and two instances would
`--cleanup` and `--init` the same ids under each other. The result is not a
slowdown: one evaluation's `--init` wipes the other's box directory mid-run,
and the player that was running in it dies for no reason it can see. Both
instances would also share a device token, so the server's one-poll-per-token
rule would have them evicting each other.

The failure is silent and it corrupts results, so a warning is not enough.

`flock` rather than a pid file: a pid file survives a crash and either blocks
the restart that should fix things, or gets adopted by whatever process happens
to reuse the pid. A lock is released by the kernel when the holder dies, so a
crashed sandbox never blocks its replacement.
"""

from __future__ import annotations

import errno
import fcntl
import os

from . import config


class AlreadyRunning(Exception):
    """Another sandbox holds the lock."""


class Lock:
    """Held open for the process's lifetime; released when it exits.

    Not thread-safe and not meant to be: one instance, taken once in main().

    Must stay referenced. A Lock that is garbage collected closes its fd, and
    closing the fd releases the lock -- so the caller keeps it in a variable
    that lives as long as the process does.
    """

    def __init__(self, path: str = config.LOCK_FILE):
        self._path = path
        self._fd: int = -1

    def acquire(self) -> None:
        directory = os.path.dirname(self._path) or "."
        try:
            os.makedirs(directory, mode=0o755, exist_ok=True)
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT, 0o644)
        except OSError as e:
            raise OSError(
                f"cannot open lock file {self._path}: {e}. "
                f"The sandbox does not need root any more -- it needs a "
                f"directory it can write. /run is root-owned by default, so "
                f"either point --lock-file (or HEURENA_LOCK_FILE) somewhere "
                f"writable, or give this user ownership of a /run subdirectory."
            ) from e

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno in (errno.EAGAIN, errno.EACCES):
                holder = _read_holder(self._path)
                raise AlreadyRunning(
                    f"another sandbox already holds {self._path}"
                    + (f" (pid {holder})" if holder else "")
                    + ". Two sandboxes on one host would hand out the same uid "
                      "twice. Stop the other one first."
                ) from e
            raise

        self._fd = fd
        # Write our pid into it for the next process's error message. After
        # the lock, so a failed acquire never overwrites the holder's pid.
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        except OSError:
            pass                    # cosmetic only

    def release(self) -> None:
        """Drop the lock. Idempotent, and not normally needed.

        Process exit releases it; this exists for tests and for a clean
        shutdown path that wants to be explicit.
        """
        if self._fd >= 0:
            try:
                os.close(self._fd)         # closing the fd drops the flock
            except OSError:
                pass
            self._fd = -1

    def __enter__(self) -> "Lock":
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


def _read_holder(path: str) -> str:
    """The pid written by whoever holds it, for the error message."""
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""