"""One evaluation, from a dispatch to a posted result.

The shape:

    run()
      _prepare()       directory, cgroup, budget, chmod, socket
      _start_judge()   exec the entry, put its pid in EV/judge/
      _serve()         the RPC loop, with the wall clock as select's timeout
      _settle()        reap the judge, snapshot the cgroup, decide
      _teardown()      remove the tree and the directory
      _report()        post the result, with backoff

The order of the last three is not negotiable and is explained where each one
is called, because each ordering constraint has bitten a real design already:

  - `_settle` before `_teardown`: two of the decision's inputs live in the
    cgroup and are gone once it is removed.
  - `_report` after `_teardown`: a claim that the evaluation ended must not
    arrive while it is still holding memory and slots.
  - `_report` inside a nested try: teardown does many fallible things, and
    none of them may prevent the server from being told.

**Player handles.** unisolate's `Handle` must be closed, and closing is what
returns the uid. Every handle is kept in this object and closed in teardown,
whether the judge asked for it or not. A handle that was never closed holds a
uid for the life of the sandbox.

**Threading.** One instance, one thread. `budget.release` is the only call
that crosses threads and it takes the lock itself. Nothing else here is
shared.
"""

from __future__ import annotations

import os
import shutil
import time

from . import config, handlers, judge_process, paths, rpc, validate, verdict


