"""The judge <-> sandbox socket, at the level of lines and bytes.

This module knows how to listen, how to read one JSON line without letting a
hostile or broken writer grow memory without bound, and how to write one back.
It does **not** know what any op means, what a player is, or that a judge
process exists. That knowledge is in `evaluation.py`, which drives a loop
around these primitives.

The split is not decoration. "The socket broke" and "the judge called spawn
wrong" are different problems with different fixes, and a file that handles
both makes them look alike at the point where someone is reading it.

Protocol constants come from `rpc_client` -- that file is the definition, and
having a second copy here is how the two sides drift.
"""

from __future__ import annotations

import errno
import json
import os
import select
import socket
from dataclasses import dataclass

from . import rpc_client

#: What `wait_readable` returns. `line` carries a parsed request; `eof` and
#: `tick` are the two other ways a wait ends.
KIND_LINE = "line"
KIND_EOF = "eof"
KIND_TICK = "tick"


@dataclass(frozen=True)
class Event:
    kind: str
    request: dict | None = None     # only for KIND_LINE

    @property
    def op(self) -> str | None:
        return None if self.request is None else self.request.get("op")

    @property
    def id(self):
        return None if self.request is None else self.request.get("id")


class RpcServer:
    """One evaluation's socket.

    Lifecycle: construct (binds and listens), accept in `wait_readable`'s first
    call, then alternate `wait_readable` / `send`, then `close`.

    Not thread-safe; an evaluation owns one instance and one thread.
    """

    def __init__(self, path: str):
        self._path = path
        self._listener: socket.socket | None = None
        self._conn: socket.socket | None = None
        self._buffer = b""
        self._closed = False

    # --- setup ------------------------------------------------------------

    def listen(self) -> None:
        """Bind and listen, with the socket private to this process.

        The mode is set after bind, and the path is removed first: a stale
        socket file from a crashed run would make bind fail with EADDRINUSE,
        and the result would be an evaluation that dies for no visible reason.

        umask gives a fresh socket 0755, which lets any local user connect.
        The judge runs as root in the same directory, so 0600 costs nothing and
        means the socket is not reachable by anyone else on the box.
        """
        try:
            os.unlink(self._path)
        except FileNotFoundError:
            pass
        except OSError as e:
            raise OSError(f"cannot clear stale socket {self._path}: {e}") from e

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(self._path)
            os.chmod(self._path, 0o600)
            listener.listen(1)
        except OSError:
            listener.close()
            raise
        self._listener = listener

    # --- the loop's two calls ---------------------------------------------

    def wait_readable(self, timeout: float) -> Event:
        """Wait up to `timeout` for activity, then report which kind.

        Three outcomes, and the caller acts on all of them:

          line  a complete JSON request arrived
          eof   the judge closed its end
          tick  nothing happened; check your own deadline and call again

        A timeout rather than a callback, because the caller's deadline is the
        only clock in the evaluation; this function has no opinion about time.
        """
        if self._closed:
            return Event(KIND_EOF)

        if self._listener is not None:
            return self._accept_or_tick(timeout)
        if self._conn is None:
            return Event(KIND_EOF)      # connection already closed
        return self._read_or_tick(timeout)

    def send(self, obj: dict) -> None:
        """Write one JSON line. Raises ConnectionError if the peer is gone.

        Callers treat that as the end of the conversation rather than an
        error: the judge disappearing is a normal way for an evaluation to
        end, and the next `wait_readable` will say so too.
        """
        if self._conn is None or self._closed:
            raise ConnectionError("no connection to send on")
        try:
            self._conn.sendall((json.dumps(obj) + "\n").encode())
        except OSError as e:
            self._close_conn()
            raise ConnectionError(f"judge is gone: {e}") from e

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._close_conn()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        try:
            os.unlink(self._path)
        except OSError:
            pass

    # --- internals --------------------------------------------------------

    def _accept_or_tick(self, timeout: float) -> Event:
        assert self._listener is not None
        try:
            ready, _, _ = select.select([self._listener], [], [], timeout)
        except InterruptedError:
            return Event(KIND_TICK)

        if not ready:
            return Event(KIND_TICK)

        try:
            conn, _ = self._listener.accept()
        except OSError as e:
            if e.errno in (errno.EINTR, errno.EAGAIN):
                return Event(KIND_TICK)
            raise

        # Only the first connection is served. There is one judge per
        # evaluation, by construction; a second connection would be either a
        # judge that restarted (which cannot happen -- it is exec'd once) or
        # something else on the socket, and neither is a thing to serve.
        self._conn = conn
        self._listener.close()
        self._listener = None
        return Event(KIND_TICK)         # caller loops; next call reads

    def _read_or_tick(self, timeout: float) -> Event:
        assert self._conn is not None

        # Drain the buffer completely before going back to select. A complete
        # line may already be buffered from an earlier read, and a blank line
        # may have left data behind it -- selecting on a socket that has
        # nothing more to give would block until the timeout with a usable
        # request sitting in memory.
        while True:
            parsed = self._take_line()
            if parsed is not None:
                return parsed
            if not self._can_take_more():
                break

        try:
            ready, _, _ = select.select([self._conn], [], [], timeout)
        except InterruptedError:
            return Event(KIND_TICK)

        if not ready:
            return Event(KIND_TICK)

        try:
            chunk = self._conn.recv(65536)
        except OSError as e:
            if e.errno in (errno.EINTR, errno.EAGAIN):
                return Event(KIND_TICK)
            self._close_conn()
            return Event(KIND_EOF)

        if not chunk:
            self._close_conn()
            return Event(KIND_EOF)

        self._buffer += chunk

        # Parse again after the read, and keep draining: one recv can carry
        # several requests.
        while True:
            parsed = self._take_line()
            if parsed is not None:
                return parsed
            if not self._can_take_more():
                break
        return Event(KIND_TICK)

    def _can_take_more(self) -> bool:
        """Whether the buffer holds another newline to consume.

        Used to avoid selecting when the buffer already has work in it.
        """
        return b"\n" in self._buffer

    def _take_line(self) -> Event | None:
        """Pop one complete line from the buffer, or None if there isn't one.

        A line that will not parse comes back as a `line` event whose request
        carries an `_error`, rather than being raised here: the caller has to
        turn it into a reply, and the reply format belongs to the caller.

        A blank line is skipped and the next one is taken, rather than being
        reported as an empty request -- a stray newline is not a protocol
        violation, and reporting it would send a `protocol_error` for
        something harmless.

        There is deliberately no line-length cap. The judge is trusted code
        (S3) and could exhaust this process regardless; a cap would give the
        appearance of a boundary without being one. This is written down in
        the protocol design as a known limit rather than papered over.
        """
        while True:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                return None

            raw, self._buffer = self._buffer[:newline], self._buffer[newline + 1:]
            if not raw:
                continue                # blank line: skip it, look at the next

            return self._parse_line(raw)

    def _parse_line(self, raw: bytes) -> Event:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            return Event(KIND_LINE, {"_error": f"not valid UTF-8: {e}"})

        try:
            request = json.loads(text)
        except ValueError as e:
            return Event(KIND_LINE, {"_error": f"not valid JSON: {e}"})

        if not isinstance(request, dict):
            return Event(KIND_LINE, {"_error": "request is not an object"})

        return Event(KIND_LINE, request)

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None


# Re-exported so evaluation.py reads its op names from one place.
OP_SPAWN = rpc_client.OP_SPAWN
OP_WRITE = rpc_client.OP_WRITE
OP_READ_LINE = rpc_client.OP_READ_LINE
OP_WAIT = rpc_client.OP_WAIT
OP_KILL = rpc_client.OP_KILL
OP_FINISH = rpc_client.OP_FINISH

ERR_BAD_REQUEST = rpc_client.ERR_BAD_REQUEST
ERR_SPAWN_FAILED = rpc_client.ERR_SPAWN_FAILED
ERR_CHILD_GONE = rpc_client.ERR_CHILD_GONE
ERR_PROTOCOL_ERROR = rpc_client.ERR_PROTOCOL_ERROR