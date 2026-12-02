"""`read_line`'s maxBytes at the handler layer, including the multi-chunk case.

The line a player sends is not the line the handler sees: a pipe hands over
whatever it has, so one long line reaches the accumulator in several pieces.
The rule is the same in every piece count -- the raw bytes before the LF must
not exceed `maxBytes`, and a line that is exactly `maxBytes` must still come
back.

A carriage return is part of the line, not a terminator: a line ends at the
LF and only the LF, so `"ab\\r\\n"` comes back as `"ab\\r"` and the CR counts
toward `maxBytes`. `协议设计.md` does not define CRLF, so this is the
implementation's choice -- these tests pin what the code does, not a promise
the protocol makes.

`Violation` does not end the evaluation (Judge怎么写 §5.2): the judge may
read on after a `line_too_long`. Both over-limit paths must therefore leave
the buffer in the same state, and they do -- everything buffered for that
player is dropped -- which the two `..._empties_the_buffer...`/`..._discarded...`
tests anchor.

No player, no isolate, no socket. `read_line` reads only `_handles` and
`_pending`, so the object is built with `object.__new__`, as in
`test_handlers_close_stdin.py`.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import handlers, rpc_client      # noqa: E402
from heurena_sandbox.rpc import Event                 # noqa: E402

LIMIT = 512


class _PipeOutput:
    """A player's stdout as the pieces a pipe would hand over.

    A read never returns more than it was asked for, and the end of stream
    is a separate, empty read -- the same shape as `PlayerRun.read`.
    """

    def __init__(self, *chunks: bytes):
        self._chunks = [chunk for chunk in chunks if chunk]

    def read(self, max_bytes: int) -> tuple[bytes, bool]:
        if not self._chunks:
            return b"", True
        piece = self._chunks[0][:max_bytes]
        self._chunks[0] = self._chunks[0][max_bytes:]
        if not self._chunks[0]:
            self._chunks.pop(0)
        return piece, False


class _CountingPending(bytearray):
    """A buffer that records the largest slice taken off it.

    The bound's promise (`协议设计.md` §7.3, §十) is about memory: a line
    that overruns `maxBytes` must not first be copied out in full. Copying
    the whole line and checking its length afterwards would take a slice as
    long as the line; checking first takes at most `maxBytes`. Watching the
    largest slice is how a functional test sees that difference at all --
    the reply is identical either way.
    """

    largest_slice = 0

    def __getitem__(self, key):
        if isinstance(key, slice):
            size = len(range(*key.indices(len(self))))
            if size > self.largest_slice:
                self.largest_slice = size
        return super().__getitem__(key)


class TestReadLine(unittest.TestCase):
    def _handlers(self, *, buffered: bytes = b"",
                  stdout: tuple[bytes, ...] = ()) -> handlers.Handlers:
        obj = object.__new__(handlers.Handlers)
        obj._handles = {"a": _PipeOutput(*stdout)}
        obj._pending = {"a": bytearray(buffered)}
        return obj

    def _request(self, request_id: int = 1) -> dict:
        return {"id": request_id, "op": rpc_client.OP_READ_LINE,
                "player": "a", "maxBytes": LIMIT}

    def _dispatch(self, *, buffered: bytes = b"",
                  stdout: tuple[bytes, ...] = ()) -> tuple[dict, bool]:
        obj = self._handlers(buffered=buffered, stdout=stdout)
        return handlers.dispatch(obj.table(), Event("line", self._request()))

    def _assert_too_long(self, result: tuple[dict, bool]) -> None:
        reply, stop = result
        self.assertEqual(reply, {
            "id": 1,
            "ok": False,
            "error": {
                "kind": rpc_client.ERR_PROTOCOL_ERROR,
                "message": f"line exceeds {LIMIT} bytes (line_too_long)",
            },
        })
        self.assertFalse(stop)

    def test_line_split_across_reads_over_the_limit_is_refused(self):
        self._assert_too_long(self._dispatch(
            stdout=(b"x" * 400, b"x" * 400 + b"\n")))

    def test_crlf_split_across_reads_counts_the_carriage_return(self):
        self._assert_too_long(self._dispatch(
            stdout=(b"x" * 400, b"x" * 112, b"\r\n")))

    def test_utf8_split_across_reads_counts_bytes_not_characters(self):
        self._assert_too_long(self._dispatch(
            stdout=(("\N{EURO SIGN}" * 170).encode(),
                    ("\N{EURO SIGN}" * 30).encode() + b"\n")))

    def test_line_already_fully_buffered_over_the_limit_is_refused(self):
        self._assert_too_long(self._dispatch(buffered=b"x" * 513 + b"\n"))

    def test_line_one_byte_over_the_limit_in_one_write_is_refused(self):
        self._assert_too_long(self._dispatch(stdout=(b"x" * 513 + b"\n",)))

    def test_line_twice_the_limit_in_one_write_is_refused(self):
        """The bug the PR closes: the whole line arrives in one chunk, with
        the LF already present, and still must be refused."""
        self._assert_too_long(self._dispatch(stdout=(b"x" * 1024 + b"\n",)))

    def test_line_exactly_at_the_limit_is_returned(self):
        reply, stop = self._dispatch(
            stdout=(b"x" * 400, b"x" * 112, b"\n"))
        self.assertEqual(reply, {
            "id": 1, "ok": True, "line": "x" * LIMIT, "eof": False,
        })
        self.assertFalse(stop)

    def test_crlf_exactly_at_the_limit_is_returned(self):
        """The limit counts the CR, but a line that lands exactly on it is
        still allowed -- the bound is `> maxBytes`, not `>= maxBytes`."""
        reply, stop = self._dispatch(
            stdout=(b"x" * 400, b"x" * 111, b"\r\n"))
        self.assertEqual(reply, {
            "id": 1, "ok": True, "line": "x" * 511 + "\r", "eof": False,
        })
        self.assertFalse(stop)

    def test_a_carriage_return_is_kept_in_the_returned_line(self):
        """A line ends at the LF; the CR before it is data. Asserting the
        exact string pins the choice instead of leaving it implicit."""
        reply, _ = self._dispatch(stdout=(b"abc\r\n",))
        self.assertEqual(reply["line"], "abc\r")

    def test_a_line_queued_after_the_lf_is_discarded_with_the_rest(self):
        """The LF path empties the buffer, so a line the player had already
        queued after the offending LF is dropped rather than returned. That
        is the price of matching the limit path, which cannot resynchronise:
        keeping it here would let the two paths disagree on what a read after
        the violation sees."""
        obj = self._handlers(buffered=b"x" * 513 + b"\ngood\n")
        obj._handles["a"] = _PipeOutput()
        self._assert_too_long(
            handlers.dispatch(obj.table(), Event("line", self._request(1))))
        self.assertEqual(obj._pending["a"], bytearray())

        second = handlers.dispatch(obj.table(), Event("line", self._request(2)))
        self.assertEqual(second[0], {"id": 2, "ok": True, "line": "",
                                     "eof": True})

    def test_the_limit_path_empties_the_buffer_the_same_way(self):
        """Cut off before any LF, the buffer is emptied exactly as the LF
        path empties it -- the equivalence issue 2 asks for. The unread tail
        is still in the pipe, so a later read would see the rest of the line;
        that is the pipe's content, not surviving buffer state, and is why
        the two paths can only agree on the buffer."""
        obj = self._handlers(stdout=(b"x" * 400, b"x" * 400))
        self._assert_too_long(
            handlers.dispatch(obj.table(), Event("line", self._request(1))))
        self.assertEqual(obj._pending["a"], bytearray())

    def test_an_over_long_line_is_not_copied_out_before_it_is_refused(self):
        """The peak stays at `maxBytes` plus one chunk: the length is checked
        before the line is sliced, so no slice longer than `maxBytes` is ever
        taken off the buffer. A whole-line copy first would show up here as a
        1024-byte slice -- the reply alone cannot, because it is identical."""
        pending = _CountingPending(b"x" * 1024 + b"\n")
        obj = object.__new__(handlers.Handlers)
        obj._handles = {"a": _PipeOutput()}
        obj._pending = {"a": pending}

        self._assert_too_long(
            handlers.dispatch(obj.table(), Event("line", self._request())))

        self.assertLessEqual(pending.largest_slice, LIMIT)


if __name__ == "__main__":
    unittest.main()
