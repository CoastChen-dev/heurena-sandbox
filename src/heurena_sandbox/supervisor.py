"""The main loop: poll, validate, admit, start an evaluation, repeat.

Three decisions worth knowing before reading the code:

**Always poll.** There is no "short on memory, stop asking" gate (S79). It was
designed and then removed: with ~5.9 GB usable and a gate needing under
512 MB free, admission refuses the third 2 GB task long before the gate could
close, so the gate never runs. Admission is the only test.

**One evaluation thread each.** The judge is synchronous -- one request, one
reply -- so a thread per evaluation is the simplest thing that works, and
there is nothing to share between them except the budget.

**Nothing is joined until shutdown.** The main loop starts a thread and
forgets it. The evaluation releases its own budget entry and cleans its own
directory; joining would make the poller wait on work that can take thirty
seconds.
"""

from __future__ import annotations

import os
import shutil
import signal
import threading
import time

from . import budget as budget_mod
from . import config, paths, validate
from .evaluation import Evaluation
from .server import Server


class Supervisor:
    """One instance per process, holding the lock for its whole life.

    `lock` is kept, not merely acquired: dropping the reference closes the fd,
    which releases it (see lock.Lock).
    """

    def __init__(self, *, token, server_url, tmp_root, reserve_mb, lock, log):
        self._token = token
        self._server = Server(server_url, token)
        self._tmp_root = tmp_root
        self._lock = lock
        self._log = log

        self._sandbox_root = paths.sandbox_root(token[:12])
        self._budget = budget_mod.Budget(reserve_mb=reserve_mb)

        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._threads_lock = threading.Lock()

        self._watchdog_proc = None
        self._watchdog_write_fd = -1

        #: Why the loop stopped, when the reason matters to the exit code.
        #: A rejected token is not a normal stop -- it means the operator has
        #: a credential problem, and a zero exit would hide it from whatever
        #: started this process.
        self._fatal: str | None = None

    # --- lifecycle --------------------------------------------------------

    def run(self) -> int:
        self._install_signal_handlers()
        self._clean_start()

        self._log.info("sandbox starting: %s", self._sandbox_root)
        self._log.info("capacity: %s", self._budget.describe())

        self._start_watchdog()

        try:
            self._loop()
        except KeyboardInterrupt:
            pass
        finally:
            self._shutdown()

        if self._fatal:
            return 4
        return 0

    def _loop(self) -> None:
        """Poll for work until stopped.

        The three exits from one iteration are all ordinary:

          204        server has nothing; wait a moment and ask again
          401        token rejected; exit, because it will not fix itself
          refused    this task does not fit; tell the server and back off
        """
        while not self._stop.is_set():
            result = self._server.poll(config.POLL_READ_TIMEOUT_S,
                                       should_stop=self._stop.is_set)

            if result.work is None:
                if result.unauthorized:
                    # A device token is a credential (S35). A rejected one
                    # means the whitelist and the file disagree, and no amount
                    # of retrying changes that.
                    self._log.error(
                        "server rejected the device token. Check %s against the "
                        "server's sandbox whitelist. Stopping.",
                        config.TOKEN_FILE)
                    self._fatal = "token rejected"
                    self._stop.set()
                    return
                if result.empty:
                    # The server held the poll for its full window and had
                    # nothing. Ask again immediately -- but through the same
                    # small sleep, so a server that answers instantly cannot
                    # turn this into a busy loop.
                    self._sleep(config.POLL_MIN_GAP_S)
                else:
                    self._sleep_backoff()
                continue

            self._handle(result.work)

    def _handle(self, work) -> None:
        """Validate, admit, and start. Every failure is reported, not raised."""
        try:
            task = validate.validate(work.body)
        except validate.InvalidTask as e:
            # A malformed dispatch is the server's bug, not a task failure --
            # but the server still needs to know, or it waits for the key.
            self._log.error("rejected a dispatch: %s", e.detail)
            self._report_invalid(work.body, e.detail)
            return

        if not self._budget.can_accept(task.mem_mb, task.max_players):
            detail = self._budget.why_not(task.mem_mb, task.max_players)
            self._log.info("%s: refused, %s", task.key, detail)
            # Refused, not failed: the server should re-dispatch this
            # elsewhere rather than record a failure against the game.
            self._server.post({
                "evaluationId": task.evaluation_id,
                "key": task.key,
                "ok": False,
                "error": {"kind": "insufficient_memory", "detail": detail},
            })
            self._sleep(config.REFUSE_BACKOFF_S)
            return

        self._budget.reserve(task.key, task.mem_mb, task.max_players)
        self._log.info("%s: accepted (%d MB, %d players) -- %s",
                       task.key, task.mem_mb, task.max_players,
                       self._budget.describe())

        evaluation = Evaluation(
            task,
            server=self._server,
            budget=self._budget,
            log=self._log,
            sandbox_root=self._sandbox_root,
            tmp_root=self._tmp_root,
        )
        evaluation.set_dispatched_at(getattr(work, "dispatched_at", None))

        thread = threading.Thread(
            target=evaluation.run, name=f"eval-{task.key}", daemon=True)
        with self._threads_lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            self._threads.append(thread)
        thread.start()

    # --- watchdog ---------------------------------------------------------

    def _start_watchdog(self) -> None:
        """Start the process that kills this tree if we die.

        The write end of the pipe stays in our fd table and is never closed
        explicitly: closing it looks exactly like dying, and the watchdog would
        kill a tree that is about to be cleaned up properly. The process
        exiting closes it, which is the signal we want.

        Best effort. If the watchdog cannot start, the sandbox keeps running:
        losing the crash guarantee is bad, but refusing to run at all is worse,
        and the next startup's cleanup covers the residue either way.
        """
        import subprocess
        import sys

        os.makedirs(self._sandbox_root, mode=0o755, exist_ok=True)

        read_fd, write_fd = os.pipe()
        watchdog = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "watchdog.py")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-S", "-B", watchdog,
                 self._sandbox_root, str(read_fd)],
                # The read end is the only thing it gets. Everything else --
                # including the write end, which would make the pipe never
                # close -- must stay out of the child.
                pass_fds=(read_fd,),
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True)
        except OSError as e:
            os.close(read_fd)
            os.close(write_fd)
            self._log.warning("watchdog did not start (%s); a crash would "
                              "leave processes running until the next start", e)
            return

        os.close(read_fd)               # only the watchdog holds it now
        # Keep the write end alive for the process's lifetime. Stored on the
        # instance so nothing can collect it.
        self._watchdog_write_fd = write_fd
        self._watchdog_proc = proc
        self._log.debug("watchdog pid %d guarding %s", proc.pid, self._sandbox_root)

    # --- startup cleanup --------------------------------------------------

    def _clean_start(self) -> None:
        """Remove what a previous run left behind.

        **Only our own two locations** (S46). /tmp is shared and world-writable;
        deleting entries we did not create is not something a judging host may
        do, even when the path looks unused today.

        Safe because nothing can be running at startup: anything found is from
        a run that died.
        """
        self._clean_tmp()
        self._clean_cgroup()

    def _clean_tmp(self) -> None:
        if not os.path.isdir(self._tmp_root):
            os.makedirs(self._tmp_root, mode=0o700, exist_ok=True)
            return

        removed = 0
        for name in os.listdir(self._tmp_root):
            path = os.path.join(self._tmp_root, name)
            if not os.path.isdir(path):
                continue
            if not _looks_like_ours(path):
                self._log.warning("leaving %s alone: not a sandbox directory", path)
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        if removed:
            self._log.info("cleared %d leftover evaluation director%s",
                           removed, "y" if removed == 1 else "ies")

    def _clean_cgroup(self) -> None:
        """Remove our own cgroup tree, and only ours.

        unisolate's `sweep_orphans` handles `child-*` and `host-*`; the
        `<key>` level is ours. We do not call it: it would also touch trees
        belonging to anything else using unisolate on this host.
        """
        if not os.path.isdir(self._sandbox_root):
            return
        try:
            from unisolate import cgroup
            cgroup.remove_tree(self._sandbox_root)
            self._log.info("removed leftover cgroup tree %s", self._sandbox_root)
        except Exception as e:                  # noqa: BLE001
            self._log.warning("could not clear %s: %s", self._sandbox_root, e)

    # --- shutdown ---------------------------------------------------------

    def _install_signal_handlers(self) -> None:
        """SIGTERM and SIGINT both mean stop now, not finish what you have.

        In-flight results would be re-dispatched anyway (S40), and making an
        operator wait after Ctrl-C is not acceptable. The handler only sets a
        flag; the loop notices it.
        """
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self._on_signal)

    def _on_signal(self, signum, frame) -> None:
        self._log.warning("signal %d: stopping", signum)
        self._stop.set()

    def _shutdown(self) -> None:
        """Kill what is running, remove what is ours, and return.

        `cgroup.kill` before joining, not after: an evaluation thread may be
        blocked in select waiting for a judge that is already dead, and killing
        the tree closes the socket, which releases it. Joining first would sit
        there until the deadline.
        """
        self._stop.set()

        with self._threads_lock:
            alive = [t for t in self._threads if t.is_alive()]

        if alive:
            self._log.info("stopping %d evaluation(s)", len(alive))
            # Kill the whole tree first: an evaluation thread blocked in
            # select is released by its socket closing, which this does.
            self._remove_cgroup_tree()
            for thread in alive:
                thread.join(timeout=config.JUDGE_KILL_WAIT_S + 2.0)
        else:
            # No evaluations, but the tree still exists -- and the watchdog
            # exits when its tree is gone. Removing it here is what lets the
            # watchdog see its cue, so this is not tidiness.
            self._remove_cgroup_tree()

        _quiet_rmtree(self._tmp_root)

        # With the tree gone, the watchdog has nothing to guard and exits on
        # its next check. Give it a moment rather than leaving an orphan.
        proc = self._watchdog_proc
        if proc is not None:
            try:
                proc.wait(timeout=3.0)
            except Exception:                   # noqa: BLE001
                try:
                    proc.kill()
                except Exception:               # noqa: BLE001
                    pass
                proc.wait(timeout=2.0)

        self._log.info("stopped")

    def _remove_cgroup_tree(self) -> None:
        """Remove our cgroup tree, whether or not anything is running in it."""
        if not os.path.isdir(self._sandbox_root):
            return
        try:
            from unisolate import cgroup
            if not cgroup.remove_tree(self._sandbox_root):
                self._log.warning("%s could not be removed; something is still "
                                  "in it", self._sandbox_root)
        except Exception as e:                  # noqa: BLE001
            self._log.error("could not clear %s: %s", self._sandbox_root, e)

    # --- helpers ----------------------------------------------------------

    def _sleep(self, seconds: float) -> None:
        """Sleep, but wake for a stop signal."""
        self._stop.wait(seconds)

    def _sleep_backoff(self) -> None:
        """The 1/2/4/8/16 schedule, then a slow steady retry.

        Never gives up: this host is meant to stay up (U4), and a server
        restart lasting longer than half a minute should not require someone
        to log in and start the judging machine again.

        **The retries poll with the normal window, not a shorter one.** A poll
        shorter than the server's hold can never see the 204 that ends the
        retry, so the loop would have no way back to normal operation; that is
        a real outage, not a theory. Responsiveness to a stop signal comes from
        `should_stop` instead: the wait is done in 0.2 s slices, so Ctrl-C is
        noticed within one slice no matter how long the window is.
        """
        for delay in config.RETRY_DELAYS_S:
            self._log.warning("poll failed; retrying in %ds", delay)
            self._sleep(delay)
            if self._stop.is_set():
                return
            result = self._server.poll(config.POLL_READ_TIMEOUT_S,
                                       should_stop=self._stop.is_set)
            if self._stop.is_set():
                return
            if result.work is not None:
                self._handle(result.work)
                return
            if result.unauthorized:
                self._fatal = "token rejected"
                self._stop.set()
                return
            if result.empty:
                return

        while not self._stop.is_set():
            self._log.warning("poll still failing; retrying in %ds",
                              config.SLOW_RETRY_S)
            self._sleep(config.SLOW_RETRY_S)
            if self._stop.is_set():
                return
            result = self._server.poll(config.POLL_READ_TIMEOUT_S,
                                       should_stop=self._stop.is_set)
            if self._stop.is_set():
                return
            if result.work is not None:
                self._handle(result.work)
                return
            if result.unauthorized:
                self._fatal = "token rejected"
                self._stop.set()
                return
            if result.empty:
                return

    def _report_invalid(self, body: object, detail: str) -> None:
        """Tell the server a dispatch was unusable, if it can be identified."""
        if not isinstance(body, dict):
            return
        key = body.get("key")
        evaluation_id = body.get("evaluationId")
        if not isinstance(key, str) or not isinstance(evaluation_id, str):
            return
        self._server.post({
            "evaluationId": evaluation_id,
            "key": key,
            "ok": False,
            "error": {"kind": "internal_error",
                      "detail": f"dispatch rejected: {detail}"[:config.MAX_DETAIL_BYTES]},
        })


def _looks_like_ours(path: str) -> bool:
    """Whether a directory under TMP_ROOT was made by a sandbox.

    The marker is the socket or the copied entry: only an evaluation directory
    has either, and the sandbox is the only thing that creates them. Cheap to
    check, and it means a shared /tmp cannot cost someone else their data.
    """
    return (os.path.exists(os.path.join(path, "rpc.sock"))
            or os.path.exists(os.path.join(path, "rpc_client.py")))


def _quiet_rmtree(path: str) -> None:
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:                           # noqa: BLE001
        pass