class Evaluation:
    """A single dispatch. Construct, then `run()` on its own thread."""

    def __init__(self, task: validate.Task, *, server, budget, log,
                 sandbox_root: str, tmp_root: str):
        self._task = task
        self._server = server
        self._budget = budget
        self._log = log
        self._sandbox_root = sandbox_root
        self._tmp_root = tmp_root

        self._ev: str | None = None             # cgroup path
        self._dir: str | None = None            # directory
        self._rpc: rpc.RpcServer | None = None
        self._judge: judge_process.JudgeProcess | None = None

        self._ops: handlers.Handlers | None = None
        self._deadline: float = 0.0
        self._dispatched_at: float | None = None  # unix time of dispatch

    # --- entry ------------------------------------------------------------

    def run(self) -> None:
        outcome = verdict.Outcome.failed(
            verdict.INTERNAL_ERROR, "the evaluation never reached a verdict")
        try:
            self._prepare()
            self._start_judge()

            result = self._serve()

            snapshot = self._settle(result)
            outcome = verdict.decide(
                wall_hit=result.wall_hit,
                exit_status=self._judge.exit_status,
                finished_outcome=result.outcome,
                snapshot=snapshot,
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
        """Create everything the evaluation needs, in dependency order.

        Sets the budget *before* the judge can allocate: memory.max on a
        cgroup that already holds a running process is a limit the process got
        to pass on its way in.

        `EV/judge/` exists because a cgroup with controllers delegated to its
        children cannot hold processes itself (EBUSY), and EV must delegate so
        its players get memory.max.
        """
        import unisolate
        from unisolate import cgroup

        token = os.path.basename(self._sandbox_root)

        self._dir = paths.eval_dir(self._task.key)
        self._ev = paths.eval_cgroup(self._sandbox_root, self._task.key)

        # A key is supposed to be unique per dispatch. If one is already in
        # use, the server generated a duplicate or re-sent an old one -- and
        # silently adopting the existing directory and cgroup would run two
        # evaluations under one budget. Checked explicitly because
        # `cgroup.create_group` is idempotent and would say nothing.
        if os.path.exists(self._dir) or os.path.isdir(self._ev):
            raise _Refused(
                verdict.KEY_DUPLICATE,
                f"key {self._task.key!r} is already in use on this host; "
                f"the server's key generation produced a duplicate")

        # 0700: the evaluation directory holds player source. The default
        # umask would make it 0755 and readable by anyone else on the box.
        os.makedirs(self._dir, mode=0o700)
        os.makedirs(os.path.join(self._dir, "logs"), mode=0o700, exist_ok=True)
        os.makedirs(os.path.join(self._dir, "tmp"), mode=0o700, exist_ok=True)

        self._write_files()

        cgroup.create_group(self._ev)

        # The budget, in three writes, all required. Without swap.max a child
        # can exceed memory.max by swapping and never trip the OOM killer;
        # without oom.group the kernel picks a victim and may poison a rating.
        cgroup.set_budget(self._ev, self._task.mem_mb)
        _write_text(paths.oom_group(self._ev), "1")

        os.makedirs(paths.judge_cgroup(self._ev), exist_ok=True)

        # The six operations need the cgroup path (spawn parents players
        # there) and the player limit, so they are built here rather than in
        # __init__.
        self._ops = handlers.Handlers(
            task=self._task, ev_cgroup=self._ev, log=self._log,
            evaluation=self._task.key)

        self._copy_rpc_client()

        socket_path = paths.socket_path(self._dir)
        self._rpc = rpc.RpcServer(socket_path)
        self._rpc.listen()

        self._deadline = _deadline_from(self._task, self._dispatched_at)
        if self._dispatched_at is None:
            self._log.warning(
                "no usable Date header; the wall clock for %s starts now "
                "instead of at dispatch, so a wall_killed result may arrive "
                "after the key expires", self._task.key)

        self._log.info("%s: prepared %s (%d MB, %d players max, %d ms wall)",
                       self._task.key, self._ev, self._task.mem_mb,
                       self._task.max_players, self._task.wall_ms)

    def _write_files(self) -> None:
        """Write the package. Every file 0644, then the entry 0755.

        `files` cannot express a mode, so the sandbox decides: sources are
        readable data, and exactly one file -- the entry -- is a program. The
        judge author supplies the shebang; an entry without one fails to exec
        and shows up as `judge_crashed` with the OS message in the detail.
        """
        assert self._dir is not None
        for name, content in self._task.files.items():
            path = os.path.join(self._dir, name)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(path, 0o644)

        entry = paths.entry_path(self._dir, self._task.entry)
        os.chmod(entry, 0o755)

    def _copy_rpc_client(self) -> None:
        """Put the judge's client library next to its entry point.

        The judge imports `rpc_client` and nothing else from this package --
        the package is not on its path, and should not be. Copying the single
        self-contained file is what makes the judge's world exactly its
        evaluation directory.

        `languages.py` is copied for the same reason and by the same rule: a
        judge that wants to run a C++ submission asks this module for the
        compile command instead of writing one itself. One copy, shipped by
        the sandbox, so every pack gets the same numbers.
        """
        assert self._dir is not None
        package = os.path.dirname(os.path.abspath(__file__))
        for module in ("rpc_client.py", "languages.py"):
            source = os.path.join(package, module)
            shutil.copyfile(source, os.path.join(self._dir, module))
            os.chmod(os.path.join(self._dir, module), 0o644)

    # --- the judge --------------------------------------------------------

    def _start_judge(self) -> None:
        """Exec the entry and put its pid where the budget is enforced.

        The pid goes into EV/judge/cgroup.procs, not EV/cgroup.procs: EV
        delegates controllers so its children get memory.max, and a cgroup
        that delegates cannot hold processes.
        """
        assert self._dir is not None and self._ev is not None

        env = judge_process.build_env(
            socket_path=paths.socket_path(self._dir),
            home=self._dir)

        self._judge = judge_process.JudgeProcess(cwd=self._dir, env=env)
        entry = paths.entry_path(self._dir, self._task.entry)
        try:
            pid = self._judge.start(entry)
        except judge_process.JudgeStartError as e:
            # Nothing was exec'd, so nothing has a verdict to give. Reported
            # as a crash because that is what the server's retry policy should
            # treat it as: the package could not run.
            raise _Refused(verdict.JUDGE_CRASHED, str(e)) from e

        try:
            _write_text(paths.judge_procs_file(self._ev), str(pid))
        except OSError as e:
            self._log.error("%s: could not place judge pid %d: %s",
                            self._key, pid, e)
            # Keep going: a judge outside the budget still runs, and its
            # result is still worth reporting. The budget simply does not
            # cover it, which the log line records.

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
            # A judge that is gone will never connect. Checked every tick
            # rather than only on EOF, because there is no EOF to wait for
            # until it has connected at least once.
            if self._judge_exited_early():
                result.reason = "judge exited before finishing"
                return result

            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                result.wall_hit = True
                result.reason = "wall clock"
                return result

            event = self._rpc.wait_readable(
                max(0.0, min(remaining, config.SELECT_TICK_S)))

            if event.kind == rpc.KIND_TICK:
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
        """Whether the judge process ended without the loop being told.

        `poll` is non-blocking, so this costs one waitpid per tick. Without it
        a crashed judge is indistinguishable from a silent one for as long as
        the wall clock allows.
        """
        return self._judge is not None and self._judge.poll() is not None



    # --- operations -------------------------------------------------------








    # --- settle -----------------------------------------------------------

    def _settle(self, result: "_ServeResult") -> verdict.Snapshot:
        """Reap the judge, then read the facts that teardown will destroy.

        Both orderings here matter and both have a reason:

          - The judge gets SIGKILL'd whether or not it finished. After
            `finish` it has nothing left to contribute, and a judge that
            loops forever after finishing would burn until teardown.
          - The snapshot is taken before teardown. `oom_group_kill` and the
            per-player peaks live in the cgroup, and `remove_tree` is what
            makes them unreadable.
        """
        assert self._judge is not None and self._ev is not None

        grace = (config.JUDGE_EXIT_GRACE_S if result.finished
                 else config.JUDGE_KILL_WAIT_S)
        self._judge.kill_then_reap(grace)

        return _read_snapshot(self._ev)

    # --- teardown ---------------------------------------------------------

    def _teardown(self) -> None:
        """Remove everything, whether or not it was created.

        `_prepare` can fail on its third line, so every step here has to
        tolerate its subject being absent. Teardown's job is to finish, not to
        report -- failures are the verdict's business and `_report`'s.
        """
        _quiet(self._ops.close_all)
        _quiet(self._close_rpc)
        _quiet(self._close_judge)
        _quiet(self._remove_cgroup)
        _quiet(self._remove_dir)


    def _close_rpc(self) -> None:
        if self._rpc is not None:
            self._rpc.close()
            self._rpc = None

    def _close_judge(self) -> None:
        if self._judge is not None:
            self._judge.close()

    def _remove_cgroup(self) -> None:
        """Kill anything still in the tree, then remove it.

        A second kill even though the judge was reaped: a player may have
        escaped into the host's pid table after its handle closed, and the
        evaluation's cgroup kill is the one write that covers the whole tree.
        """
        if self._ev is None:
            return
        from unisolate import cgroup
        ok = cgroup.remove_tree(self._ev)
        if not ok and os.path.isdir(self._ev):
            self._log.warning("%s: cgroup %s could not be removed", self._key, self._ev)

    def _remove_dir(self) -> None:
        if self._dir is None:
            return
        shutil.rmtree(self._dir, ignore_errors=True)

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


class _Reply(Exception):
    """An application-level refusal that becomes an error reply."""

    def __init__(self, kind: str, message: str, reason: str = ""):
        self.kind = kind
        self.message = message
        self.reason = reason
        super().__init__(message)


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

    `dispatched_at` is a unix timestamp already parsed from the response's
    `Date` header by `server.py` -- one place converts, and this is not it.
    Second granularity is what `Date` offers, which is plenty against a wall
    clock measured in tens of seconds.

    A missing timestamp degrades to counting from now: the old, slightly
    generous behaviour. The caller logs it, because it means a wall-killed
    result may miss its window.
    """
    window = task.wall_ms / 1000.0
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


def _read_snapshot(ev_cgroup: str) -> verdict.Snapshot:
    """Read the two facts that disappear with the cgroup.

    `oom_group_kill` from the evaluation's own memory.events, and each
    player's peak from its leaf. Leaves are found by walking, because
    unisolate names them `child-<pid>-<n>` and the sandbox deliberately does
    not track those names.

    A leaf's name is not the player's name -- unisolate does not know about
    player names. The peak is still attributable, because the walk yields each
    leaf separately and the judge's own `wait` results give per-player peaks;
    this snapshot is the fallback for the case where the judge is dead and
    nobody else can report.
    """
    oom_group_kill = 0
    try:
        with open(paths.memory_events(ev_cgroup)) as f:
            for line in f:
                key, _, value = line.partition(" ")
                if key == "oom_group_kill":
                    oom_group_kill = int(value)
    except (OSError, ValueError):
        pass

    peaks: dict[str, int] = {}
    for leaf in _walk_leaves(ev_cgroup):
        try:
            with open(paths.memory_peak(leaf)) as f:
                peaks[os.path.basename(leaf)] = int(f.read().strip()) // 1024
        except (OSError, ValueError):
            continue

    return verdict.Snapshot(oom_group_kill=oom_group_kill, peaks_kb=peaks)


def _walk_leaves(root: str) -> list[str]:
    found = []
    for directory, subdirs, _files in os.walk(root):
        for name in subdirs:
            if name.startswith("child-"):
                found.append(os.path.join(directory, name))
    return found


def _write_text(path: str, value: str) -> None:
    with open(path, "w") as f:
        f.write(value)






def _quiet(fn) -> None:
    """Run a teardown step, swallowing anything it raises.

    Every caller is in `_teardown`, where an exception would prevent the steps
    after it -- and the report after them -- from running. A cleanup that
    stops halfway is worse than one that skips a step loudly.
    """
    try:
        fn()
    except Exception:                           # noqa: BLE001
        pass