"""The retry loop: does it have a way back?

This file exists because it did not, and nothing noticed. A retry poll used a
3-second window against a server that holds for 30; the 204 that ends a retry
could therefore never arrive, and the loop had no other exit. One server
restart in November 2026 left the judging host in backoff until someone
restarted it by hand.

Two kinds of test here, deliberately:

  - **structural**: a fake server records what the retry loop asked for. This
    is the part that fails on the old code, and it fails in milliseconds.
  - **behavioural**: a real socket, a real hold, a real 204. This proves the
    loop recovers, and that a stop lands while a poll is in flight.

`config` values are patched per test so the suite does not spend 30 seconds
per case; the sizes stay in the same relation as production.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import config                      # noqa: E402
from heurena_sandbox.server import Server              # noqa: E402
from heurena_sandbox.supervisor import Supervisor      # noqa: E402


def _supervisor(server) -> Supervisor:
    """A Supervisor wired to whatever server it is given.

    `run()` is not called: it installs signal handlers, starts a watchdog
    process and cleans cgroup trees. `_sleep_backoff` is the unit under test.
    """
    sup = Supervisor(
        token="t" * 16,
        server_url="http://127.0.0.1:1",
        tmp_root=config.TMP_ROOT,
        reserve_mb=1,
        lock=object(),
        log=mock.MagicMock(),
    )
    sup._server = server
    return sup


class _RecordingServer:
    """Records the arguments of every poll.

    `gone_times` polls fail first, then one reports empty -- that is the real
    sequence (five fast retries, then the slow loop, then the server answers).
    """

    def __init__(self, gone_times: int = 0):
        from heurena_sandbox.server import PollResult
        self._PollResult = PollResult
        self.gone_times = gone_times
        self.calls: list[dict] = []

    def poll(self, timeout_s=None, should_stop=None):
        self.calls.append({"timeout_s": timeout_s, "should_stop": should_stop})
        if self.gone_times > 0:
            self.gone_times -= 1
            return self._PollResult(gone=True)
        return self._PollResult(empty=True)


class TestTheWindow(unittest.TestCase):
    """A retry poll must be able to outlive the server's hold.

    This is the assertion that was missing. The constant itself is derived in
    `config` now, so the first test guards the derivation; the others guard
    the retry loop actually using the long window, in both its phases.
    """

    def test_the_read_timeout_exceeds_the_hold(self):
        self.assertGreater(
            config.POLL_READ_TIMEOUT_S, config.POLL_HOLD_S,
            "a poll shorter than the hold can never see the 204 that ends it")

    def _run_backoff(self, server):
        sup = _supervisor(server)
        with mock.patch.object(config, "RETRY_DELAYS_S", (0.01,) * 5), \
             mock.patch.object(config, "SLOW_RETRY_S", 0.0):
            sup._sleep_backoff()
        return sup

    def test_the_fast_retries_use_the_long_window(self):
        # Dies on the last fast retry, so no slow retry runs: this isolates
        # the first loop.
        server = _RecordingServer(gone_times=4)
        self._run_backoff(server)

        self.assertEqual(len(server.calls), 5)
        for call in server.calls:
            self.assertEqual(call["timeout_s"], config.POLL_READ_TIMEOUT_S)
            self.assertGreater(call["timeout_s"], config.POLL_HOLD_S)

    def test_the_slow_retry_uses_the_long_window(self):
        # Dies through the whole fast schedule once, then reports empty at
        # the slow retry: the second loop, which had the same bug.
        server = _RecordingServer(gone_times=5)
        self._run_backoff(server)

        self.assertEqual(len(server.calls), 6)
        for call in server.calls:
            self.assertEqual(call["timeout_s"], config.POLL_READ_TIMEOUT_S)

    def test_the_retry_poll_is_interruptible(self):
        # The long window is only acceptable because a stop can land inside
        # it. Without the callback, Ctrl-C would wait out whatever window the
        # poll was given -- which is why the short window existed at all.
        server = _RecordingServer(gone_times=4)
        sup = self._run_backoff(server)

        for call in server.calls:
            self.assertIsNotNone(call["should_stop"])
            self.assertEqual(call["should_stop"], sup._stop.is_set)


class _HoldHandler(BaseHTTPRequestHandler):
    """204 after holding, like the real `/api/sandbox/work`."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        time.sleep(self.server.hold_s)
        self.send_response_only(204)
        self.send_header("Date", "Thu, 01 Jan 2026 00:00:00 GMT")
        self.send_header("Content-Length", "0")
        self.end_headers()


class _HoldServer:
    def __init__(self, hold_s: float):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HoldHandler)
        self.httpd.hold_s = hold_s
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestRecovery(unittest.TestCase):
    """The loop comes back on its own after the server does."""

    def test_a_retry_ends_when_the_server_answers_204(self):
        # hold 0.5, client window 0.7: the same relation as 30 and 35, small
        # enough to run in half a second. On the pre-fix code the retry used a
        # 3-second window against a 30-second hold, so this case is the one
        # that was unwinnable.
        server = _HoldServer(hold_s=0.5)
        self.addCleanup(server.stop)
        sup = _supervisor(Server(server.url, "token"))

        started = time.monotonic()
        with mock.patch.object(config, "RETRY_DELAYS_S", (0.01,)), \
             mock.patch.object(config, "SLOW_RETRY_S", 30.0), \
             mock.patch.object(config, "POLL_HOLD_S", 0.5), \
             mock.patch.object(config, "POLL_READ_TIMEOUT_S", 0.7):
            sup._sleep_backoff()
        elapsed = time.monotonic() - started

        self.assertFalse(sup._stop.is_set(), "the loop stopped instead of recovering")
        self.assertLess(elapsed, 1.5,
                        "the retry never saw the 204; it fell through to slow retry")

    def test_a_stop_lands_during_a_poll(self):
        # hold 2.0, window 2.5: a stop arriving 0.1 s in must not wait for the
        # hold. SELECT_TICK_S is what bounds this; it is patched smaller here
        # only so the test is quick.
        server = _HoldServer(hold_s=2.0)
        self.addCleanup(server.stop)
        sup = _supervisor(Server(server.url, "token"))

        def stop_later():
            time.sleep(0.1)
            sup._stop.set()

        with mock.patch.object(config, "RETRY_DELAYS_S", (0.05,) * 5), \
             mock.patch.object(config, "SLOW_RETRY_S", 0.05), \
             mock.patch.object(config, "POLL_READ_TIMEOUT_S", 2.5), \
             mock.patch.object(config, "SELECT_TICK_S", 0.05):
            threading.Thread(target=stop_later, daemon=True).start()
            started = time.monotonic()
            sup._sleep_backoff()
            elapsed = time.monotonic() - started

        self.assertTrue(sup._stop.is_set())
        self.assertLess(elapsed, 1.0,
                        "a stop in the middle of a poll waited for the window")


if __name__ == "__main__":
    unittest.main()