"""`read_line`'s maxBytes at the handler layer, including the multi-chunk case.

The line a player sends is not the line the handler sees: a pipe hands over
whatever it has, so one long line reaches the accumulator in several pieces.
The rule is the same in every piece count -- the raw bytes before the LF,
carriage return included, must not exceed `maxBytes` -- and a line that is
exactly `maxBytes` must still come back.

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


class TestReadLine(unittest.TestCase):
    def _dispatch(self, *, buffered: bytes = b"",
                  stdout: tuple[bytes, ...] = ()) -> tuple[dict, bool]:
        obj = object.__new__(handlers.Handlers)
        obj._handles = {"a": _PipeOutput(*stdout)}
        obj._pending = {"a": bytearray(buffered)}
        request = {"id": 1, "op": rpc_client.OP_READ_LINE, "player": "a",
                   "maxBytes": LIMIT}
        return handlers.dispatch(obj.table(), Event("line", request))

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
        self._assert_too_long(self._dispatch(stdout=(b"x" * 1024 + b"\n",)))

    def test_line_exactly_at_the_limit_is_returned(self):
        reply, stop = self._dispatch(
            stdout=(b"x" * 400, b"x" * 112, b"\n"))
        self.assertEqual(reply, {
            "id": 1, "ok": True, "line": "x" * LIMIT, "eof": False,
        })
        self.assertFalse(stop)


if __name__ == "__main__":
    unittest.main()
