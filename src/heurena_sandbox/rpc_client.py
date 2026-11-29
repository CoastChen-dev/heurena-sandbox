"""The judge's client library, and the definition of the protocol.

This file is copied into the evaluation directory next to `judge.py`, and the
judge does `import rpc_client`. It must therefore **import nothing from the
package** -- when it runs, the package is not on `sys.path`.

Because it is copied out and is the judge's only view of the protocol, it is
also where the protocol constants live. `rpc.py` imports them from here. That
looks backwards until you notice which file is the definition: this one. The
server is its first consumer, not the other way round. One copy of every op
name, and no way for the two sides to drift.

The judge's whole interface is `Sandbox` and `Player` below. The rules it
encodes:

  - a player is named by the judge, not numbered by the sandbox
  - `read_line` is the only way to read, and `max_bytes` is required (S76)
  - anything a player does that breaks the line protocol raises `Violation`
  - `finish` settles the result; the sandbox cleans up after that
"""

from __future__ import annotations

import json
import os
import socket

# --- protocol constants ----------------------------------------------------
#
# Everything the two sides have to agree on, in one place. rpc.py imports
# these; the judge sees them only if it looks.

#: The socket path is handed to the judge in this environment variable.
ENV_SOCKET = "HEURENA_SOCKET"

# Request operations.
OP_SPAWN = "spawn"
OP_WRITE = "write"
OP_READ_LINE = "read_line"
OP_WAIT = "wait"
OP_KILL = "kill"
OP_CLOSE_STDIN = "close_stdin"
OP_FINISH = "finish"

ALL_OPS = (OP_SPAWN, OP_WRITE, OP_READ_LINE, OP_WAIT, OP_KILL,
           OP_CLOSE_STDIN, OP_FINISH)

#: Error kinds the sandbox can report. Closed set: the judge branches on these.
ERR_BAD_REQUEST = "bad_request"
ERR_SPAWN_FAILED = "spawn_failed"
ERR_COMPILE_FAILED = "compile_failed"
ERR_CHILD_GONE = "child_gone"
ERR_PROTOCOL_ERROR = "protocol_error"

#: `Violation.kind` values. These describe what the *player* did, and the judge
#: decides what that is worth; the sandbox has no opinion (S2).
VIOLATION_LINE_TOO_LONG = "line_too_long"
VIOLATION_BAD_UTF8 = "bad_utf8"
VIOLATION_TRUNCATED_LINE = "truncated_line"
VIOLATION_CHILD_GONE = "child_gone"

#: Reasons a spawn can fail, beyond the four kinds. `too_many_players` is ours;
#: `legacy_spawn` means the judge passed `files`/`command`/`limits`, which the
#: new interface does not take (契约 §2.3).
REASON_TOO_MANY_PLAYERS = "too_many_players"
REASON_LEGACY_SPAWN = "legacy_spawn"
REASON_SETUP_FAILED = "setup_failed"
REASON_NO_BOX = "no_box"


class CompileFailed(Exception):
    """The submission does not build. A rule violation, not a loss.

    Raised by `Sandbox.spawn`. `side` is the player it belongs to; `stderr` is
    the compiler's message, with the sandbox's own paths taken out so it can
    be shown to a person.

    **Catching it is optional.** A pack that lets it escape still gets a
    correct result: the driver writes `{side}_violation` /
    `compile_failed` into the outcome before the verdict is taken. Catching it
    buys the pack its own wording.
    """

    def __init__(self, side: str, stderr: str = "", reason: str = ""):
        self.side = side
        self.stderr = stderr
        self.reason = reason
        detail = reason or "compilation failed"
        super().__init__(f"{side}: {detail}" + (f"\n{stderr}" if stderr else ""))


# --- errors the judge sees -------------------------------------------------


class Violation(Exception):
    """The player broke the line protocol.

    Not an error in the judge's own code -- the judge was talking to a player
    that misbehaved. It carries `player` so a judge with two players can say
    which one, which is the whole reason it is a distinct exception rather
    than a generic protocol error.
    """

    def __init__(self, player: str, kind: str, message: str = ""):
        self.player = player
        self.kind = kind
        self.message = message
        super().__init__(f"{player}: {kind}" + (f" ({message})" if message else ""))


