"""The seven things a judge can ask for, and how each one is answered.

The vocabulary is unchanged (`协议设计.md` §7): `spawn`, `write`, `read_line`,
`wait`, `kill`, `close_stdin`, `finish`. What `spawn` *means* changed
(`docs/契约-work载荷与judge接口.md` §2): it takes a side's name and nothing
else, and the driver decides the source, the language, the command and the
limits from the `/work` payload.

That is the whole point of the new interface. A pack used to write

    files = {**lang.files(source), **resource_files}
    box.spawn(name=side, files=files, command=lang.command(),
              limits=lang.limits(LIMITS))

and now writes `box.spawn(side)`. Five lines to one, and every number that
used to be duplicated per pack lives in one place -- the payload the server
sent.

**`files` and `command` are refused, not ignored** (§2.3). A pack that has not
been updated must fail at its first spawn, loudly, rather than run half a game
against a player whose code went nowhere.

**Compiling is a separate stage, and its failures are exceptions.**
`compile_in_box` → `reset_box` → `run_in_box`, three calls in that order, and
a failure in the first raises `CompileFailed` rather than producing a player.
isolate cannot distinguish a compiler failure from a program failure (§4.6 of
`调研`), so the *sequence* is what makes them distinct: the compile `--run`
belongs to the compiler, and the artifact's existence is the second check
(§3.4 of `最终架构`). A build that fails is a violation, not a loss --
`CompileFailed` carries the side and the compiler's message so a pack can say
something specific, and the driver records the same outcome if the pack does
not catch it (`verdict.py`).

The contract is uniform. A handler takes the request dict and returns
`(body, stop)`:

    body   merged into {"id": ..., "ok": true}
    stop   whether this request ends the evaluation

and it reports failure by raising `Reply`, which `dispatch` turns into the
error envelope. Nothing here sends anything: only `dispatch` writes to the
socket, so there is one place where a reply is formed.
"""

from __future__ import annotations

import os
import subprocess

from . import (config, isolate_runner, languages, player as player_mod,
               rpc_client, validate, verdict)


class Reply(Exception):
    """An application-level refusal, to be sent as an error reply.

    Not an error in the sandbox: every one of these means the judge asked for
    something it cannot have, and the judge can read the answer and adapt.
    """

    def __init__(self, kind: str, message: str, reason: str = ""):
        self.kind = kind
        self.message = message
        self.reason = reason
        super().__init__(message)


def dispatch(handlers: dict, event, *, log=None,
             evaluation: str = "") -> tuple[dict, bool]:
    """Handle one request. Returns (reply, whether to stop the loop).

    Every handler is wrapped so that any application-level failure turns into
    an error reply. A judge that sends nonsense keeps its connection and is
    told what was wrong -- it can fix itself or give up, but the sandbox does
    not punish the evaluation for it (S63).

    A request that failed to parse arrives here as an `_error` field, because
    `rpc.py` cannot know the reply format and this function can.
    """
    request = event.request or {}

    if "_error" in request:
        return _err(event.id, rpc_client.ERR_PROTOCOL_ERROR, request["_error"]), False

    op = request.get("op")
    handler = handlers.get(op)
    if handler is None:
        return (_err(event.id, rpc_client.ERR_PROTOCOL_ERROR,
                     f"unknown op {op!r}"), False)

    try:
        body, stop = handler(request)
    except Reply as refusal:
        return _err(event.id, refusal.kind, refusal.message, refusal.reason), False
    except Exception as e:                      # noqa: BLE001
        if log is not None:
            log.error("%s: %s raised %r", evaluation, op, e)
        return _err(event.id, rpc_client.ERR_BAD_REQUEST, _describe(e)), False

    return {"id": event.id, "ok": True, **body}, stop


def _err(request_id, kind: str, message: str, reason: str = "") -> dict:
    error = {"kind": kind, "message": message}
    if reason:
        error["reason"] = reason
    return {"id": request_id, "ok": False, "error": error}


def _describe(exc: BaseException) -> str:
    """A one-line description, for a JSON detail field."""
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= 400 else text[:397] + "..."


