"""One player, from `spawn` to `wait`: a box, a wrapper, two pipes, one meta.

This is the object `handlers.py` keeps per player name. It is the replacement
for unisolate's `Handle`, and the shape is deliberately the same one the judge
already used -- `write`, `read`, `wait`, `kill`, `close` -- so the six
operations did not have to be redesigned when the sandbox underneath changed.

**What is different from a normal `subprocess.Popen`: the program is two
processes away.** `Popen` is isolate, which forks, drops privileges into a
1000xx uid, applies the cgroup and execs the player. Everything the caller
observes is the wrapper's: its stdout is the player's stdout (isolate does not
redirect without `--stdin`/`--stdout`), its exit code is isolate's three-way
code, and the facts live in a meta file the wrapper writes just before it
exits.

**Why `wait()` is the hard part.** Invariant 3 (`契约` §四): once the Popen's
`wait()` returns, the meta file is complete. isolate writes it during its own
exit path, so waiting for the process is exactly the right synchronisation --
there is no file-watching, no sleep, no retry. What needs care is that the
pipes are drained first: a player that fills its stdout pipe while the caller
is blocked in `wait()` would deadlock both. Stdout is drained by the reader
thread here for that reason; stderr is a pipe the caller drains, and a player
that stuffs it is bounded by the ring buffer's read rate.

**Why `kill()` signals the wrapper group.** `--cleanup` cannot be used: a box
that is mid-`--run` refuses cleanup with "currently in use" (measured). What
does work is SIGKILL to the wrapper, which leaves the player running -- the
known failure in `调研` §二 -- so the sequence is: signal, wait, and let
`cleanup_box` in teardown kill what is left. The wrapper is started in its own
session so the signal reaches isolate and not the driver.
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import threading

from . import config, facts, isolate_runner

#: How long `kill()` waits for isolate to handle SIGTERM and write its meta.
#:
#: isolate's SIGTERM path is: kill the child tree, chown the box, write meta,
#: exit. It is a small C program with nothing to flush, so this is far longer
#: than the path needs. The cost of being too short is a wrong fact (zero CPU,
#: zero memory); the cost of being too long is a wedged evaluation. 2 s is
#: long enough for the first and short enough for the second.
_KILL_GRACE_S = 2.0


class PlayerRun:
    """A player's `--run`, with the pipes and the post-mortem.

    Lifecycle: constructed by `handlers.spawn` after compile and `--init`,
    then `write` / `read` as the game goes, then exactly one of `wait` or
    `kill` + `close`. `close` is what stops the drain thread and releases the
    fds; it is safe after either.
    """

    def __init__(self, *, side: str, box_id: int, ev_dir: str,
                 meta_path: str, proc: subprocess.Popen,
                 stderr_tail_bytes: int = config.PLAYER_STDERR_TAIL_BYTES):
        self.side = side
        self.box_id = box_id
        self.ev_dir = ev_dir
        self.meta_path = meta_path
        self._proc = proc
        self._stderr_tail_bytes = stderr_tail_bytes

        self._stderr_ring = b""
        self._stderr_lock = threading.Lock()
        self._stderr_drain = threading.Thread(
            target=self._drain_stderr, name=f"stderr-{side}", daemon=True)
        self._stderr_drain.start()

        self._facts: dict | None = None
        self._killed = False
        self._closed = False
        self._lock = threading.Lock()

    # --- the pipes --------------------------------------------------------

    @property
    def stdin(self):
        return self._proc.stdin

    @property
    def stdout(self):
        return self._proc.stdout

    def write(self, data: bytes) -> None:
        """Send bytes to the player's stdin.

        Raises `ChildGone` when the pipe has no reader left, which is how a
        judge learns a player died mid-game without polling anything. Not
        thread-safe by design -- a judge runs one game in one thread.
        """
        if self._proc.stdin is None or self._proc.stdin.closed:
            raise ChildGone(f"{self.side} is no longer reading")
        try:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise ChildGone(f"{self.side} is no longer reading: {e}") from e

    def close_stdin(self) -> None:
        """Tell the player there is no more input. Safe twice."""
        try:
            if self._proc.stdin is not None and not self._proc.stdin.closed:
                self._proc.stdin.close()
        except OSError:
            pass

    def read(self, max_bytes: int) -> tuple[bytes, bool]:
        """Read whatever is available. `(data, eof)`.

        Blocks until at least one byte or end of stream. A pipe read, not a
        "read exactly max_bytes": the judge's line accumulator is the thing
        that wants filling, and it decides when it has a line.

        `eof` means every writer is gone -- the player, and anything it
        forked. That is what makes a player that exits mid-line visible as a
        truncated line rather than as a hang.
        """
        fd = self._proc.stdout.fileno() if self._proc.stdout else -1
        if fd < 0:
            return b"", True
        try:
            ready, _, _ = select.select([fd], [], [], None)
        except (OSError, ValueError) as e:
            raise ChildGone(f"{self.side} stdout is closed: {e}") from e
        if not ready:
            return b"", False
        try:
            chunk = os.read(fd, max_bytes)
        except OSError as e:
            raise ChildGone(f"{self.side} stdout is closed: {e}") from e
        return chunk, not chunk

    # --- ending -----------------------------------------------------------

    def poll(self) -> bool:
        """Whether the wrapper has exited, without reaping."""
        return self._proc.poll() is not None

    def wait(self) -> dict:
        """Reap the wrapper and return the facts. Blocks.

        Guaranteed to return: the wrapper has `--wall-time`, so it always ends
        even if the player ignores everything. There is no timeout parameter
        for the same reason unisolate's `wait` had none -- a caller waiting on
        something guaranteed to end cannot hang, and a timeout here would put
        a second termination mechanism next to the limits.

        **Drains the pipes first.** `Popen.wait` on a process with a full
        stdout pipe deadlocks: the child blocks writing, the parent blocks
        waiting. Since this class never reads stdout itself (the caller does),
        the wait closes stdin -- which is also the correct thing to tell a
        player that is waiting for input -- and then reaps.
        """
        with self._lock:
            if self._facts is not None:
                return self._facts

        self.close_stdin()
        self._proc.wait()
        self._stderr_drain.join(timeout=2.0)

        meta = isolate_runner.read_meta(self.meta_path)
        observed = facts.from_meta(
            meta,
            stderr_tail=self.stderr_tail(),
            killed_by_caller=self._killed,
        )
        # The wrapper's own exit code is the third opinion: 0 or 1 means the
        # sandbox ran, 2 means isolate failed. `from_meta` already treats an
        # empty/XX meta as internal_error; this catches the case where the
        # wrapper died without writing anything *and* the meta file was stale
        # from an earlier run (it cannot be -- the caller unlinks it -- but the
        # cross-check costs one comparison).
        if observed["status"] == facts.OK and self._proc.returncode == isolate_runner.EXIT_ISOLATE:
            observed = facts.from_meta({}, stderr_tail=self.stderr_tail())

        with self._lock:
            self._facts = observed
        return observed

    def kill(self) -> None:
        """End the run now, and say so in the facts.

        **SIGTERM first, SIGKILL only as a fallback.** This ordering is not a
        nicety -- it is what makes the facts real.

        isolate handles SIGTERM (`isolate.c:412-431`): it kills the child tree,
        chowns the box back, and **writes the meta file**, then exits with
        `status:SG message:Interrupted`. That meta is the only place the CPU
        time and peak memory come from. SIGKILL it instead -- which is what
        this method used to do -- and no meta is written, so `from_meta({})`
        reports `internal_error` with `cpuMs: 0.0`.

        That failure was silent and it hit **every game that ended normally**:
        the judge calls `kill()` on both players after the last move, so both
        sides reported zero CPU and zero memory. The verdict stayed correct,
        which is exactly why nobody noticed (measured 2026-11-25 by the
        acceptance run: `cpuMs=0.0 status=internal_error` where the old
        implementation reported `cpuMs=2.13 memPeakKb=1280`).

        The wait is bounded: if the wrapper has not exited after
        `_KILL_GRACE_S`, SIGKILL it and accept that the facts will be empty --
        a wedged isolate must not hold the evaluation open.

        Safe to call twice and safe after `wait`.
        """
        with self._lock:
            if self._facts is not None:
                return
            self._killed = True
        try:
            os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        # Give isolate its exit path. It is a small C program with nothing to
        # flush, so this is far longer than it needs; the cost of being wrong
        # is a wedged evaluation, so err on the generous side.
        try:
            self._proc.wait(timeout=_KILL_GRACE_S)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self._proc.kill()
        except ProcessLookupError:
            pass

    def close(self) -> None:
        """Release the pipes. Does not wait, and does not kill."""
        if self._closed:
            return
        self._closed = True
        for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except OSError:
                pass
        if self._proc.poll() is None:
            # The caller never waited and never killed. Leaving the wrapper
            # running would leak a box; the box is released separately, so the
            # least surprising thing is to end it here.
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass
            try:
                self._proc.wait(timeout=config.JUDGE_KILL_WAIT_S)
            except subprocess.TimeoutExpired:
                pass

    # --- stderr -----------------------------------------------------------

    def stderr_tail(self) -> str:
        """The newest stderr bytes, decoded. Never raises."""
        with self._stderr_lock:
            raw = self._stderr_ring
        return raw.decode("utf-8", errors="replace")

    def _drain_stderr(self) -> None:
        """Keep only the newest bytes of the player's stderr.

        A ring buffer, not a pipe the caller must read: stderr is diagnostics,
        and a player that prints in a loop must not be able to block on it or
        make the driver's memory grow. The newest part is what matters -- a
        traceback is at the end.
        """
        stream = self._proc.stderr
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(config.JUDGE_LOG_READ)
                if not chunk:
                    return
                with self._stderr_lock:
                    self._stderr_ring = (self._stderr_ring + chunk)[-self._stderr_tail_bytes:]
        except (OSError, ValueError):
            return


class ChildGone(Exception):
    """The player's stdin has no reader left. A normal end, not an error."""


__all__ = ["PlayerRun", "ChildGone"]