class SandboxError(Exception):
    """The sandbox refused or could not carry out a request.

    `kind` is one of the ERR_* constants. Unlike Violation this is about the
    channel or the machine, not about a player's behaviour.
    """

    def __init__(self, kind: str, message: str = "", reason: str = ""):
        self.kind = kind
        self.message = message
        self.reason = reason        # only for spawn_failed
        detail = message or reason
        super().__init__(f"{kind}: {detail}" if detail else kind)


# --- the client ------------------------------------------------------------


class Sandbox:
    """The judge's connection to the sandbox.

    One instance, one evaluation. Usable as a context manager; leaving the
    block just closes the socket, which the sandbox reads as "the judge is
    done talking" -- it does not replace `finish`.
    """

    def __init__(self, socket_path: str | None = None, timeout: float | None = None):
        path = socket_path or os.environ.get(ENV_SOCKET)
        if not path:
            raise SandboxError(
                ERR_PROTOCOL_ERROR,
                f"no socket path: pass one or set {ENV_SOCKET}")
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if timeout is not None:
            self._sock.settimeout(timeout)
        self._sock.connect(path)
        self._rfile = self._sock.makefile("rb")
        self._next_id = 0
        self._players: dict[str, Player] = {}
        self._closed = False

    # --- operations -------------------------------------------------------

    def spawn(self, name: str) -> "Player":
        """Start a player and return a handle to it.

        `name` is the server's side name (`"a"` or `"b"`). Everything else --
        the source, the language, the command, the limits, the resources and
        the model -- comes from the `/work` payload, which the driver already
        has. That is the interface change (契约 §2): a pack cannot get any of
        those wrong because it cannot express them.

        Raises `CompileFailed` if the submission does not build, and
        `SandboxError` for anything about the channel or the machine.
        """
        try:
            reply = self._call({"op": OP_SPAWN, "name": name})
        except SandboxError as e:
            if e.kind == ERR_COMPILE_FAILED:
                raise CompileFailed(name, e.message or "", e.reason) from e
            raise

        player = Player(self, name)
        self._players[name] = player
        return player

    def finish(self, outcome: dict) -> None:
        """Hand over the verdict. This is the only success signal.

        After this the sandbox settles the evaluation: the result is sent, and
        any player still running is killed. The judge's own process may exit
        however it likes -- by returning, by raising, by being killed -- and
        the result has already been recorded.

        A judge that exits without calling this is reported as `no_outcome`,
        even if it exits zero. Exiting cleanly is not the same as finishing.
        """
        self._call({"op": OP_FINISH, "outcome": outcome})

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._rfile.close()
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # --- transport --------------------------------------------------------

    def _call(self, request: dict) -> dict:
        """Send one request, read one reply, turn a refusal into an exception."""
        self._next_id += 1
        request = {"id": self._next_id, **request}
        line = (json.dumps(request) + "\n").encode()
        try:
            self._sock.sendall(line)
        except OSError as e:
            raise SandboxError(ERR_CHILD_GONE, f"sandbox closed the connection: {e}") from e

        raw = self._rfile.readline()
        if not raw:
            raise SandboxError(
                ERR_CHILD_GONE, "sandbox closed the connection before replying")

        try:
            reply = json.loads(raw)
        except ValueError as e:
            raise SandboxError(ERR_PROTOCOL_ERROR, f"unreadable reply: {e}") from e

        if reply.get("ok"):
            return reply

        err = reply.get("error") or {}
        raise SandboxError(
            err.get("kind", ERR_PROTOCOL_ERROR),
            err.get("message", ""),
            err.get("reason", ""))