def _line_too_long(max_bytes: int) -> Reply:
    """The refusal both over-limit paths raise.

    One wording, two call sites. `rpc_client._violation_kind` recovers
    `line_too_long` from this message by substring, so the text is part of the
    contract -- a judge's `except Violation` branches on the kind, not this
    string -- not something to reword when the code moves.
    """
    return Reply(rpc_client.ERR_PROTOCOL_ERROR,
                 f"line exceeds {max_bytes} bytes (line_too_long)")


class Handlers:
    """Binds the seven operations to one evaluation's state.

    Owns `_handles` -- the running players, by name -- and `_pending`, the
    unread bytes for any player mid-line. Both are per-evaluation state that
    only these operations touch; keeping them here rather than on `Evaluation`
    means the lifecycle code does not have to know they exist.
    """

    def __init__(self, *, task: validate.Task, pool, ev_root: str, log,
                 evaluation: str):
        self._task = task
        self._pool = pool
        self._ev_root = ev_root
        self._log = log
        self._name = evaluation

        self._handles: dict[str, player_mod.PlayerRun] = {}
        self._pending: dict[str, bytearray] = {}
        self._finished: dict | None = None

        #: Sides that already failed to compile. A second spawn of the same
        #: side is refused with the same answer instead of paying for another
        #: compile -- a judge that retries in a loop is a real shape (it
        #: caught a dead player and asked for a new one).
        self._compile_failed: dict[str, isolate_runner.CompileFailed] = {}

        #: Which side is on which box, so teardown can release them all --
        #: including a side whose spawn failed after the box was acquired.
        self._boxes: dict[str, int] = {}

    # --- accessors used by the lifecycle ----------------------------------

    @property
    def finished(self) -> dict | None:
        """The outcome passed to `finish`, or None if it never came."""
        return self._finished

    @property
    def handles(self) -> dict[str, player_mod.PlayerRun]:
        return self._handles

    def table(self) -> dict:
        return {
            rpc_client.OP_SPAWN: self.spawn,
            rpc_client.OP_WRITE: self.write,
            rpc_client.OP_READ_LINE: self.read_line,
            rpc_client.OP_WAIT: self.wait,
            rpc_client.OP_KILL: self.kill,
            rpc_client.OP_CLOSE_STDIN: self.close_stdin,
            rpc_client.OP_FINISH: self.finish,
        }

    def close_all(self) -> None:
        """Close every handle and give every box back.

        Called from teardown whether the judge asked for it or not. Closing is
        what ends a wrapper the judge forgot about, and releasing the box is
        what stops a leaked id becoming a leaked cgroup.
        """
        for name, handle in list(self._handles.items()):
            try:
                handle.close()
            except Exception as e:              # noqa: BLE001
                self._log.warning("%s: closing %s failed: %r", self._name, name, e)
            self._handles.pop(name, None)
        self._pending.clear()

        for name, box_id in list(self._boxes.items()):
            try:
                if not self._pool.release(box_id):
                    self._log.warning("%s: box %d for %s could not be cleaned",
                                      self._name, box_id, name)
            except Exception as e:              # noqa: BLE001
                self._log.warning("%s: releasing box %d failed: %r",
                                  self._name, box_id, e)
            self._boxes.pop(name, None)

    def release_box(self, name: str) -> None:
        """Give one side's box back early. Idempotent."""
        box_id = self._boxes.pop(name, None)
        if box_id is not None:
            self._pool.release(box_id)

    def compile_failure_outcome(self) -> dict | None:
        """The outcome §2.2 requires when a judge dies without calling finish.

        A judge that does not catch `CompileFailed` dies with a traceback and
        never reaches `finish`. The evaluation's result must still be correct:
        the side that does not build loses. So the driver produces the outcome
        itself, in the pack's own vocabulary.

        Returns None when nothing failed to compile -- then the crash is a
        genuine `judge_crashed` and `verdict` decides.
        """
        for side, failure in self._compile_failed.items():
            return {
                "result": f"{side}_violation",
                "reason": "compile_failed",
                "compileFailed": {side: failure.stderr[:2000]},
            }
        return None

    # --- the operations ---------------------------------------------------

    def spawn(self, request: dict) -> tuple[dict, bool]:
        """Start a player: compile, reset, run. Three calls, in that order.

        The refusal of `files`/`command` comes before anything else. A judge
        that still passes them is running the old interface, and the useful
        answer is "this driver does not take those" -- not a player that
        silently runs the payload's source while the judge thinks it is
        running the one it sent.
        """
        side = request.get("name", request.get("player"))
        if not validate.side_ok(side):
            raise Reply(
                rpc_client.ERR_BAD_REQUEST,
                f"player name {side!r} is not a side in this dispatch "
                f"({', '.join(sorted(self._task.players))}); spawn(name) takes "
                f"the server's side name")
        if side in self._handles:
            raise Reply(rpc_client.ERR_BAD_REQUEST, f"player {side!r} already exists")
        if len(self._handles) >= self._task.max_players:
            raise Reply(rpc_client.ERR_SPAWN_FAILED,
                        f"this evaluation allows {self._task.max_players} "
                        f"players and all are in use",
                        reason=rpc_client.REASON_TOO_MANY_PLAYERS)

        for legacy in ("files", "command", "limits"):
            if legacy in request:
                raise Reply(
                    rpc_client.ERR_BAD_REQUEST,
                    f"spawn no longer takes {legacy!r} (契约 §2.3): the driver "
                    f"decides the source, the command and the limits from the "
                    f"/work payload. Call spawn({side!r}).",
                    reason=rpc_client.REASON_LEGACY_SPAWN)

        if side in self._compile_failed:
            raise self._compile_failed[side]

        spec = self._task.players[side]
        box_id = self._pool.acquire()
        self._boxes[side] = box_id
        ev_dir = self._player_dir(side)

        try:
            self._write_player_dir(side, spec, ev_dir)
            isolate_runner.compile_in_box(
                box_id=box_id, ev_dir=ev_dir, language=spec.language,
                timeout_ms=config.COMPILE_TIMEOUT_MS)
        except isolate_runner.CompileFailed as e:
            # Invariant 1: a failed compile left nothing in ev_dir, so the box
            # holds nothing worth keeping. Release it now rather than at
            # teardown -- a judge that spawns the other side has no reason to
            # pay for this one's box.
            self._pool.release(box_id)
            self._boxes.pop(side, None)
            self._compile_failed[side] = e
            self._log.info("%s: %s failed to compile: %s", self._name, side, e.reason)
            # The distinct kind is what lets `rpc_client.spawn` raise
            # `CompileFailed` rather than a generic `SandboxError`; a judge
            # that catches one must not have to match on a message.
            raise Reply(rpc_client.ERR_COMPILE_FAILED,
                        e.stderr or e.reason, reason=e.reason) from e
        except isolate_runner.IsolateError as e:
            self._pool.release(box_id, broken=True)
            self._boxes.pop(side, None)
            raise Reply(rpc_client.ERR_SPAWN_FAILED, str(e),
                        reason=rpc_client.REASON_SETUP_FAILED) from e
        except OSError as e:
            self._pool.release(box_id)
            self._boxes.pop(side, None)
            raise Reply(rpc_client.ERR_SPAWN_FAILED, str(e),
                        reason=rpc_client.REASON_SETUP_FAILED) from e

        try:
            isolate_runner.reset_box(box_id=box_id)
        except isolate_runner.IsolateError as e:
            self._pool.release(box_id, broken=True)
            self._boxes.pop(side, None)
            raise Reply(rpc_client.ERR_SPAWN_FAILED, str(e),
                        reason=rpc_client.REASON_SETUP_FAILED) from e

        meta_path = os.path.join(ev_dir, "meta.txt")
        try:
            os.unlink(meta_path)
        except OSError:
            pass

        lang = languages.for_language(spec.language)
        try:
            proc = isolate_runner.run_in_box(
                box_id=box_id,
                ev_dir=ev_dir,
                argv=lang.run(),
                limits={
                    "cpuMs": self._task.cpu_ms,
                    "wallMs": self._task.wall_ms,
                    "playerMemMb": self._task.player_mem_mb,
                    "procLimit": self._task.proc_limit,
                },
                meta_path=meta_path,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except isolate_runner.IsolateError as e:
            self._pool.release(box_id, broken=True)
            self._boxes.pop(side, None)
            raise Reply(rpc_client.ERR_SPAWN_FAILED, str(e),
                        reason=rpc_client.REASON_SETUP_FAILED) from e

        self._handles[side] = player_mod.PlayerRun(
            side=side, box_id=box_id, ev_dir=ev_dir, meta_path=meta_path,
            proc=proc)
        self._log.debug("%s: spawned %s on box %d", self._name, side, box_id)
        return {"player": side}, False

    def write(self, request: dict) -> tuple[dict, bool]:
        handle, name = self._handle(request)
        data = request.get("data")
        if not isinstance(data, str):
            raise Reply(rpc_client.ERR_BAD_REQUEST, "data must be a string")
        try:
            handle.write(data.encode("utf-8"))
        except player_mod.ChildGone as e:
            raise Reply(rpc_client.ERR_CHILD_GONE,
                        f"{name} is no longer reading") from e
        return {}, False

    def read_line(self, request: dict) -> tuple[dict, bool]:
        """Read one line, bounded by the caller's maxBytes.

        The bound is enforced here rather than in the client, so a judge that
        brings its own client cannot bypass it (S62). Accumulation stops the
        moment the limit is passed, not after the line is finished: encoding a
        finished line costs up to six times its size, and paying that before
        discovering it is too long is the wrong order. The byte count is
        tested before the line is sliced out, so an over-long line costs no
        copy either -- the peak stays at `maxBytes` plus the one chunk that
        crossed it.

        Four outcomes, all ordinary:

          a complete line       -> {"line": ..., "eof": false}
          end of stream, empty  -> {"line": "", "eof": true}
          too long              -> protocol_error
          bad UTF-8 / truncated -> protocol_error, naming which

        A line ends at the LF, and only the LF. A carriage return before it
        is part of the line -- `"ab\\r\\n"` comes back as `"ab\\r"` -- and so
        counts toward `maxBytes`. The protocol does not define CRLF, so this
        is an implementation choice, not a rule taken from `协议设计.md`.

        A `line_too_long` empties everything buffered for that player, on
        both paths -- the line already carrying an LF and the one cut off at
        the limit. `Violation` does not end the evaluation and a judge may
        keep reading (Judge怎么写 §5.2), so the two paths must leave the same
        buffer state. The limit path has no choice: there is no LF to
        resynchronise to, and keeping the bytes would only re-raise on the
        next call. The LF path clears the same way so the states match. Bytes
        the player has not produced yet are not read here, so a later
        `read_line` gets whatever comes next -- on the limit path that
        includes the rest of the over-long line still sitting in the pipe.
        """
        handle, name = self._handle(request)
        max_bytes = request.get("maxBytes")
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 1:
            raise Reply(rpc_client.ERR_BAD_REQUEST,
                        "maxBytes is required and must be a positive integer; "
                        "there is no unlimited read")

        pending = self._pending.setdefault(name, bytearray())
        while True:
            newline = pending.find(b"\n")
            if newline >= 0:
                if newline > max_bytes:
                    del pending[:]
                    raise _line_too_long(max_bytes)
                raw = bytes(pending[:newline])
                del pending[:newline + 1]
                return self._decode_line(name, raw), False

            if len(pending) > max_bytes:
                del pending[:]
                raise _line_too_long(max_bytes)

            try:
                chunk, eof = handle.read(max_bytes + 1)
            except player_mod.ChildGone:
                chunk, eof = b"", True

            if eof:
                if not pending:
                    return {"line": "", "eof": True}, False
                del pending[:]
                raise Reply(rpc_client.ERR_PROTOCOL_ERROR,
                            f"{name} ended mid-line without a newline "
                            f"(truncated_line)")
            pending.extend(chunk)

    def wait(self, request: dict) -> tuple[dict, bool]:
        handle, name = self._handle(request)
        observed = handle.wait()
        return observed, False

    def kill(self, request: dict) -> tuple[dict, bool]:
        handle, _ = self._handle(request)
        try:
            handle.kill()
        except Exception:                       # noqa: BLE001
            pass                                # killing a dead player is fine
        return {}, False

    def close_stdin(self, request: dict) -> tuple[dict, bool]:
        """Tell the player there is no more input.

        The one thing a batch-style program needs that `write` cannot express: an
        AHC submission reads stdin to end-of-stream and then prints its answer.
        Without this the judge has no way to say "that was all", and the player
        blocks until the wall clock kills it -- which reads as a timeout, not as
        a program that was never told to stop waiting.

        Safe on a player that has already ended, and safe to call twice:
        `PlayerRun.close_stdin` is both, because `wait()` calls it on every path.
        """
        handle, _ = self._handle(request)
        handle.close_stdin()
        return {}, False

    def finish(self, request: dict) -> tuple[dict, bool]:
        """Take the verdict and end the loop.

        Checked for shape and size only. What it means is the game's business
        (S2, S51); that it is JSON and under 1 MB is the sandbox's, because an
        unsized verdict could be a gigabyte arriving over a socket.

        **A side that failed to compile is recorded here too** (§2.2 of the
        contract). A judge that does not catch `CompileFailed` still produces
        a correct loss, because the driver puts `a_violation` /
        `compile_failed` into the outcome before the verdict is taken. A judge
        that does catch it gets to write its own wording, and the driver
        leaves its outcome alone.
        """
        outcome = request.get("outcome")
        problem = verdict.check_outcome(outcome, config.MAX_OUTCOME_BYTES)
        if problem:
            raise Reply(verdict.BAD_OUTCOME, problem)

        if self._compile_failed:
            outcome = _with_compile_failures(outcome, self._compile_failed)

        self._finished = outcome
        self._log.info("%s: judge finished", self._name)
        return {}, True

    # --- helpers ----------------------------------------------------------

    def _handle(self, request: dict):
        """The handle for a request's player, or a clean refusal."""
        name = request.get("player")
        handle = self._handles.get(name)
        if handle is None:
            raise Reply(rpc_client.ERR_BAD_REQUEST, f"no player named {name!r}")
        return handle, name

    def _decode_line(self, name: str, raw: bytes) -> dict:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            raise Reply(rpc_client.ERR_PROTOCOL_ERROR,
                        f"{name} emitted invalid UTF-8 (bad_utf8): {e}") from e
        return {"line": text, "eof": False}

    def _player_dir(self, side: str) -> str:
        return os.path.join(self._ev_root, side)

    def _write_player_dir(self, side: str, spec: validate.Player, path: str) -> None:
        """Put everything a player may see into its directory.

        `0777`: the writer is the box uid (1000xx), not the driver's user, so
        a directory owned by the driver at 0755 cannot receive the artifact
        (measured, `最终架构` §一.1). The directory is inside the evaluation
        tree, which is 0700, so 0777 here is not reachable from outside.

        `modelRef` is a `cp`, not a read-into-memory-then-write: the file is up
        to 64 MiB and on the same machine (`最终架构` §3.5). Copying it into
        the player's directory is what makes it visible under a stable name,
        `model.bin`, which is the name a pack's statement promises.
        """
        os.makedirs(path, mode=0o777, exist_ok=True)
        os.chmod(path, 0o777)

        lang = languages.for_language(spec.language)
        _write_file(os.path.join(path, lang.source_name), spec.source, 0o644)

        for name, content in self._task.resource_files().items():
            if name in spec.resources:
                _write_file(os.path.join(path, name), content, 0o644)

        if spec.model_ref is not None:
            _copy_model(spec.model_ref, os.path.join(path, "model.bin"))


def _with_compile_failures(outcome: dict, failures: dict) -> dict:
    """Fold `compile_failed` into a judge's outcome, contract §2.2.

    The judge did not catch the exception, so it produced *some* verdict
    anyway -- and the only correct one is that the side which does not build
    loses. Written as the pack's own vocabulary (`a_violation`), because that
    is what the platform's verdict table has a row for, with
    `reason: compile_failed` naming the actual cause.

    If the judge's own outcome already names one of these sides, it is kept:
    the judge saw something and said so, and two explanations would be worse
    than one.
    """
    for side, failure in failures.items():
        result = outcome.get("result")
        if isinstance(result, str) and result.startswith(f"{side}_"):
            continue
        merged = dict(outcome)
        merged["result"] = f"{side}_violation"
        merged["reason"] = "compile_failed"
        merged["compileFailed"] = {side: failure.stderr[:2000]}
        return merged
    return outcome


def _write_file(path: str, content: str, mode: int) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(path, mode)


def _copy_model(source: str, dest: str) -> None:
    import shutil
    try:
        shutil.copyfile(source, dest)
        os.chmod(dest, 0o644)
    except OSError as e:
        raise RuntimeError(f"cannot copy model {source} into the player directory: {e}") from e


__all__ = ["Handlers", "Reply", "dispatch"]