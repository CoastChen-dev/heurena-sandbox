"""The HTTP client, against a real socket server.

`http.server` in a thread is not a mock: the client really opens a connection,
really parses headers, really sees status codes. What is not real is the
*task* -- the point of these tests is the client's interpretation of responses,
not a server's behaviour.
"""

from __future__ import annotations

import email.utils
import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import server as server_mod          # noqa: E402
from heurena_sandbox.server import Server                 # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    """Behaviour is set per-test on the server object."""

    def log_message(self, *args):
        pass                                    # quiet

    def do_GET(self):
        self.server.last_auth = self.headers.get("Authorization")
        behaviour = self.server.behaviour
        if behaviour.get("sleep"):
            time.sleep(behaviour["sleep"])
        status = behaviour.get("status", 200)
        body = behaviour.get("body")

        # send_response_only, not send_response: the latter injects its own
        # Date header, and two Date headers means the client may read the one
        # we did not write.
        self.send_response_only(status)
        self.send_header("Server", "test")
        self.send_header("Date", email.utils.formatdate(usegmt=True))
        if body is not None:
            raw = json.dumps(body).encode()
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        else:
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self):
        behaviour = self.server.behaviour
        length = int(self.headers.get("Content-Length", 0))
        self.server.last_body = json.loads(self.rfile.read(length) or b"{}")
        self.server.last_auth = self.headers.get("Authorization")
        self.send_response_only(behaviour.get("status", 200))
        self.send_header("Server", "test")
        self.send_header("Date", email.utils.formatdate(usegmt=True))
        self.send_header("Content-Length", "0")
        self.end_headers()


class _Server:
    """A threaded HTTP server on a free port."""

    def __init__(self):
        self.httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.behaviour = {}
        self.httpd.last_body = None
        self.httpd.last_auth = None
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def behaviour(self, **kwargs):
        self.httpd.behaviour = kwargs

    @property
    def last_body(self):
        return self.httpd.last_body

    @property
    def last_auth(self):
        return self.httpd.last_auth

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestPoll(unittest.TestCase):
    def setUp(self):
        self.s = _Server()
        self.client = Server(self.s.url, "test-token")

    def tearDown(self):
        self.s.stop()

    def test_200_with_body_is_work(self):
        self.s.behaviour(status=200, body={"key": "k1", "evaluationId": "e1"})
        result = self.client.poll(2.0)
        self.assertIsNotNone(result.work)
        self.assertEqual(result.work.body["key"], "k1")

    def test_the_token_is_sent(self):
        self.s.behaviour(status=200, body={})
        self.client.poll(2.0)
        # GET sets the header too; this asserts the shape.
        self.assertEqual(self.s.last_auth, "Bearer test-token")

    def test_date_header_is_parsed(self):
        self.s.behaviour(status=200, body={})
        result = self.client.poll(2.0)
        self.assertIsNotNone(result.work.dispatched_at)
        self.assertAlmostEqual(result.work.dispatched_at, time.time(), delta=5)

    def test_204_is_empty_not_failure(self):
        self.s.behaviour(status=204)
        result = self.client.poll(2.0)
        self.assertTrue(result.empty)
        self.assertIsNone(result.work)

    def test_401_is_unauthorized(self):
        self.s.behaviour(status=401)
        result = self.client.poll(2.0)
        self.assertTrue(result.unauthorized)

    def test_500_is_gone(self):
        self.s.behaviour(status=500)
        result = self.client.poll(2.0)
        self.assertTrue(result.gone)

    def test_empty_body_is_empty(self):
        """A 200 with no body means what 204 means: nothing to do."""
        self.s.behaviour(status=200, body=None)
        self.assertTrue(self.client.poll(2.0).empty)

    def test_unreadable_body_is_gone_not_empty(self):
        """Garbled JSON is a failure, not "no work".

        The distinction matters: treating it as empty would re-poll silently
        and the dispatch would be lost with no trace.
        """
        with _RawServer(b'{"key": "k1", broken') as raw:
            client = Server(raw.url, "t")
            result = client.poll(2.0)
            self.assertTrue(result.gone)
            self.assertFalse(result.empty)

    def test_a_dead_server_is_gone(self):
        self.s.stop()
        client = Server("http://127.0.0.1:1", "t")
        result = client.poll(0.3)
        self.assertTrue(result.gone)


class TestPost(unittest.TestCase):
    def setUp(self):
        self.s = _Server()
        self.client = Server(self.s.url, "test-token")

    def tearDown(self):
        self.s.stop()

    def test_200_is_accepted(self):
        self.s.behaviour(status=200)
        self.assertTrue(self.client.post({"key": "k"}).accepted)

    def test_409_is_expired(self):
        self.s.behaviour(status=409)
        self.assertTrue(self.client.post({"key": "k"}).expired)

    def test_401_is_unauthorized(self):
        self.s.behaviour(status=401)
        self.assertTrue(self.client.post({"key": "k"}).unauthorized)

    def test_500_is_failure(self):
        self.s.behaviour(status=500)
        self.assertTrue(self.client.post({"key": "k"}).failed)

    def test_the_body_arrives_intact(self):
        self.s.behaviour(status=200)
        payload = {"evaluationId": "e1", "key": "k1", "ok": True,
                   "outcome": {"result": "a_win", "note": "五连"}}
        self.client.post(payload)
        self.assertEqual(self.s.last_body, payload)
        self.assertEqual(self.s.last_auth, "Bearer test-token")


class _RawHandler(BaseHTTPRequestHandler):
    """Sends whatever bytes it was told to, with a 200."""

    body = b""
    status = 200

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response_only(self.status)
        self.send_header("Server", "test")
        self.send_header("Date", email.utils.formatdate(usegmt=True))
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)


class _RawServer:
    def __init__(self, body: bytes, status: int = 200):
        handler = type("H", (_RawHandler,), {"body": body, "status": status})
        self.httpd = HTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestDateParsing(unittest.TestCase):
    """The clock calibration, on its own.

    A wrong `Date` conversion is not a visible failure -- it makes every
    wall_killed result arrive late, which looks like a server problem.
    """

    def test_parses_an_rfc1123_date(self):
        when = email.utils.formatdate(usegmt=True)
        parsed = server_mod._parse_date(when)
        self.assertAlmostEqual(parsed, time.time(), delta=5)

    def test_missing_header_is_none(self):
        self.assertIsNone(server_mod._parse_date(None))
        self.assertIsNone(server_mod._parse_date(""))

    def test_garbage_is_none_not_an_exception(self):
        for bad in ("not a date", "Mon, 99 Xxx 9999", "???"):
            self.assertIsNone(server_mod._parse_date(bad), bad)


if __name__ == "__main__":
    unittest.main()