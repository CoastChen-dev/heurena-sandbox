"""The judge's process: start it, kill it, reap it, keep its last words.

Nothing here knows about cgroups or the socket. It starts one executable with
one pipe, drains that pipe into a ring buffer, and answers "did it exit and
with what status". That is the whole job, and it is separate from
`evaluation.py` because those are the only things in this project that touch
`subprocess.Popen`.

**Why a ring buffer.** The judge's output is diagnostics. A judge that prints
in a loop can write tens of gigabytes inside the wall clock, and this host's
image lives on a drive with 113 GB free -- filling it would take Windows down
with it, which is worse than an OOM. Keeping only the newest 256 KB bounds the
cost to a constant, and the newest part is what matters: a traceback is at the
end, not the beginning.

**Why a pipe and not a file.** The ring buffer has to be readable while the
judge is still running (`--show-token` no, but the failure path yes: a crash is
reported with its tail attached). A pipe plus a drain thread gives that. A
file would need seeking and truncation, and would grow on disk in between.

**Why an exit window before the kill.** `poll()` returns `None` for as long as
the child exists, and a child that called `sys.exit` still exists while its
interpreter tears down. Signalling in that window rewrites a clean exit 0 into
-9, and `verdict` then reports a crash for a judge that did exactly what it was
told. Measured on the `judge-huge-outcome` attack case, which refused a 3 MB
outcome, printed `refused bad_outcome`, exited 0 -- and was reported
`judge_crashed`. See `kill_then_reap`.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading

from . import config


class JudgeProcess:
    """One exec'd judge, and the ring buffer holding its output.

    Lifecycle: `start()` once, then `poll` / `wait` / `kill_then_reap`, then
    `log_tail()` for the post-mortem. `close()` releases the pipe.

    Not thread-safe for concurrent control calls; an evaluation drives it from
    one thread.
    """

    def __init__(self, *, cwd: str, env: dict, log_bytes: int = config.JUDGE_LOG_BYTES):
        self._cwd = cwd
        self._env = env
        self._log_cap = log_bytes

        self._proc: subprocess.Popen | None = None
        self._read_fd: int = -1
        self._drain: threading.Thread | None = None
        self._ring = b""
        self._ring_lock = threading.Lock()
        self._drain_done = threading.Event()

        self.exit_status: int | None = None
        """Exit code once known. `None` means "not yet" or "never reaped"."""

        self.reaped: bool = False
        """Whether the process was actually collected.

        A `False` here with `exit_status is None` after `kill_then_reap` means
        SIGKILL did not take, which the verdict reports as `internal_error`
        rather than guessing.
        """

    # --- start ------------------------------------------------------------

    def start(self, entry_path: str) -> int:
        """Exec `entry_path`. Returns the pid.

        The file is chmod'ed by the caller (`prepare`), not here: this class
        starts a program, and setting the mode is part of arranging the
        directory.

        stdout and stderr share one pipe. The judge's diagnostics belong
        together -- a traceback interleaved with the prints that led to it is
        more useful than two files to correlate by hand -- and one pipe means
        one drain thread.

        The child is *not* given the pipe's write end twice: `close_fds` plus
        passing only what is needed keeps the parent from holding a copy, and a
        parent holding a copy means the read never sees EOF when the judge dies
        (measured elsewhere as a 29-second stall).
        """
        read_fd, write_fd = os.pipe()

        try:
            proc = subprocess.Popen(
                [entry_path],
                cwd=self._cwd,
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=write_fd,
                stderr=subprocess.STDOUT,
                close_fds=True,
                # Its own session: a process-group kill aimed at the sandbox
                # must not take the judge down before it is reaped, and a
                # terminal Ctrl-C must not reach it directly -- the sandbox
                # decides when the judge dies.
                start_new_session=True,
            )
        except OSError as e:
            os.close(read_fd)
            os.close(write_fd)
            raise JudgeStartError(f"cannot exec {entry_path}: {e}") from e
        finally:
            # The parent's copy of the write end MUST go, or the drain never
            # sees EOF and `log_tail()` blocks forever after the judge dies.
            try:
                os.close(write_fd)
            except OSError:
                pass

        self._proc = proc
        self._read_fd = read_fd
        self._drain = threading.Thread(
            target=self._drain_loop, name=f"judge-log-{proc.pid}", daemon=True)
        self._drain.start()
        return proc.pid

    # --- the pipe ---------------------------------------------------------

    def _drain_loop(self) -> None:
        """Read until EOF, keeping only the newest `_log_cap` bytes.

        Never raises: a broken pipe here means the judge is gone, which is
        information already available from `wait`, not an error to report from
        a background thread.
        """
        try:
            while True:
                try:
                    chunk = os.read(self._read_fd, config.JUDGE_LOG_READ)
                except OSError:
                    return
                if not chunk:
                    return
                with self._ring_lock:
                    self._ring = (self._ring + chunk)[-self._log_cap:]
        finally:
            self._drain_done.set()

    def log_tail(self, max_bytes: int) -> bytes:
        """The newest output, at most `max_bytes`.

        Does not consume anything: the ring keeps its contents for the next
        caller. Reading it while the judge is still running is fine -- that is
        how a wall-clock kill gets reported with the output that led up to it.
        """
        with self._ring_lock:
            return self._ring[-max_bytes:] if max_bytes > 0 else b""

    def wait_for_drain(self, timeout: float = 2.0) -> None:
        """Give the drain thread a moment to catch up before reading the tail.

        Called after the process is reaped. Without it, a fast crash can be
        reported with an empty tail because the thread has not been scheduled
        yet.
        """
        if self._drain is not None:
            self._drain.join(timeout)

    # --- ending -----------------------------------------------------------

    def poll(self) -> int | None:
        """Exit status if the judge has ended, else None. Non-blocking."""
        if self._proc is None:
            return self.exit_status
        status = self._proc.poll()
        if status is not None and not self.reaped:
            self.exit_status = status
            self.reaped = True
        return status

    def wait(self, timeout: float) -> int | None:
        """Exit status, or None if it is still running after `timeout`."""
        if self._proc is None:
            return self.exit_status
        try:
            status = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        self.exit_status = status
        self.reaped = True
        return status

    def kill_then_reap(self, grace_s: float) -> int | None:
        """End the judge if it is still running, then collect it.

        `grace_s` is how long to wait for the reaping once a kill has been
        sent, not a delay before sending it. Waiting matters because a cgroup
        with a live task in it refuses removal with EBUSY, and the caller is
        about to remove one.

        **An already-exited judge is not signalled.** Its pid may have been
        reused by anything on the machine, and killing the process group of a
        pid we no longer own would hit an unrelated process.

        There is a window between a judge deciding to exit and `poll()` seeing
        it: it has called `sys.exit`, the interpreter is tearing down, and
        `poll()` still says "running". Signalling in that window rewrites a
        clean exit into -9, and the verdict then reports a crash for a judge
        that did exactly what it was told. So before signalling, give the
        process `JUDGE_EXIT_WINDOW_S` to finish on its own -- short, because a
        judge that was going to exit has already started; long enough to cover
        interpreter shutdown.

        Returns the exit status, or None if even SIGKILL did not produce a
        reapable process -- which means the machine is in a bad state and the
        verdict should say `internal_error` rather than guess.
        """
        if self._proc is None:
            return self.exit_status

        # Give a judge that is already on its way out the chance to finish.
        if self._proc.poll() is None:
            try:
                self._proc.wait(timeout=config.JUDGE_EXIT_WINDOW_S)
            except subprocess.TimeoutExpired:
                pass

        if self._proc.poll() is None:           # still genuinely running
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass

        status = self.wait(timeout=grace_s)
        self.wait_for_drain()
        return status

    def close(self) -> None:
        """Release the pipe. Safe to call twice; does not wait for the judge."""
        if self._read_fd >= 0:
            try:
                os.close(self._read_fd)
            except OSError:
                pass
            self._read_fd = -1


class JudgeStartError(Exception):
    """The executable could not be started at all.

    Distinct from "it started and then crashed": this one is reported before
    any RPC has happened, so it is a setup failure rather than a judge
    verdict. Usually means a missing shebang or an entry that is not
    executable.
    """


def build_env(socket_path: str, home: str, extra: dict | None = None) -> dict:
    """The judge's environment: a whitelist, never inherited.

    Inheriting would leak the sandbox's own environment into the judge -- and
    the judge is the thing that goes on to decide whether player code gets
    isolated. Four variables is the whole list; the socket path is the fifth
    and the only one that carries information.

    TMPDIR points inside the evaluation directory so anything the judge writes
    to a temporary file is cleaned up with the evaluation, rather than
    accumulating in a shared /tmp.
    """
    tmp = os.path.join(home, "tmp")
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": home,
        "TMPDIR": tmp,
        "HEURENA_SOCKET": socket_path,
    }
    if extra:
        env.update(extra)
    return env


def exec_path(directory: str, entry: str) -> str:
    """Where the entry will actually be exec'd from.

    Absolute, because the judge is started with a cwd and a relative path
    would resolve against it -- which is fine today and a bug the day someone
    changes the cwd.
    """
    return os.path.join(directory, entry)
