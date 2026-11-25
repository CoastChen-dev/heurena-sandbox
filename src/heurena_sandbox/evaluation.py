"""One evaluation, from a dispatch to a posted result.

The shape:

    run()
      _prepare()       directory tree, socket, box for the judge
      _start_judge()   `--run` the entry inside its box
      _serve()         the RPC loop, with the wall clock as select's timeout
      _settle()        read the judge's meta, decide
      _teardown()      stop the judge, release every box, remove the tree
      _report()        post the result, with backoff

The order of the last three is not negotiable and is explained where each one
is called:

  - `_settle` before `_teardown`: the judge's facts live in a meta file, and
    the run's own cleanup is what makes the box reusable.
  - `_report` after `_teardown`: a claim that the evaluation ended must not
    arrive while it is still holding memory and box ids.
  - `_report` inside a nested try: teardown does many fallible things, and
    none of them may prevent the server from being told.

**What changed from the unisolate version, and why it is simpler.** There is no
cgroup to create, budget, kill or remove: isolate owns the cgroup and the
driver only names a limit. There is no uid pool: a box id *is* the uid owner,
and `BoxPool` hands those out. The judge is no longer "outside the sandbox with
a cgroup around it" -- it is a fifth process in a box of its own, with
`judgeMemMb` as a hard `--cg-mem`, which is the only way a non-root driver can
bound it (`最终架构` §6.1).

**The judge's box is not optional.** It is the difference between "a judge with
a runaway loop takes the host down" and "a judge with a runaway loop is killed
and the evaluation is retried". A judge that is OOM-killed is
`internal_error`, never a player's loss (`最终架构` §6.1).

**Threading.** One instance, one thread. `budget.release` is the only call that
crosses threads and it takes the lock itself. Nothing else here is shared.
"""

from __future__ import annotations

import os
import shutil
import time

from . import (boxpool, config, facts, handlers, isolate_runner, paths, rpc,
               rpc_client, validate, verdict)