class Player:
    """One running player, as the judge sees it.

    Obtained from `Sandbox.spawn`; not constructed directly. Every method that
    talks to the sandbox can raise `SandboxError` (the channel is gone) or
    `Violation` (this player misbehaved).
    """

    def __init__(self, box: "Sandbox", name: str):
        self._box = box
        self.name = name
        self._ended = False

    def write(self, text: str) -> None:
        """Send a line to the player's stdin. The newline is not added.

        Raises `Violation(kind=child_gone)` if the player has already stopped
        reading -- which is the normal way to notice that a player died while
        the judge was still talking to it.
        """
        try:
            self._box._call({"op": OP_WRITE, "player": self.name, "data": text})
        except SandboxError as e:
            if e.kind == ERR_CHILD_GONE:
                self._ended = True
                raise Violation(self.name, VIOLATION_CHILD_GONE, e.message) from e
            raise

    def read_line(self, max_bytes: int) -> str | None:
        """Read one line from the player's stdout. `None` means end of stream.

        `max_bytes` is required; there is no default (S76). It bounds how long
        a line may grow, which is the one thing a player can do to make the
        sandbox's memory grow: a player that writes without ever sending a
        newline would otherwise make the sandbox accumulate without limit.
        The sandbox stops at the limit rather than after it, so its peak is
        `max_bytes` plus one chunk -- not six times that after JSON encoding.

        The returned line does not include its newline.

        Raises `Violation` for the three ways a player breaks the protocol:
        a line longer than `max_bytes`, invalid UTF-8, or end of stream in the
        middle of a line. A clean end of stream between lines is `None`, not a
        violation -- that is just the player exiting.
        """
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 1:
            raise ValueError(f"max_bytes must be a positive int, got {max_bytes!r}")

        try:
            reply = self._box._call({
                "op": OP_READ_LINE, "player": self.name, "maxBytes": max_bytes})
        except SandboxError as e:
            if e.kind == ERR_CHILD_GONE:
                self._ended = True
                return None
            if e.kind == ERR_PROTOCOL_ERROR:
                self._ended = True
                raise Violation(self.name, _violation_kind(e), e.message) from e
            raise

        if reply.get("eof"):
            self._ended = True
            return None
        return reply["line"]

    def wait(self) -> dict:
        """Wait for the player to end and return what happened.

        The result is unisolate's `Facts`, unmodified. `status` is one of the
        eight in the documentation; the sandbox does not decide what any of
        them means for the game.
        """
        try:
            reply = self._box._call({"op": OP_WAIT, "player": self.name})
        except SandboxError as e:
            if e.kind == ERR_CHILD_GONE:
                raise Violation(self.name, VIOLATION_CHILD_GONE, e.message) from e
            raise
        self._ended = True
        return reply

    def close_stdin(self) -> None:
        """Tell the player its input is complete.

        After this the player sees end-of-stream on stdin. A batch program that
        reads to EOF then prints runs to completion, instead of blocking until
        the wall clock kills it.

        Safe after the player has ended, and safe to call twice -- the same
        tolerance `kill` has, and for the same reason: a judge that is unwinding
        an evaluation should not have to track whether it already asked.
        """
        if self._ended:
            return
        try:
            self._box._call({"op": OP_CLOSE_STDIN, "player": self.name})
        except SandboxError:
            # A player that has already exited has no stdin to close, and that is
            # not a failure of the evaluation. `kill` swallows the same way.
            pass

    def kill(self) -> None:
        """End the player now. Safe to call after it has already ended."""
        try:
            self._box._call({"op": OP_KILL, "player": self.name})
        except SandboxError:
            pass
        self._ended = True


def _violation_kind(err: SandboxError) -> str:
    """Recover the violation kind from the error message.

    The sandbox reports all three line violations as `protocol_error` (they
    are protocol errors -- see the four-kind rule in 协议设计.md §7.1), and
    puts the specific kind in the message. Keep a best-effort mapping here so
    `Violation.kind` is useful to a judge without changing the wire shape.
    """
    msg = (err.message or "").lower()
    if "utf-8" in msg or "utf8" in msg:
        return VIOLATION_BAD_UTF8
    if "truncated" in msg:
        return VIOLATION_TRUNCATED_LINE
    return VIOLATION_LINE_TOO_LONG


__all__ = [
    "Sandbox", "Player", "Violation", "SandboxError", "CompileFailed",
    "ENV_SOCKET", "OP_SPAWN", "OP_WRITE", "OP_READ_LINE", "OP_WAIT",
    "OP_KILL", "OP_CLOSE_STDIN", "OP_FINISH", "ALL_OPS",
    "ERR_BAD_REQUEST", "ERR_SPAWN_FAILED", "ERR_COMPILE_FAILED",
    "ERR_CHILD_GONE", "ERR_PROTOCOL_ERROR",
    "REASON_TOO_MANY_PLAYERS", "REASON_LEGACY_SPAWN", "REASON_SETUP_FAILED",
    "REASON_NO_BOX",
    "VIOLATION_LINE_TOO_LONG", "VIOLATION_BAD_UTF8",
    "VIOLATION_TRUNCATED_LINE", "VIOLATION_CHILD_GONE",
]