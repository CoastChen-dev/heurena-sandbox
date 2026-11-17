"""The judge's client, against the real server primitives.

Both halves of the protocol exercised together: `rpc_client` on one side and
`RpcServer` on the other, over a real socket. What is stubbed is the
*evaluation* -- the handlers here are two lines each and record what they were
asked. That is enough to prove the two sides agree about the wire format,
which is the thing that cannot be checked by reading either file alone.

The remaining question -- whether a real evaluation does the right thing with
a real judge and real players -- is test_e2e.py, which needs root.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import rpc, rpc_client                 # noqa: E402
from heurena_sandbox.rpc import RpcServer                    # noqa: E402


class _StubEvaluation:
    """Serves the protocol with recorded, scripted handlers."""

    def __init__(self, path: str):
        self.server = RpcServer(path)
        self.server.listen()
        self.calls: list[dict] = []
        self.finished: dict | None = None
        self.replies: dict[str, dict] = {}
        self.errors: dict[str, dict] = {}
        self.stop = False
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop:
            event = self.server.wait_readable(0.1)
            if event.kind == rpc.KIND_EOF:
                return
            if event.kind != rpc.KIND_LINE:
                continue

            request = event.request
            self.calls.append(request)

            if "_error" in request:
                reply = {"id": request.get("id"), "ok": False,
                         "error": {"kind": "protocol_error",
                                   "message": request["_error"]}}
            elif request.get("op") in self.errors:
                reply = {"id": request["id"], "ok": False,
                         **self.errors[request["op"]]}
            elif request.get("op") == rpc_client.OP_FINISH:
                self.finished = request["outcome"]
                reply = {"id": request["id"], "ok": True}
                self.stop = True
            else:
                reply = {"id": request["id"], "ok": True,
                         **self.replies.get(request.get("op"), {})}

            try:
                self.server.send(reply)
            except ConnectionError:
                return

    def close(self):
        self.stop = True
        self.thread.join(2.0)
        self.server.close()


class _Harness(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="client-test-")
        self.path = os.path.join(self.dir, "rpc.sock")
        self.ev = _StubEvaluation(self.path)

    def tearDown(self):
        self.ev.close()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def client(self) -> rpc_client.Sandbox:
        os.environ[rpc_client.ENV_SOCKET] = self.path
        return rpc_client.Sandbox()

    def ops(self) -> list[str]:
        return [c.get("op") for c in self.ev.calls]


class TestSpawn(_Harness):
    def test_a_player_is_started_and_named(self):
        self.ev.replies[rpc_client.OP_SPAWN] = {"player": "black"}
        box = self.client()

        player = box.spawn(name="black",
                           files={"main.py": "print('x')"},
                           command=["python3", "-u", "-I", "main.py"],
                           limits={"wallMs": 1000, "cpuMs": 500,
                                   "memMb": 64, "procLimit": 4})
        self.assertEqual(player.name, "black")
        self.assertEqual(self.ev.calls[-1]["name"], "black")
        box.close()

    def test_all_four_limits_are_required(self):
        """S78. 'Unlimited' is not a state this system supports."""
        box = self.client()
        for missing in rpc_client.REQUIRED_LIMITS:
            limits = {"wallMs": 1, "cpuMs": 1, "memMb": 1, "procLimit": 1}
            del limits[missing]
            with self.subTest(missing=missing):
                with self.assertRaises(rpc_client.SandboxError) as cm:
                    box.spawn(name="x", files={"m.py": ""},
                              command=["python3"], limits=limits)
                self.assertEqual(cm.exception.kind, rpc_client.ERR_BAD_REQUEST)
                self.assertIn(missing, str(cm.exception))
        # None of the rejected calls reached the wire.
        self.assertNotIn(rpc_client.OP_SPAWN, self.ops())
        box.close()

    def test_a_spawn_refusal_keeps_its_reason(self):
        self.ev.errors[rpc_client.OP_SPAWN] = {
            "error": {"kind": rpc_client.ERR_SPAWN_FAILED,
                      "message": "pool exhausted",
                      "reason": rpc_client.REASON_NO_FREE_UID}}
        box = self.client()
        with self.assertRaises(rpc_client.SandboxError) as cm:
            box.spawn(name="x", files={"m.py": ""}, command=["python3"],
                      limits={"wallMs": 1, "cpuMs": 1, "memMb": 1, "procLimit": 1})
        self.assertEqual(cm.exception.kind, rpc_client.ERR_SPAWN_FAILED)
        self.assertEqual(cm.exception.reason, rpc_client.REASON_NO_FREE_UID)
        box.close()


class TestReadLine(_Harness):
    def test_a_line_comes_back_without_its_newline(self):
        self.ev.replies[rpc_client.OP_READ_LINE] = {"line": "7 8", "eof": False}
        box = self.client()
        player = self._spawn(box)
        self.assertEqual(player.read_line(max_bytes=1024), "7 8")
        box.close()

    def test_eof_is_none(self):
        self.ev.replies[rpc_client.OP_READ_LINE] = {"line": "", "eof": True}
        box = self.client()
        player = self._spawn(box)
        self.assertIsNone(player.read_line(max_bytes=1024))
        box.close()

    def test_max_bytes_has_no_default(self):
        """S76: the parameter is required, and Python enforces it."""
        box = self.client()
        player = self._spawn(box)
        with self.assertRaises(TypeError):
            player.read_line()
        box.close()

    def test_max_bytes_must_be_positive(self):
        box = self.client()
        player = self._spawn(box)
        for bad in (0, -1, "1024", 1.5, True):
            with self.subTest(bad=bad):
                with self.assertRaises((ValueError, TypeError)):
                    player.read_line(max_bytes=bad)
        box.close()

    def test_a_long_line_is_a_violation(self):
        self.ev.errors[rpc_client.OP_READ_LINE] = {
            "error": {"kind": rpc_client.ERR_PROTOCOL_ERROR,
                      "message": "line exceeds 64 bytes (line_too_long)"}}
        box = self.client()
        player = self._spawn(box)
        with self.assertRaises(rpc_client.Violation) as cm:
            player.read_line(max_bytes=64)
        self.assertEqual(cm.exception.player, "black")
        self.assertEqual(cm.exception.kind, rpc_client.VIOLATION_LINE_TOO_LONG)
        box.close()

    def test_bad_utf8_is_a_violation(self):
        self.ev.errors[rpc_client.OP_READ_LINE] = {
            "error": {"kind": rpc_client.ERR_PROTOCOL_ERROR,
                      "message": "black emitted invalid UTF-8 (bad_utf8)"}}
        box = self.client()
        player = self._spawn(box)
        with self.assertRaises(rpc_client.Violation) as cm:
            player.read_line(max_bytes=64)
        self.assertEqual(cm.exception.kind, rpc_client.VIOLATION_BAD_UTF8)
        box.close()

    def test_a_truncated_last_line_is_a_violation(self):
        self.ev.errors[rpc_client.OP_READ_LINE] = {
            "error": {"kind": rpc_client.ERR_PROTOCOL_ERROR,
                      "message": "black ended mid-line (truncated_line)"}}
        box = self.client()
        player = self._spawn(box)
        with self.assertRaises(rpc_client.Violation) as cm:
            player.read_line(max_bytes=64)
        self.assertEqual(cm.exception.kind, rpc_client.VIOLATION_TRUNCATED_LINE)
        box.close()

    def _spawn(self, box):
        self.ev.replies[rpc_client.OP_SPAWN] = {"player": "black"}
        return box.spawn(name="black", files={"m.py": ""},
                         command=["python3"],
                         limits={"wallMs": 1, "cpuMs": 1, "memMb": 1, "procLimit": 1})


class TestWriteWaitKill(_Harness):
    def test_write_sends_the_text_unchanged(self):
        box = self.client()
        player = self._spawn(box)
        player.write("8 8\n")
        call = [c for c in self.ev.calls if c.get("op") == rpc_client.OP_WRITE][-1]
        self.assertEqual(call["data"], "8 8\n")
        self.assertEqual(call["player"], "black")
        box.close()

    def test_write_to_a_dead_player_is_a_violation(self):
        box = self.client()
        player = self._spawn(box)
        self.ev.errors[rpc_client.OP_WRITE] = {
            "error": {"kind": rpc_client.ERR_CHILD_GONE, "message": "gone"}}
        with self.assertRaises(rpc_client.Violation) as cm:
            player.write("x")
        self.assertEqual(cm.exception.kind, rpc_client.VIOLATION_CHILD_GONE)
        box.close()

    def test_wait_returns_the_facts(self):
        self.ev.replies[rpc_client.OP_WAIT] = {
            "status": "ok", "wallMs": 12.5, "cpuMs": 3.0, "memPeakKb": 4096,
            "exitCode": 0, "signal": None, "stderrTail": "", "reason": "exited 0"}
        box = self.client()
        player = self._spawn(box)
        facts = player.wait()
        self.assertEqual(facts["status"], "ok")
        self.assertEqual(facts["memPeakKb"], 4096)
        box.close()

    def test_kill_tolerates_an_already_dead_player(self):
        box = self.client()
        player = self._spawn(box)
        self.ev.errors[rpc_client.OP_KILL] = {
            "error": {"kind": rpc_client.ERR_CHILD_GONE, "message": "gone"}}
        player.kill()               # must not raise
        box.close()

    def _spawn(self, box):
        self.ev.replies[rpc_client.OP_SPAWN] = {"player": "black"}
        return box.spawn(name="black", files={"m.py": ""},
                         command=["python3"],
                         limits={"wallMs": 1, "cpuMs": 1, "memMb": 1, "procLimit": 1})


class TestFinish(_Harness):
    def test_the_outcome_arrives(self):
        box = self.client()
        box.finish({"result": "a_win", "reason": "five_in_a_row"})
        # The stub records it and stops; give the thread a moment.
        for _ in range(50):
            if self.ev.finished is not None:
                break
            import time
            time.sleep(0.01)
        self.assertEqual(self.ev.finished,
                         {"result": "a_win", "reason": "five_in_a_row"})
        box.close()

    def test_finish_is_the_only_success_signal(self):
        """Closing the socket without finishing is not a result."""
        box = self.client()
        box.close()
        import time
        time.sleep(0.2)
        self.assertIsNone(self.ev.finished)


class TestTransport(_Harness):
    def test_a_dead_sandbox_raises_rather_than_hanging(self):
        box = self.client()
        self.ev.close()
        with self.assertRaises(rpc_client.SandboxError):
            box.finish({"result": "draw"})
        box.close()

    def test_no_socket_path_is_a_clear_error(self):
        os.environ.pop(rpc_client.ENV_SOCKET, None)
        with self.assertRaises(rpc_client.SandboxError) as cm:
            rpc_client.Sandbox()
        self.assertIn(rpc_client.ENV_SOCKET, str(cm.exception))

    def test_context_manager_closes(self):
        with self.client() as box:
            self.assertIsNotNone(box)
        # No exception is the assertion: close ran.


if __name__ == "__main__":
    unittest.main()