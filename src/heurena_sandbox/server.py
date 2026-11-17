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

    def poll(self, timeout_s: float = config.POLL_READ_TIMEOUT_S) -> PollResult:
        """One long-poll attempt.

        200 with a body -> work. 204 -> empty (server had nothing). 401 ->
        unauthorized. Anything else, a timeout, or a connection error -> gone.
        The caller decides what to do about each.
        """
        request = urllib.request.Request(
            f"{self._base}/api/sandbox/work",
            headers=self._headers(),
            method="GET")

        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                date = response.headers.get(DATE_HEADER)
                raw = response.read()
                if not raw:
                    return PollResult(empty=True)
                try:
                    body = json.loads(raw)
                except ValueError:
                    return PollResult(gone=True)     # unreadable is not empty
                return PollResult(work=Work(body=body, dispatched_at=_parse_date(date)))

        except urllib.error.HTTPError as e:
            if e.code == 204:
                return PollResult(empty=True)
            if e.code == 401:
                return PollResult(unauthorized=True)
            return PollResult(gone=True)
        except (urllib.error.URLError, TimeoutError, OSError):
            return PollResult(gone=True)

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