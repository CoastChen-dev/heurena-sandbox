"""The six things a judge can ask for, and how each one is answered.

Split out of `evaluation.py` because it is a different kind of code. The
evaluation owns a lifecycle -- create, serve, settle, tear down -- and is
mostly about ordering and cleanup. These handlers own a *vocabulary*: what
`spawn` means, what a player name may look like, when a read is a violation.
Reading them together is how you check the implementation against
`协议设计.md` §7.

The contract is uniform. A handler takes the request dict and returns
`(body, stop)`:

    body   merged into {"id": ..., "ok": true}
    stop   whether this request ends the evaluation

and it reports failure by raising `Reply`, which `dispatch` turns into the
error envelope. Nothing here sends anything: only `dispatch` writes to the
socket, so there is one place where a reply is formed.
"""

from __future__ import annotations

from . import config, rpc, rpc_client, validate, verdict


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


def dispatch(handlers: dict, event: rpc.Event, *, log=None,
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


class Handlers:
    """Binds the six operations to one evaluation's state.

    Owns `_handles` -- the unisolate handles, by player name -- and `_pending`,
    the unread bytes for any player mid-line. Both are per-evaluation state
    that only these operations touch; keeping them here rather than on
    `Evaluation` means the lifecycle code does not have to know they exist.
    """

    def __init__(self, *, task, ev_cgroup: str, log, evaluation: str):
        self._task = task
        self._ev = ev_cgroup
        self._log = log
        self._name = evaluation

        self._handles: dict[str, object] = {}
        self._pending: dict[str, bytearray] = {}
        self._finished: dict | None = None

    # --- accessors used by the lifecycle ----------------------------------

    @property
    def finished(self) -> dict | None:
        """The outcome passed to `finish`, or None if it never came."""
        return self._finished

    @property
    def handles(self) -> dict[str, object]:
        return self._handles

    def table(self) -> dict:
        return {
            rpc_client.OP_SPAWN: self.spawn,
            rpc_client.OP_WRITE: self.write,
            rpc_client.OP_READ_LINE: self.read_line,
            rpc_client.OP_WAIT: self.wait,
            rpc_client.OP_KILL: self.kill,
            rpc_client.OP_FINISH: self.finish,
        }

    def close_all(self) -> None:
        """Close every handle. This is what returns the uids.

        Called from teardown whether the judge asked for it or not: a handle
        that was never closed holds a uid for the life of the sandbox.
        """
        for name, handle in list(self._handles.items()):
            try:
                handle.close()
            except Exception as e:              # noqa: BLE001
                self._log.warning("%s: closing %s failed: %r", self._name, name, e)
            self._handles.pop(name, None)
        self._pending.clear()

    # --- the operations ---------------------------------------------------

    def spawn(self, request: dict) -> tuple[dict, bool]:
        """Start a player.

        Three checks beyond unisolate's: the count against `maxPlayers`, the
        name's shape, and the four required limits. The count is checked
        before the spawn attempt, so a judge that loops does not occupy uids
        it will not use.
        """
        from unisolate import SpawnError, spawn

        name = request.get("name")
        if not validate.player_name_ok(name):
            raise Reply(rpc_client.ERR_BAD_REQUEST,
                        f"player name {name!r} must match {config.PLAYER_NAME_RE}")
        if name in self._handles:
            raise Reply(rpc_client.ERR_BAD_REQUEST, f"player {name!r} already exists")
        if len(self._handles) >= self._task.max_players:
            raise Reply(rpc_client.ERR_SPAWN_FAILED,
                        f"this evaluation allows {self._task.max_players} "
                        f"players and all are in use",
                        reason=rpc_client.REASON_TOO_MANY_PLAYERS)

        files = request.get("files")
        command = request.get("command")
        limits = request.get("limits")
        if not isinstance(files, dict) or not isinstance(command, list) or not command:
            raise Reply(rpc_client.ERR_BAD_REQUEST, "files/command missing or malformed")

        missing = [k for k in rpc_client.REQUIRED_LIMITS
                   if not isinstance(limits, dict) or k not in limits]
        if missing:
            raise Reply(
                rpc_client.ERR_BAD_REQUEST,
                f"limits missing {', '.join(missing)}; all four are required "
                f"-- an unset limit would mean unlimited, and a player without "
                f"procLimit can occupy the host's pid table")

        try:
            handle = spawn(
                files=files,
                command=command,
                limits={k: limits[k] for k in rpc_client.REQUIRED_LIMITS},
                cgroup_parent=self._ev)
        except SpawnError as e:
            raise Reply(rpc_client.ERR_SPAWN_FAILED, str(e), reason=e.reason) from e
        except ValueError as e:
            raise Reply(rpc_client.ERR_BAD_REQUEST, str(e)) from e

        self._handles[name] = handle
        self._log.debug("%s: spawned %s", self._name, name)
        return {"player": name}, False

    def write(self, request: dict) -> tuple[dict, bool]:
        from unisolate import ChildGone

        handle, name = self._handle(request)
        data = request.get("data")
        if not isinstance(data, str):
            raise Reply(rpc_client.ERR_BAD_REQUEST, "data must be a string")
        try:
            handle.write(data.encode("utf-8"))
        except ChildGone as e:
            raise Reply(rpc_client.ERR_CHILD_GONE,
                        f"{name} is no longer reading") from e
        return {}, False

    def read_line(self, request: dict) -> tuple[dict, bool]:
        """Read one line, bounded by the caller's maxBytes.

        The bound is enforced here rather than in the client, so a judge that
        brings its own client cannot bypass it (S62). Accumulation stops the
        moment the limit is passed, not after the line is finished: encoding a
        finished line costs up to six times its size, and paying that before
        discovering it is too long is the wrong order.

        Four outcomes, all ordinary:

          a complete line       -> {"line": ..., "eof": false}
          end of stream, empty  -> {"line": "", "eof": true}
          too long              -> protocol_error
          bad UTF-8 / truncated -> protocol_error, naming which
        """
        from unisolate import ChildGone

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
                raw = bytes(pending[:newline])
                del pending[:newline + 1]
                return self._decode_line(name, raw), False

            if len(pending) > max_bytes:
                del pending[:]
                raise Reply(rpc_client.ERR_PROTOCOL_ERROR,
                            f"line exceeds {max_bytes} bytes (line_too_long)")

            try:
                chunk = handle.read(max_bytes + 1)
            except ChildGone:
                chunk = None

            if chunk is None or (not chunk.data and chunk.eof):
                if not pending:
                    return {"line": "", "eof": True}, False
                del pending[:]
                raise Reply(rpc_client.ERR_PROTOCOL_ERROR,
                            f"{name} ended mid-line without a newline "
                            f"(truncated_line)")
            pending.extend(chunk.data)

    def wait(self, request: dict) -> tuple[dict, bool]:
        from unisolate import ChildGone

        handle, name = self._handle(request)
        try:
            facts = handle.wait()
        except ChildGone as e:
            raise Reply(rpc_client.ERR_CHILD_GONE,
                        f"{name} was already reaped") from e
        except RuntimeError as e:
            # unisolate's supervisor reported that it could not determine the
            # child's fate. Not a judge mistake and not a player verdict.
            raise Reply(rpc_client.ERR_PROTOCOL_ERROR, str(e)) from e

        return {
            "status": facts.status.value,
            "wallMs": facts.wall_ms,
            "cpuMs": facts.cpu_ms,
            "memPeakKb": facts.mem_peak_kb,
            "exitCode": facts.exit_code,
            "signal": facts.signal,
            "stderrTail": facts.stderr_tail.decode("utf-8", errors="replace"),
            "reason": facts.reason,
        }, False

    def kill(self, request: dict) -> tuple[dict, bool]:
        handle, _ = self._handle(request)
        try:
            handle.kill()
        except Exception:                       # noqa: BLE001
            pass                                # killing a dead player is fine
        return {}, False

    def finish(self, request: dict) -> tuple[dict, bool]:
        """Take the verdict and end the loop.

        Checked for shape and size only. What it means is the game's business
        (S2, S51); that it is JSON and under 1 MB is the sandbox's, because an
        unsized verdict could be a gigabyte arriving over a socket.
        """
        outcome = request.get("outcome")
        problem = verdict.check_outcome(outcome, config.MAX_OUTCOME_BYTES)
        if problem:
            raise Reply(verdict.BAD_OUTCOME, problem)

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