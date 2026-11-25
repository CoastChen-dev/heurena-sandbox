"""The judge inside a box: a `--run` whose output is a ring buffer.

The judge is trusted, but it is still a process on the host, and the driver is
not root. That combination is why it gets a box (`最终架构` §6.1): a box's
`--cg-mem` is the only memory limit a non-root driver can put on a process,
and a judge that allocates without bound would otherwise take the machine
down. Its `judgeMemMb` comes from the pack's `meta.json`, so the pack declares
what its own judge needs.

**Why a separate module from `player.py`.** The two look alike -- both are a
`--run` with pipes -- and they differ in every detail that matters: a player
is talked to line by line and has a meta file the driver interprets into
facts; a judge connects to a socket and its facts only decide whether the
*evaluation* is a platform error. Keeping them apart is what stops "the player
died" and "the judge died" from being the same code path.

**The output ring buffer.** A judge that prints in a loop can write tens of
gigabytes inside the wall clock, and this host's image lives on the drive
Windows is also using -- filling it would take Windows down. Keeping the
newest 256 KB bounds the cost to a constant, and the newest part is what
matters: a traceback is at the end, not the beginning.

**Why `SIGTERM` then `SIGKILL`.** After `finish` the judge has nothing left to
contribute, but a judge that is mid-flush deserves a moment (`JUDGE_EXIT_
GRACE_S`). A judge that ignores the signal gets SIGKILL. Either way the wrapper
is what is signalled, and the box is cleaned afterwards -- which is what kills
the player processes a killed wrapper leaves behind.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading

from . import config, facts, isolate_runner


class JudgeStartError(Exception):
    """The judge could not be started at all.

    Distinct from "it started and then crashed": this one is reported before
    any RPC has happened, so it is a setup failure rather than a judge
    verdict. Usually means the entry is not executable, or the box could not
    be created.
    """


class JudgeRun:
    """The judge's `--run`, its box, and the newest of its output."""

    def __init__(self, *, box_id: int, proc: subprocess.Popen, judge_dir: str,
                 meta_path: str, pool=None,
                 log_bytes: int = config.JUDGE_LOG_BYTES):
        self.box_id = box_id
        self.judge_dir = judge_dir
        self.meta_path = meta_path
        self._pool = pool
        self._proc = proc
        self._log_cap = log_bytes

        self._ring = b""
        self._ring_lock = threading.Lock()
        self._drain = threading.Thread(
            target=self._drain_loop, name=f"judge-log-{proc.pid}", daemon=True)
        self._drain.start()

        self._finished = False
        self._facts: dict | None = None

    # --- watching ---------------------------------------------------------

    def poll(self) -> bool:
        """Whether the wrapper has exited, without reaping.

        Called on every tick of the RPC loop. A judge that is gone will never
        connect, and finding that out from the wall clock instead would report
        `wall_killed` for what was actually a crash.
        """
        return self._proc.poll() is not None

    def log_tail(self, max_bytes: int) -> bytes:
        """The newest output, at most `max_bytes`.

        Does not consume anything: reading it while the judge is still running
        is how a wall-clock kill is reported with the output that led up to it.
        """
        with self._ring_lock:
            return self._ring[-max_bytes:] if max_bytes > 0 else b""

    # --- ending -----------------------------------------------------------

    def finish(self, grace_s: float) -> dict:
        """Stop the judge if it is still running, then read its facts.

        `grace_s` is how long to wait after the signal, not a delay before
        sending it. An already-exited judge is not signalled: its pid may have
        been reused, and killing the process group of a pid we no longer own
        would hit an unrelated process.
        """
        if self._finished:
            return self._facts or facts.from_meta({})

        # **Give a judge that is already on its way out the chance to
        # finish.** `poll()` says "running" for the whole of interpreter
        # shutdown: a judge that called `sys.exit(0)` still exists while
        # CPython flushes and runs atexit, and signalling in that window
        # rewrites a clean exit 0 into a killed one -- which the verdict then
        # reports as a crash for a judge that did exactly what it was told.
        # The old `judge_process` had this window for the same reason; the
        # failure was reproduced here by `test_an_oversized_outcome_is_refused`
        # before it was added back.
        if self._proc.poll() is None:
            try:
                self._proc.wait(timeout=config.JUDGE_EXIT_WINDOW_S)
            except subprocess.TimeoutExpired:
                pass

        if self._proc.poll() is None:
            # SIGTERM first: isolate turns it into a clean meta write
            # (`status:SG exited:15`), which is a better record than nothing.
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                self._proc.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                try:
                    self._proc.wait(timeout=config.JUDGE_KILL_WAIT_S)
                except subprocess.TimeoutExpired:
                    pass
        else:
            try:
                self._proc.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:
                pass

        self._drain.join(timeout=2.0)

        meta = isolate_runner.read_meta(self.meta_path)
        observed = facts.from_meta(
            meta, stderr_tail=self.log_tail(config.MAX_DETAIL_BYTES)
            .decode("utf-8", errors="replace"))

        # The wrapper's exit status is the third opinion, and the only way to
        # tell "the judge crashed" from "the box failed". isolate's own 2 is
        # not the judge's fault; a 0/1 with a meta file is.
        observed["wrapperExit"] = self._proc.returncode
        self._finished = True
        self._facts = observed
        return observed

    def close(self) -> None:
        """Release the pipes and give the box back. Does not wait.

        The box is released here rather than by the caller because this object
        owns it: a `JudgeRun` that was started and never finished would
        otherwise leak its id, and the pool's whole job is that it cannot.
        """
        for stream in (self._proc.stdout, self._proc.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except OSError:
                pass
        if self._proc.poll() is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass
            try:
                self._proc.wait(timeout=config.JUDGE_KILL_WAIT_S)
            except subprocess.TimeoutExpired:
                pass
        # The box is released here rather than by the caller because this
        # object owns it: a JudgeRun that was started and never finished would
        # otherwise leak its id. `--cleanup` is also what kills the player
        # processes a SIGKILLed wrapper leaves behind.
        if self._pool is not None:
            try:
                self._pool.release(self.box_id)
            except Exception:                   # noqa: BLE001
                pass

    # --- the pipe ---------------------------------------------------------

    def _drain_loop(self) -> None:
        """Read until EOF, keeping only the newest `_log_cap` bytes.

        Never raises: a broken pipe here means the judge is gone, which is
        information already available from `poll`, not an error to report from
        a background thread.
        """
        stream = self._proc.stdout
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(config.JUDGE_LOG_READ)
                if not chunk:
                    return
                with self._ring_lock:
                    self._ring = (self._ring + chunk)[-self._log_cap:]
        except (OSError, ValueError):
            return


def start(*, pool, judge_dir: str, entry: str, socket_path: str, home: str,
          mem_mb: int, wall_ms: int, log=None, evaluation: str = "") -> JudgeRun:
    """Create a box and `--run` the judge inside it.

    The box gets no player directories: the judge sees its own files and the
    socket, and nothing else. `--dir=box=` deletes the default rule and the
    bare rule adds the judge's directory read-only, so the judge cannot edit
    its own package -- which matters because the entry is the thing the driver
    execs.

    **The judge's command line is `./<entry>`, not `[/usr/bin/python3, ...]`.**
    A judge is an executable with a shebang (`出题指南`), and running it as a
    file is what makes the shebang the author's choice rather than a hard-coded
    interpreter.

    **The environment is a whitelist**, built here rather than inherited. The
    socket path is the only variable that carries information.
    """
    box_id = pool.acquire()
    meta_path = os.path.join(judge_dir, ".judge.meta")
    try:
        os.unlink(meta_path)
    except OSError:
        pass

    environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": home,
        "TMPDIR": os.path.join(home, "tmp"),
        "HEURENA_SOCKET": "/box/rpc.sock",
    }

    try:
        isolate_runner.reset_box(box_id=box_id)
        proc = isolate_runner.run_in_box(
            box_id=box_id,
            ev_dir=judge_dir,
            argv=[f"./{entry}"],
            limits={
                # No CPU limit: the judge's budget is the evaluation's wall
                # clock, and `--time` counts the CPU of every process in the
                # box. A CPU ceiling here would kill a judge that spent its
                # time waiting on players, which is what a judge does.
                "cpuMs": None,
                "wallMs": wall_ms,
                "playerMemMb": mem_mb,
                "procLimit": config.JUDGE_PROCESSES,
            },
            meta_path=meta_path,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            # The judge's diagnostics share one pipe with its output: a
            # traceback interleaved with the prints that led to it is more
            # useful than two files to correlate by hand.
            stderr=subprocess.STDOUT,
            env=environment,
        )
    except (isolate_runner.IsolateError, OSError) as e:
        pool.release(box_id, broken=True)
        raise JudgeStartError(f"cannot start the judge: {e}") from e
    except Exception:
        pool.release(box_id, broken=True)
        raise

    if log is not None:
        log.debug("%s: judge running on box %d", evaluation, box_id)

    run = JudgeRun(box_id=box_id, proc=proc, judge_dir=judge_dir,
                   meta_path=meta_path, pool=pool)
    return run


__all__ = ["JudgeRun", "JudgeStartError", "start"]