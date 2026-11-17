"""Talking to the server: long poll, post result, and the backoff between.

Standard library only. The three things we need are a GET with headers, a POST
of JSON, and reading a status code and one response header -- `urllib` does
all of it, and a dependency tree would make "start the judging host" mean
"provision a Python environment" on a machine that is supposed to be switched
on and left alone.

The one non-obvious job here is the clock. The evaluation wall clock has to
start when the *server* dispatched the task, not when we received it, or our
deadline is one network hop later than the server's key expiry and every
`wall_killed` result arrives too late to be accepted. The `Date` header is
what tells us the server's idea of "now" (N9).
"""

from __future__ import annotations

import email.utils
import json
import select
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from . import config

#: Header carrying the server's clock. Second granularity, which is plenty
#: against a wall clock measured in tens of seconds.
DATE_HEADER = config.DATE_HEADER


@dataclass(frozen=True)
class Work:
    """A `/work` response that arrived with a task in it."""

    body: object
    dispatched_at: float | None
    """"Server's `Date` as a unix timestamp, or None if it was absent.

    Passed through without interpretation: whether to trust it is a decision
    for whoever computes the deadline.
    """


class PollResult:
    """What one poll produced. Exactly one of the three is true."""

    __slots__ = ("work", "empty", "unauthorized", "gone")

    def __init__(self, *, work=None, empty=False, unauthorized=False, gone=False):
        self.work = work
        self.empty = empty
        self.unauthorized = unauthorized
        self.gone = gone

    def __repr__(self) -> str:
        if self.work is not None:
            return "PollResult(work)"
        if self.empty:
            return "PollResult(empty)"
        if self.unauthorized:
            return "PollResult(unauthorized)"
        return "PollResult(gone)"


class PostResult:
    """What one `/result` POST produced."""

    __slots__ = ("accepted", "expired", "unauthorized", "failed")

    def __init__(self, *, accepted=False, expired=False, unauthorized=False, failed=False):
        self.accepted = accepted
        self.expired = expired
        self.unauthorized = unauthorized
        self.failed = failed

    def __repr__(self) -> str:
        for name in ("accepted", "expired", "unauthorized", "failed"):
            if getattr(self, name):
                return f"PostResult({name})"
        return "PostResult(?)"


class Server:
    """The server's HTTP surface.

    No retrying in here: the caller owns the loop, because how many times to
    retry a long poll and how many times to retry a result are different
    questions with different consequences. This class does one attempt and
    reports what happened.
    """

    def __init__(self, base_url: str, token: str):
        self._base = base_url.rstrip("/")
        self._token = token

    # --- work -------------------------------------------------------------

    def poll(self, timeout_s: float = config.POLL_READ_TIMEOUT_S,
             should_stop=None) -> PollResult:
        """One long-poll attempt.

        200 with a body -> work. 204 -> empty (server had nothing). 401 ->
        unauthorized. Anything else, a timeout, or a connection error -> gone.
        The caller decides what to do about each.

        **`should_stop` makes the hold interruptible.** The server holds this
        request for up to 30 seconds, and `urlopen` has no way to notice a
        shutdown signal while it waits -- which would make Ctrl-C on an idle
        sandbox take the better part of a minute to take effect. With a
        callback, the wait is done in slices, and a stop in the middle returns
        `gone` with the connection dropped: the in-flight poll is abandoned,
        which is exactly right, because nobody is listening for the answer.

        `urllib` cannot do this, so the request is written against
        `http.client` directly. That is the cost of an interruptible hold; the
        rest of the method is the same three-way interpretation.
        """
        import http.client
        import socket as socket_mod
        from urllib.parse import urlsplit

        parts = urlsplit(self._base)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "https" else 80)
        path = (parts.path or "") + "/api/sandbox/work"

        conn_class = (http.client.HTTPSConnection if parts.scheme == "https"
                      else http.client.HTTPConnection)

        # Connect with a short timeout, then lengthen it for the read.
        #
        # This is not premature optimisation of an unlikely case. On some
        # hosts -- WSL against a port with nothing listening is one -- the
        # connect does not fail fast, it stalls until the timeout expires. If
        # that timeout were the poll window, a shutdown would wait 35 seconds
        # before the loop noticed, and `conn.sock` is None until the connect
        # returns, so there is no socket to select on in the meantime.
        conn = conn_class(host, port, timeout=config.CONNECT_TIMEOUT_S)

        try:
            conn.connect()
            if should_stop is not None and should_stop():
                return PollResult(gone=True)

            conn.request("GET", path, headers=self._headers())
            if conn.sock is not None:
                conn.sock.settimeout(timeout_s)

            deadline = time.monotonic() + timeout_s
            sock = conn.sock

            if should_stop is not None and sock is not None:
                # Wait for the response headers in slices so a stop can land.
                while True:
                    if should_stop():
                        return PollResult(gone=True)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return PollResult(gone=True)
                    ready, _, _ = select.select(
                        [sock], [], [], min(config.SELECT_TICK_S, remaining))
                    if ready:
                        break

            response = conn.getresponse()
            date = response.getheader(DATE_HEADER)
            raw = response.read()

            if response.status == 204:
                return PollResult(empty=True)
            if response.status == 401:
                return PollResult(unauthorized=True)
            if response.status != 200:
                return PollResult(gone=True)
            if not raw:
                return PollResult(empty=True)

            try:
                body = json.loads(raw)
            except ValueError:
                return PollResult(gone=True)     # unreadable is not empty

            return PollResult(work=Work(body=body, dispatched_at=_parse_date(date)))

        except (OSError, http.client.HTTPException, TimeoutError,
                socket_mod.timeout):
            return PollResult(gone=True)
        finally:
            try:
                conn.close()
            except Exception:                   # noqa: BLE001
                pass

    # --- result -----------------------------------------------------------

    def post(self, payload: dict) -> PostResult:
        """One `/result` attempt.

        200 -> accepted. 409 -> the key expired; the result is to be dropped.
        401 -> unauthorized. Anything else -> failed, worth retrying.
        """
        data = json.dumps(payload).encode()
        request = urllib.request.Request(
            f"{self._base}/api/sandbox/result",
            data=data,
            headers=self._headers({"Content-Type": "application/json"}),
            method="POST")

        try:
            with urllib.request.urlopen(
                    request, timeout=config.POLL_READ_TIMEOUT_S) as response:
                response.read()
                return PostResult(accepted=True)
        except urllib.error.HTTPError as e:
            if e.code == 409:
                return PostResult(expired=True)
            if e.code == 401:
                return PostResult(unauthorized=True)
            return PostResult(failed=True)
        except (urllib.error.URLError, TimeoutError, OSError):
            return PostResult(failed=True)

    # --- headers ----------------------------------------------------------

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self._token}"}
        if extra:
            headers.update(extra)
        return headers


def _parse_date(value: str | None) -> float | None:
    """The server's `Date` header as a unix timestamp, or None.

    Never raises. A missing or malformed header is a fact to report, not a
    reason to fail: the caller falls back to starting the clock now, which is
    the old (slightly too generous) behaviour, and can say so in a log line.
    """
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def backoff_delays():
    """The retry schedule, as one sequence: 1, 2, 4, 8, 16 seconds."""
    return config.RETRY_DELAYS_S