class Evaluation:
    """A single dispatch. Construct, then `run()` on its own thread."""

    def __init__(self, task: validate.Task, *, server, budget, pool, log,
                 tmp_root: str):
        self._task = task
        self._server = server
        self._budget = budget
        self._pool = pool
        self._log = log
        self._tmp_root = tmp_root

        self._dir: str | None = None
        self._judge_dir: str | None = None
        self._rpc: rpc.RpcServer | None = None
        self._judge: "judge_box.JudgeRun | None" = None

        self._ops: handlers.Handlers | None = None
        self._deadline: float = 0.0
        self._dispatched_at: float | None = None  # unix time of dispatch

    # --- entry ------------------------------------------------------------

    def run(self) -> None:
        outcome = verdict.Outcome.failed(
            verdict.INTERNAL_ERROR, "the evaluation never reached a verdict")
        try:
            self._prepare()

            result = self._serve()

            observed = self._settle(result)
            outcome = verdict.decide(
                wall_hit=result.wall_hit,
                judge=observed,
                finished_outcome=result.outcome,
                judge_log=self._judge.log_tail(config.MAX_DETAIL_BYTES)
                if self._judge else b"",
            )

        except _Refused as refusal:
            # Admission-style refusals arrive before anything is created, and
            # are reported as their own kind: the server should re-dispatch
            # rather than record a failure.
            outcome = verdict.Outcome.failed(refusal.kind, refusal.detail)

        except BaseException as exc:            # noqa: BLE001
            # BaseException on purpose: a KeyboardInterrupt in this thread is
            # the operator shutting the sandbox down, and the server should
            # still hear something rather than waiting for the key to expire.
            self._log.error("evaluation %s failed: %r", self._key, exc)
            outcome = verdict.Outcome.failed(
                verdict.INTERNAL_ERROR, _describe(exc))

        finally:
            try:
                self._teardown()
            finally:
                try:
                    self._report(outcome)
                finally:
                    self._budget.release(self._key)

    # --- prepare ----------------------------------------------------------

    def _prepare(self) -> None:
        """Create the directory tree, the socket and the judge's box.

        `EV/` is 0700 because it holds player source; each player directory
        (`EV/a`, `EV/b`) is 0777 because the writer inside it is the box uid,
        not this process (`最终架构` §一.1). The judge directory is 0755 and
        **not** 0700: the box uid has to `chdir` into it and exec the entry,
        and a 0700 directory owned by the driver makes that `Permission
        denied` (measured).
        """
        self._dir = paths.eval_dir(self._tmp_root, self._task.key)

        # A key is supposed to be unique per dispatch. If one is already in
        # use, the server generated a duplicate or re-sent an old one -- and
        # silently adopting the existing directory would run two evaluations
        # under one tree.
        if os.path.exists(self._dir):
            raise _Refused(
                verdict.KEY_DUPLICATE,
                f"key {self._task.key!r} is already in use on this host; "
                f"the server's key generation produced a duplicate")

        os.makedirs(self._dir, mode=0o700)
        os.makedirs(os.path.join(self._dir, "logs"), mode=0o700, exist_ok=True)
        os.makedirs(os.path.join(self._dir, "tmp"), mode=0o700, exist_ok=True)

        self._judge_dir = os.path.join(self._dir, "judge")
        os.makedirs(self._judge_dir, mode=0o755)
        os.chmod(self._judge_dir, 0o755)

        self._write_judge_files()
        self._copy_rpc_client()

        # Keep only the player files this dispatch actually declares. The
        # players' directories are created at spawn, not here, because a
        # compile failure should not leave a directory behind with no owner.
        self._ops = handlers.Handlers(
            task=self._task, pool=self._pool, ev_root=self._dir,
            log=self._log, evaluation=self._task.key)

        socket_path = paths.socket_path(self._judge_dir)
        self._rpc = rpc.RpcServer(socket_path)
        self._rpc.listen()
        # The judge runs as a 1000xx uid inside a box; connect(2) needs write
        # permission on the socket inode, and `rpc` makes it 0600. 0666 is
        # safe here -- the socket lives in a 0700 directory, so no one outside
        # this evaluation can reach it.
        os.chmod(socket_path, 0o666)

        self._deadline = _deadline_from(self._task, self._dispatched_at)
        if self._dispatched_at is None:
            self._log.warning(
                "no usable Date header; the wall clock for %s starts now "
                "instead of at dispatch, so a wall_killed result may arrive "
                "after the key expires", self._task.key)

        self._log.info("%s: prepared %s (%d MB/player, %d MB judge, %d players "
                       "max, %d ms evaluation wall)",
                       self._task.key, self._dir, self._task.player_mem_mb,
                       self._task.judge_mem_mb, self._task.max_players,
                       self._task.evaluation_wall_ms)

        self._start_judge()

    def _write_judge_files(self) -> None:
        """Write the pack. Every file 0644, then the entry 0755.

        `judge.files` cannot express a mode, so the sandbox decides: sources
        are readable data, and exactly one file -- the entry -- is a program.
        The judge author supplies the shebang; an entry without one fails to
        exec and shows up as `judge_crashed` with the OS message in the detail.
        """
        assert self._judge_dir is not None
        for name, content in self._task.judge.files.items():
            path = os.path.join(self._judge_dir, name)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(path, 0o644)

        entry = paths.entry_path(self._judge_dir, self._task.judge.entry)
        os.chmod(entry, 0o755)

    def _copy_rpc_client(self) -> None:
        """Put the judge's client library next to its entry point.

        The judge imports `rpc_client` and nothing else from this package --
        the package is not on its path, and should not be. Copying the single
        self-contained file is what makes the judge's world exactly its
        evaluation directory.

        `languages.py` is **not** copied any more: under the new interface a
        pack does not choose a compile command, so it has no use for the
        table (`契约` §2.3's "five lines become one").
        """
        assert self._judge_dir is not None
        package = os.path.dirname(os.path.abspath(__file__))
        source = os.path.join(package, "rpc_client.py")
        shutil.copyfile(source, os.path.join(self._judge_dir, "rpc_client.py"))
        os.chmod(os.path.join(self._judge_dir, "rpc_client.py"), 0o644)

    # --- the judge --------------------------------------------------------

    def _start_judge(self) -> None:
        """Start the judge inside a box of its own.

        Its limits are the driver's, not the pack's: `--cg-mem=judgeMemMb` is
        the pack's declared ceiling for the judge (contract §3), `--processes`
        is headroom for a judge that forks, and its clocks are the evaluation
        wall clock -- a judge still running when the evaluation's wall clock
        expires has run out of time by definition.

        Failure here is `_Refused(JUDGE_CRASHED)`: nothing was started, so
        nothing has a verdict to give, and the server's retry policy is what
        should handle it.
        """
        from . import judge_box

        assert self._dir is not None and self._judge_dir is not None

        try:
            self._judge = judge_box.start(
                pool=self._pool,
                judge_dir=self._judge_dir,
                entry=self._task.judge.entry,
                socket_path=paths.socket_path(self._judge_dir),
                home=self._dir,
                mem_mb=self._task.judge_mem_mb,
                wall_ms=self._task.evaluation_wall_ms,
                log=self._log,
                evaluation=self._key)
        except judge_box.JudgeStartError as e:
            raise _Refused(verdict.JUDGE_CRASHED, str(e)) from e

    # --- the RPC loop -----------------------------------------------------

    def _serve(self) -> "_ServeResult":
        """Serve the judge until finish, disconnect, or the wall clock.

        `select`'s timeout is the wall clock. There is no separate timer
        thread: this loop is the only thing that has to notice the deadline,
        and it is already blocking on the socket, so the deadline becomes the
        timeout and a tick is the check.

        **A judge that dies before connecting.** `select` on a listening
        socket says nothing about the process that was supposed to connect. A
        judge that execs and then crashes -- a syntax error, a missing import,
        an exception at module level -- leaves the sandbox waiting for a
        connection that will never come, until the wall clock decides the
        outcome and reports `wall_killed` for what was actually a crash. The
        deadline check on each tick already runs; what it needed was also to
        look at the judge.

        Application errors -- a bad request, a failed spawn, a player that is
        gone -- become replies and the loop continues. Only the three ways of
        *ending* leave the loop.
        """
        assert self._rpc is not None
        result = _ServeResult()

        while True:
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                result.wall_hit = True
                result.reason = "wall clock"
                return result

            event = self._rpc.wait_readable(
                max(0.0, min(remaining, config.SELECT_TICK_S)))

            if event.kind == rpc.KIND_TICK:
                # Only when there is nothing to read is the judge's exit the
                # most interesting thing. **Order matters**: a judge that
                # called `finish` and then exited is gone, and checking the
                # process first would report `judge_crashed` for an evaluation
                # that had already settled. That is exactly what happened the
                # first time (see `test_an_oversized_outcome_is_refused`).
                if self._judge_exited_early():
                    result.reason = "judge exited before finishing"
                    return result
                continue

            if event.kind == rpc.KIND_EOF:
                # The socket closed. The judge may still be running (it closed
                # deliberately) or already gone; either way this loop is over,
                # and `_settle` will establish which.
                result.reason = "judge closed the connection"
                return result

            reply, stop = handlers.dispatch(
                self._ops.table(), event, log=self._log, evaluation=self._key)
            try:
                self._rpc.send(reply)
            except ConnectionError:
                result.reason = "judge closed the connection"
                return result

            if stop:
                result.finished = True
                result.outcome = self._ops.finished
                result.reason = "finish"
                return result

    def _judge_exited_early(self) -> bool:
        """Whether the judge ended without the loop being told.

        Without it a crashed judge is indistinguishable from a silent one for
        as long as the wall clock allows.
        """
        return self._judge is not None and self._judge.poll()

    # --- settle -----------------------------------------------------------

    def _settle(self, result: "_ServeResult") -> dict:
        """Reap the judge, then read its facts.

        The judge is stopped whether or not it finished. After `finish` it has
        nothing left to contribute, and a judge that loops forever after
        finishing would burn until teardown.
        """
        assert self._judge is not None
        grace = (config.JUDGE_EXIT_GRACE_S if result.finished
                 else config.JUDGE_KILL_WAIT_S)
        observed = self._judge.finish(grace)

        # Contract §2.2: a pack that does not catch `CompileFailed` still
        # produces a correct result. Such a judge dies with the traceback and
        # never calls `finish`, so the driver supplies the outcome itself --
        # otherwise a submission that does not build would be reported as a
        # judge crash, which is both wrong and unactionable.
        if result.outcome is None and self._ops is not None:
            supplied = self._ops.compile_failure_outcome()
            if supplied is not None:
                result.outcome = supplied
                result.finished = True
                self._log.info("%s: the judge never finished; recorded a "
                               "compile failure from the driver instead",
                               self._key)
        return observed

    # --- teardown ---------------------------------------------------------

    def _teardown(self) -> None:
        """Remove everything, whether or not it was created.

        `_prepare` can fail on its third line, so every step here has to
        tolerate its subject being absent. Teardown's job is to finish, not to
        report -- failures are the verdict's business and `_report`'s.
        """
        _quiet(self._ops.close_all if self._ops else None)
        _quiet(self._close_rpc)
        _quiet(self._close_judge)
        _quiet(self._remove_dir)

    def _close_rpc(self) -> None:
        if self._rpc is not None:
            self._rpc.close()
            self._rpc = None

    def _close_judge(self) -> None:
        if self._judge is not None:
            self._judge.close()

    def _remove_dir(self) -> None:
        """Remove the tree. Best effort.

        A file the box uid wrote is owned by 1000xx, and this process cannot
        unlink it. That is what `--cleanup` would have fixed on the box side,
        but the *external* directory is not cleanaed by `--cleanup` -- it is
        only unmounted. So a leftover artifact becomes a file in a 0700
        directory that nobody can read; the next start's `_clean_tmp` sees a
        directory it recognises and gives up on it the same way. Acceptable:
        the directory is empty of anything secret, and the alternative is
        running as root, which the whole migration exists to avoid.
        """
        if self._dir is None:
            return
        shutil.rmtree(self._dir, ignore_errors=True)
        if os.path.isdir(self._dir):
            self._log.debug("%s: %s could not be fully removed (files owned by "
                            "the box uid)", self._key, self._dir)

    # --- report -----------------------------------------------------------

    def _report(self, outcome: verdict.Outcome) -> None:
        """Post the result. Never raises.

        Retrying and giving up are both decisions the server's availability
        makes for us, and neither is worth failing the evaluation over -- the
        evaluation already ended, and the task will be re-dispatched if the key
        expired. Five attempts, then a log line: holding a result in memory for
        a later attempt would be a second source of truth about something the
        server has already stopped waiting for.
        """
        payload = {
            "evaluationId": self._task.evaluation_id,
            "key": self._task.key,
            "ok": outcome.ok,
        }
        if outcome.ok:
            payload["outcome"] = outcome.outcome
        else:
            payload["error"] = {
                "kind": outcome.kind,
                "detail": outcome.detail[:config.MAX_DETAIL_BYTES],
            }

        for attempt, delay in enumerate(config.RETRY_DELAYS_S, start=1):
            result = self._server.post(payload)

            if result.accepted:
                self._log.info("%s: reported %s", self._key, outcome.describe())
                return
            if result.expired:
                # The task was re-dispatched; this result is for a run nobody
                # is waiting for. Dropping it is the designed outcome (S40).
                self._log.info("%s: result dropped, key expired", self._key)
                return
            if result.unauthorized:
                self._log.error("%s: server rejected the token; check the "
                                "whitelist. Result for %s dropped",
                                self._key, self._task.evaluation_id)
                return

            self._log.warning("%s: report attempt %d failed, retrying in %ds",
                              self._key, attempt, delay)
            time.sleep(delay)

        self._log.error("%s: could not report %s after %d attempts; dropping it",
                        self._key, outcome.describe(), len(config.RETRY_DELAYS_S))

    # --- small things -----------------------------------------------------

    @property
    def _key(self) -> str:
        return self._task.key

    def judge_log(self) -> str:
        """What the judge printed, decoded. For acceptance tools, not the report.

        The reported detail already carries the tail; this is the whole ring
        buffer, which is what a "show me the game" tool wants.
        """
        if self._judge is None:
            return ""
        return self._judge.log_tail(config.JUDGE_LOG_BYTES).decode(
            "utf-8", errors="replace")

    def set_dispatched_at(self, dispatched_at: float | None) -> None:
        """Give this evaluation the server's dispatch time before it runs.

        A unix timestamp, already parsed from the `Date` header by
        `server.py`. None means the header was missing, and the wall clock
        will start late -- the caller logs that.
        """
        self._dispatched_at = dispatched_at


