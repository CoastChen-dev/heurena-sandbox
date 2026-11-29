"""`close_stdin` at the handler layer: the table, the dispatch, the refusal.

No box, no isolate, no root. `Handlers.__init__` wants a task, a pool and a
log, and `close_stdin` touches none of them -- so the object is built with
`object.__new__` and the one attribute the op actually reads. What is under
test is the wiring a client test cannot see: that the op is in `table()` under
the name the client sends, and that an unknown player is refused the same way
`write` refuses one.

The last test is the one that matters for the AHC shape: a **real** reader
process, through the real handler, seeing end-of-stream. It builds a
`PlayerRun` around a plain `subprocess.Popen`, which is why it needs no
isolate -- the piece under test is the pipe, not the cage.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import handlers, player, rpc_client      # noqa: E402
from heurena_sandbox.rpc import Event                          # noqa: E402

#: Reads stdin to EOF, then answers. This is an AHC submission in miniature:
#: without a close it would block until the wall clock, and the fix is the
#: sandbox saying "that was all".
_BATCH_READER = """
import sys
data = sys.stdin.read()
print(len(data.split()), flush=True)
"""


class _FakeRun:
    """Stands in for `PlayerRun`: records, and can be told to misbehave."""

    def __init__(self):
        self.closed = 0

    def close_stdin(self) -> None:
        self.closed += 1


def _handlers(handles: dict) -> handlers.Handlers:
    """A `Handlers` with only `_handles` populated.

    `close_stdin` and `_handle` read nothing else, and the pool/task/log in
    `__init__` would be three fakes that never get looked at.
    """
    obj = object.__new__(handlers.Handlers)
    obj._handles = handles
    return obj


class TestTable(unittest.TestCase):
    def test_the_op_is_registered_under_the_client_name(self):
        """One name on both sides is the whole point of the constant."""
        obj = _handlers({})
        self.assertEqual(obj.table()[rpc_client.OP_CLOSE_STDIN], obj.close_stdin)

    def test_every_op_constant_has_a_handler(self):
        """`ALL_OPS` is what the two sides agree on; a missing entry is a
        protocol error at the judge's first call, far from here."""
        table = _handlers({}).table()
        for op in rpc_client.ALL_OPS:
            self.assertIn(op, table)


class TestDispatch(unittest.TestCase):
    def _dispatch(self, request: dict, handles: dict) -> dict:
        return handlers.dispatch(_handlers(handles).table(),
                                 Event("line", request))[0]

    def test_the_reply_is_an_empty_ok(self):
        run = _FakeRun()
        reply = self._dispatch(
            {"id": 1, "op": rpc_client.OP_CLOSE_STDIN, "player": "a"}, {"a": run})
        self.assertEqual(reply, {"id": 1, "ok": True})
        self.assertEqual(run.closed, 1)

    def test_closing_twice_reaches_the_run_twice(self):
        """The handler does not deduplicate; `PlayerRun` is what is safe
        twice. Asserting both calls arrive pins the split down."""
        run = _FakeRun()
        for i in (1, 2):
            reply = self._dispatch(
                {"id": i, "op": rpc_client.OP_CLOSE_STDIN, "player": "a"}, {"a": run})
            self.assertTrue(reply["ok"])
        self.assertEqual(run.closed, 2)

    def test_an_unknown_player_is_a_bad_request(self):
        reply = self._dispatch(
            {"id": 1, "op": rpc_client.OP_CLOSE_STDIN, "player": "nobody"}, {})
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["kind"], rpc_client.ERR_BAD_REQUEST)
        self.assertIn("nobody", reply["error"]["message"])

    def test_a_missing_player_field_is_a_bad_request_too(self):
        reply = self._dispatch({"id": 1, "op": rpc_client.OP_CLOSE_STDIN}, {})
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["kind"], rpc_client.ERR_BAD_REQUEST)

    def test_the_refusal_names_the_player_like_write_does(self):
        """Same wording as `write`'s refusal, so a judge that logs one
        recognises the other. Two shapes for one condition is how error
        messages drift."""
        close = self._dispatch(
            {"id": 1, "op": rpc_client.OP_CLOSE_STDIN, "player": "x"}, {})
        write = self._dispatch(
            {"id": 2, "op": rpc_client.OP_WRITE, "player": "x", "data": ""}, {})
        self.assertEqual(close["error"], write["error"])

    def test_it_does_not_stop_the_loop(self):
        run = _FakeRun()
        _, stop = handlers.dispatch(
            _handlers({"a": run}).table(),
            Event("line", {"id": 1, "op": rpc_client.OP_CLOSE_STDIN, "player": "a"}))
        self.assertFalse(stop)


class TestRealPipe(unittest.TestCase):
    """A real batch reader, a real `PlayerRun`, a real EOF.

    `PlayerRun` is normally built by `handlers.spawn` on an isolate wrapper.
    Nothing in it needs isolate, though -- it is a `Popen` with a stdin, a
    stdout and a meta path -- so a plain `python3 -c` is enough to prove the
    handler's close reaches a process that is blocked reading.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="close-stdin-")
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _BATCH_READER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        self.run = player.PlayerRun(
            side="a", box_id=0, ev_dir=self.dir,
            meta_path=os.path.join(self.dir, "meta.txt"), proc=self.proc)
        self.run.write(b"1 2\n")        # the reader now blocks on more

    def tearDown(self):
        self.run.close()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def _close(self) -> dict:
        return handlers.dispatch(
            _handlers({"a": self.run}).table(),
            Event("line", {"id": 1, "op": rpc_client.OP_CLOSE_STDIN,
                           "player": "a"}))[0]

    def test_the_reader_gets_eof_and_answers(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.proc.wait(timeout=0.3)
            # Reachable only if the player finished before the close -- which
            # is the bug this op exists to prevent, so it would be a failure.

        self.assertTrue(self._close()["ok"])
        self.proc.wait(timeout=5.0)
        # Two words in, one number out: the program ran to completion.
        self.assertEqual(self.proc.stdout.readline(), b"2\n")

    def test_a_second_close_is_harmless(self):
        self.assertTrue(self._close()["ok"])
        self.assertTrue(self._close()["ok"])    # must not raise
        self.proc.wait(timeout=5.0)
        self.assertEqual(self.proc.stdout.read(), b"2\n")

    def test_closing_after_the_player_exited_is_harmless(self):
        """The unwinding case: `wait()` already closed it on the way out."""
        self._close()
        self.proc.wait(timeout=5.0)
        self.assertTrue(self._close()["ok"])


if __name__ == "__main__":
    unittest.main()
