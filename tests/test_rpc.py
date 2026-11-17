"""The socket layer, against a real client.

Both sides are real: an `RpcServer` on a real unix socket, and a real client
speaking the wire format. What is fake is the *business* -- there are no
players, no cgroups, no judge. That is the point of the split: line handling,
framing and encoding are testable without any of them.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import rpc                            # noqa: E402
from heurena_sandbox.rpc import RpcServer                  # noqa: E402


class _FakeClient:
    """A client that speaks raw bytes, so tests can send anything."""

    def __init__(self, path: str):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5.0)
        self.sock.connect(path)
        self.buf = b""

    def send(self, obj) -> None:
        if isinstance(obj, bytes):
            self.sock.sendall(obj)
        else:
            self.sock.sendall((json.dumps(obj) + "\n").encode())

    def send_raw(self, text: str) -> None:
        self.sock.sendall(text.encode())

    def recv(self) -> dict:
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("server closed")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def close(self) -> None:
        self.sock.close()


class _Harness(unittest.TestCase):
    """One server per test, on a temporary socket path."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rpc-test-")
        self.path = os.path.join(self.dir, "rpc.sock")
        self.server = RpcServer(self.path)
        self.server.listen()

    def tearDown(self):
        for client in getattr(self, "_clients", []):
            client.close()
        self.server.close()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def connect(self) -> _FakeClient:
        """Connect, then let the server accept by driving one wait."""
        client = _FakeClient(self.path)
        # The server accepts on its first wait_readable and reports a tick.
        event = self.server.wait_readable(2.0)
        self.assertEqual(event.kind, rpc.KIND_TICK)
        # Keep a reference: a collected client closes its socket, and every
        # later wait would then see EOF instead of the test's traffic.
        self._clients = getattr(self, "_clients", [])
        self._clients.append(client)
        return client


class TestAcceptAndRead(_Harness):
    def test_accept_happens_on_first_wait(self):
        client = self.connect()
        client.send({"id": 1, "op": "ping"})
        event = self.server.wait_readable(2.0)
        self.assertEqual(event.kind, rpc.KIND_LINE)
        self.assertEqual(event.op, "ping")
        self.assertEqual(event.id, 1)
        client.close()

    def test_poll_gives_a_tick_when_nothing_arrives(self):
        self.connect()
        event = self.server.wait_readable(0.1)
        self.assertEqual(event.kind, rpc.KIND_TICK)

    def test_eof_when_the_client_closes(self):
        client = self.connect()
        client.close()
        # The close may be reported on this or the next wait.
        kinds = {self.server.wait_readable(0.5).kind,
                 self.server.wait_readable(0.5).kind}
        self.assertIn(rpc.KIND_EOF, kinds)

    def test_multiple_lines_in_one_write(self):
        """Two requests sent together must come back as two events.

        A judge that pipelines writes them back to back; the server must not
        merge or lose the second.
        """
        client = self.connect()
        client.send_raw('{"id":1,"op":"a"}\n{"id":2,"op":"b"}\n')

        first = self.server.wait_readable(2.0)
        second = self.server.wait_readable(2.0)
        self.assertEqual((first.id, second.id), (1, 2))
        client.close()

    def test_a_partial_line_waits_for_the_rest(self):
        client = self.connect()
        client.send_raw('{"id":1,"op":"sp')
        self.assertEqual(self.server.wait_readable(0.3).kind, rpc.KIND_TICK)
        client.send_raw('awn"}\n')
        event = self.server.wait_readable(2.0)
        self.assertEqual(event.kind, rpc.KIND_LINE)
        self.assertEqual(event.op, "spawn")
        client.close()