class _ServeResult:
    """How the RPC loop ended."""

    __slots__ = ("finished", "outcome", "wall_hit", "reason")

    def __init__(self, *, finished=False, outcome=None, wall_hit=False, reason=""):
        self.finished = finished
        self.outcome = outcome
        self.wall_hit = wall_hit
        self.reason = reason

    def __repr__(self) -> str:
        return (f"_ServeResult(finished={self.finished}, wall_hit={self.wall_hit}, "
                f"reason={self.reason!r})")


class _Refused(Exception):
    """The evaluation could not start, for a reason the server should know."""

    def __init__(self, kind: str, detail: str):
        self.kind = kind
        self.detail = detail
        super().__init__(detail)


# --- helpers ---------------------------------------------------------------


def _deadline_from(task: validate.Task, dispatched_at: float | None) -> float:
    """The evaluation's wall clock, as a monotonic instant.

    The zero point is the server's dispatch, not our receipt of the task. If
    we started counting on receipt, our deadline would be one network hop
    later than the server's key expiry, and every `wall_killed` result would
    arrive a hop too late to be accepted.

    A missing timestamp degrades to counting from now: the old, slightly
    generous behaviour. The caller logs it, because it means a wall-killed
    result may miss its window.
    """
    window = task.evaluation_wall_ms / 1000.0
    elapsed = 0.0
    if dispatched_at is not None:
        try:
            elapsed = max(0.0, time.time() - float(dispatched_at))
        except (TypeError, ValueError):
            elapsed = 0.0
    return time.monotonic() + window - elapsed


def _describe(exc: BaseException) -> str:
    """A one-line description of an exception, for a JSON detail field."""
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= 400 else text[:397] + "..."


def _quiet(fn) -> None:
    """Run a teardown step, swallowing anything it raises.

    Every caller is in `_teardown`, where an exception would prevent the steps
    after it -- and the report after them -- from running. A cleanup that
    stops halfway is worse than one that skips a step loudly.
    """
    if fn is None:
        return
    try:
        fn()
    except Exception:                           # noqa: BLE001
        pass