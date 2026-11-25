"""The main loop: poll, validate, admit, start an evaluation, repeat.

Three decisions worth knowing before reading the code:

**Always poll.** There is no "short on memory, stop asking" gate (S79). It was
designed and then removed: with ~5.9 GB usable and a gate needing under
512 MB free, admission refuses the third 2 GB task long before the gate could
close, so the gate never runs. Admission is the only test.

**One evaluation thread each.** The judge is synchronous -- one request, one
reply -- so a thread per evaluation is the simplest thing that works, and
there is nothing to share between them except the budget and the box pool.

**Nothing is joined until shutdown.** The main loop starts a thread and
forgets it. The evaluation releases its own budget entry and cleans its own
directory; joining would make the poller wait on work that can take thirty
seconds.

**No cgroups and no watchdog process.** The old supervisor created a cgroup
tree and started a separate watchdog to `cgroup.kill` it if the sandbox died.
With isolate, each box is its own cgroup with `--cg`, and isolate's own
`--cleanup` is the kill that covers it. What replaces the watchdog is the
startup sweep: a box that outlived a crashed sandbox is found by `boxpool`'s
`sweep` and cleaned before any evaluation runs. That is a weaker guarantee --
it cleans on the *next* start rather than immediately -- and it is enough
because the leaked thing is a bounded set of ids in a range of a thousand.
"""

from __future__ import annotations

import os
import shutil
import signal
import threading

from . import budget as budget_mod
from . import boxpool, config, validate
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

        self._budget = budget_mod.Budget(reserve_mb=reserve_mb)
        self._pool = boxpool.BoxPool()

        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._threads_lock = threading.Lock()

        #: Why the loop stopped, when the reason matters to the exit code.
        #: A rejected token is not a normal stop -- it means the operator has
        #: a credential problem, and a zero exit would hide it from whatever
        #: started this process.
        self._fatal: str | None = None

    # --- lifecycle --------------------------------------------------------

    def run(self) -> int:
        self._install_signal_handlers()
        self._clean_start()

        self._log.info("sandbox starting: boxes %d..%d, tmp %s",
                       self._pool.first, self._pool.last, self._tmp_root)
        self._log.info("capacity: %s", self._budget.describe())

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

        promised = _promised_mb(task)
        if not self._budget.can_accept(promised):
            detail = self._budget.why_not(promised)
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

        self._budget.reserve(task.key, promised)
        self._log.info("%s: accepted (%d MB promised, %d players) -- %s",
                       task.key, promised, len(task.players),
                       self._budget.describe())

        evaluation = Evaluation(
            task,
            server=self._server,
            budget=self._budget,
            pool=self._pool,
            log=self._log,
            tmp_root=self._tmp_root,
        )
        evaluation.set_dispatched_at(getattr(work, "dispatched_at", None))

        thread = threading.Thread(
            target=evaluation.run, name=f"eval-{task.key}", daemon=True)
        with self._threads_lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            self._threads.append(thread)
        thread.start()

    # --- startup cleanup --------------------------------------------------

    def _clean_start(self) -> None:
        """Remove what a previous run left behind.

        **Only our own two locations** (S46). /tmp is shared and world-writable;
        deleting entries we did not create is not something a judging host may
        do, even when the path looks unused today.

        Safe because nothing can be running at startup: anything found is from
        a run that died, and the sandbox's lock is already held.
        """
        self._clean_tmp()
        self._pool.sweep(log=self._log)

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
            # Files the box uid wrote (a compiled artifact) cannot be unlinked
            # by this process, so the directory may survive. Say so once rather
            # than pretending the sweep worked.
            if os.path.isdir(path):
                self._log.warning("%s could not be fully removed: its files "
                                  "belong to a box uid from the previous run",
                                  path)
            else:
                removed += 1
        if removed:
            self._log.info("cleared %d leftover evaluation director%s",
                           removed, "y" if removed == 1 else "ies")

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
        """Stop what is running and remove what is ours.

        Each evaluation thread owns its boxes and closes them in its own
        teardown, so waiting for the threads is what releases the ids. A thread
        blocked in `select` is released by its judge's socket closing, which
        `Evaluation._teardown` does -- so the join is bounded by the judge's
        own kill wait, not by the wall clock.
        """
        self._stop.set()

        with self._threads_lock:
            alive = [t for t in self._threads if t.is_alive()]

        if alive:
            self._log.info("stopping %d evaluation(s)", len(alive))
            for thread in alive:
                thread.join(timeout=config.JUDGE_KILL_WAIT_S + 2.0)

        # Anything still in the pool after the threads are gone is a leak from
        # a thread that did not finish. Sweeping is cheap and it is the one
        # thing that must not wait for the next start.
        self._pool.sweep(log=self._log)
        _quiet_rmtree(self._tmp_root)

        self._log.info("stopped")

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


def _promised_mb(task: validate.Task) -> int:
    """What one evaluation promises the memory account.

    The two limits its boxes will enforce, added: `playerMemMb` per player box
    (at most two), and `judgeMemMb` for the judge's. That is a ceiling rather
    than an estimate, which is what admission wants -- a task that promised
    2 GB and used 200 MB still has to be assumed capable of using 2 GB.
    """
    return task.player_mem_mb * len(task.players) + task.judge_mem_mb


def _looks_like_ours(path: str) -> bool:
    """Whether a directory under TMP_ROOT was made by a sandbox.

    The marker is the socket or the copied client: only an evaluation
    directory has either, and the sandbox is the only thing that creates
    them. Cheap to check, and it means a shared /tmp cannot cost someone else
    their data.
    """
    return (os.path.exists(os.path.join(path, "judge", "rpc.sock"))
            or os.path.exists(os.path.join(path, "judge", "rpc_client.py")))


def _quiet_rmtree(path: str) -> None:
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:                           # noqa: BLE001
        pass