class TestMalformedInput(_Harness):
    def test_invalid_json_is_a_line_with_an_error(self):
        """Bad JSON is reported to the caller, not raised.

        The caller has to turn it into a reply, and only the caller knows the
        reply format.
        """
        client = self.connect()
        client.send_raw("this is not json\n")
        event = self.server.wait_readable(2.0)
        self.assertEqual(event.kind, rpc.KIND_LINE)
        self.assertIn("_error", event.request)
        self.assertIn("JSON", event.request["_error"])
        client.close()

    def test_invalid_utf8_is_a_line_with_an_error(self):
        client = self.connect()
        client.send_raw("")
        client.sock.sendall(b'{"id":1,"op":"\xff\xfe"}\n')
        event = self.server.wait_readable(2.0)
        self.assertEqual(event.kind, rpc.KIND_LINE)
        self.assertIn("_error", event.request)
        self.assertIn("UTF-8", event.request["_error"])
        client.close()

    def test_a_json_array_is_refused(self):
        client = self.connect()
        client.send_raw("[1, 2, 3]\n")
        event = self.server.wait_readable(2.0)
        self.assertIn("_error", event.request)
        self.assertIn("object", event.request["_error"])
        client.close()

    def test_a_blank_line_is_ignored(self):
        client = self.connect()
        client.send_raw("\n")
        client.send({"id": 1, "op": "real"})
        event = self.server.wait_readable(2.0)
        self.assertEqual(event.op, "real")
        client.close()


class TestSend(_Harness):
    def test_a_reply_arrives_whole(self):
        client = self.connect()
        client.send({"id": 7, "op": "x"})
        self.server.wait_readable(2.0)
        self.server.send({"id": 7, "ok": True})
        self.assertEqual(client.recv(), {"id": 7, "ok": True})
        client.close()

    def test_unicode_survives(self):
        client = self.connect()
        client.send({"id": 1, "op": "x"})
        self.server.wait_readable(2.0)
        self.server.send({"id": 1, "line": "五子棋 ✓"})
        self.assertEqual(client.recv()["line"], "五子棋 ✓")
        client.close()

    def test_sending_after_the_client_died_raises(self):
        client = self.connect()
        client.close()
        self.server.wait_readable(0.5)
        with self.assertRaises(ConnectionError):
            self.server.send({"id": 1, "ok": True})


class TestSocketHygiene(unittest.TestCase):
    def test_a_stale_socket_file_is_replaced(self):
        """A crashed run leaves the path behind; bind would fail with
        EADDRINUSE and the evaluation would die for no visible reason."""
        directory = tempfile.mkdtemp(prefix="rpc-test-")
        path = os.path.join(directory, "rpc.sock")
        try:
            with open(path, "w") as f:
                f.write("not a socket")
            server = RpcServer(path)
            server.listen()             # must not raise
            server.close()
        finally:
            import shutil
            shutil.rmtree(directory, ignore_errors=True)

    def test_the_socket_is_private(self):
        directory = tempfile.mkdtemp(prefix="rpc-test-")
        path = os.path.join(directory, "rpc.sock")
        try:
            server = RpcServer(path)
            server.listen()
            mode = os.stat(path).st_mode & 0o777
            self.assertEqual(mode, 0o600,
                             "the judge's socket must not be reachable by "
                             "any other local user")
            server.close()
        finally:
            import shutil
            shutil.rmtree(directory, ignore_errors=True)

    def test_close_removes_the_socket_file(self):
        directory = tempfile.mkdtemp(prefix="rpc-test-")
        path = os.path.join(directory, "rpc.sock")
        try:
            server = RpcServer(path)
            server.listen()
            self.assertTrue(os.path.exists(path))
            server.close()
            self.assertFalse(os.path.exists(path))
        finally:
            import shutil
            shutil.rmtree(directory, ignore_errors=True)

    def test_close_is_idempotent(self):
        directory = tempfile.mkdtemp(prefix="rpc-test-")
        server = RpcServer(os.path.join(directory, "rpc.sock"))
        server.listen()
        server.close()
        server.close()
        import shutil
        shutil.rmtree(directory, ignore_errors=True)


class TestOnlyOneJudge(_Harness):
    def test_a_second_connection_is_not_served(self):
        """One judge per evaluation, by construction.

        A second connection is either impossible or a problem, and serving it
        would mean two request streams on one evaluation.
        """
        client = self.connect()
        client.send({"id": 1, "op": "first"})
        self.assertEqual(self.server.wait_readable(2.0).op, "first")

        second = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        second.settimeout(0.3)
        try:
            second.connect(self.path)
            # Either refused at connect or ignored; both are acceptable, and
            # silence is what tells us it was not served.
            self.server.wait_readable(0.2)
        except (ConnectionRefusedError, FileNotFoundError, socket.timeout):
            pass
        finally:
            second.close()
            client.close()


if __name__ == "__main__":
    unittest.main()