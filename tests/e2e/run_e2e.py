#!/usr/bin/env python3
"""Real problem packs, real players, and the 2026-11-23 outage shape.

The rest of the suite proves the sandbox handles a protocol. This proves it
runs the actual gomoku pack from the Heurena repository -- real judge, real
renju rules, real players under real cgroups -- and that the polling fix works
against a server that is down first and up later.

Why a separate runner rather than more unittest cases: every case here needs
root, cgroups and unisolate, takes seconds, and spawns real processes. Mixing
them into `tests/` would make the ordinary 17-second suite depend on root.

    sudo python3 tests/e2e/run_e2e.py            # everything
    sudo python3 tests/e2e/run_e2e.py --only recovery
    sudo python3 tests/e2e/run_e2e.py --verbose

What is asserted, per case, is the **verdict** the real judge produced and
posted back -- not just "a result arrived". A judge that reports the wrong
outcome is a failure even if the HTTP exchange looked perfect.

The pack is read from `--pack` (default: the Heurena repository next to this
one). It is not copied into this repository: the two projects are separate,
and the pack is data that belongs to the platform.
"""

from __future__ import annotations

# --- RETIRED alongside unisolate -------------------------------------------
#
# This harness drives the old `/work` payload (`files` + `entry` +
# `killLimits`) against the old spawn interface (`files`/`command`/`limits`).
# Both are gone: validate rejects the payload shape and `spawn` rejects those
# three arguments. The real-pipeline coverage it existed for now lives in
# `tests/test_e2e.py` (which uses the current payload and real isolate) and in
# `tools/play_one_game.py` (which prints a full game).
#
# Kept for the case list, not for running -- the six scenarios are still the
# right scenarios, and a real-pack harness against the new payload is worth
# building when team D's packs are converted.
#
# Failing loudly beats a KeyError on `totalMemoryMb` twenty seconds in.
import sys as _sys


# --- the original harness follows -----------------------------------------

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SANDBOX_ROOT = os.path.dirname(os.path.dirname(HERE))
PLAYERS = os.path.join(HERE, "players")

DEFAULT_PACK = os.environ.get(
    "HEURENA_PACK",
    "/mnt/d/Fatalis/Projects/Heurena/server/problems/gomoku")

#: The judge wants 10 s CPU per player; give the fast players a lot less so a
#: runaway one is caught in seconds rather than half a minute.
PLAYER_LIMITS = {"cpuMs": 4000, "wallMs": 15000, "memMb": 256, "procLimit": 8}


class Pack:
    """One problem pack, read the way the server reads it."""

    def __init__(self, directory: str):
        self.directory = directory
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            self.meta = json.load(f)
        self.files: dict[str, str] = {}
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            if name == "meta.json" or not os.path.isfile(path):
                continue
            if name.endswith(".pyc"):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                self.files[name] = f.read()
        self.files["heurena.json"] = json.dumps({"seed": "e2e-seed"})

    def entry(self) -> str:
        return self.meta["judge"]

    def limits(self) -> dict:
        # Same rule as the server (E9): the evaluation gets twice the pack's
        # estimate, and the pack's declared memory.
        return {"wallMs": 2 * self.meta["estimatedDurationMs"],
                "memMb": self.meta["totalMemoryMb"]}

    def max_players(self) -> int:
        return 2


def player(name: str) -> str:
    with open(os.path.join(PLAYERS, name), encoding="utf-8") as f:
        return f.read()


# --- the fake server -------------------------------------------------------


class Case:
    """One dispatch: the pack, two player programs, and what is expected.

    `down_s` is an outage the server serves before this case: every poll is
    503 for that long, which is what puts the sandbox into backoff.

    `serve_after_s` delays the moment this case becomes claimable *within a
    poll that is already being held*. It is the 2026-11-23 mechanism: the
    server was holding a request, a game was created behind it, and the answer
    went to a socket the client had already abandoned. With the old 3-second
    retry window the client is gone before `serve_after_s` and never gets the
    work; with the fix it is still connected and does.
    """

    def __init__(self, name: str, a: str, b: str, *, expect: dict,
                 down_s: float = 0.0, serve_after_s: float = 0.0):
        self.name = name
        self.a = a
        self.b = b
        self.expect = expect
        self.down_s = down_s
        self.serve_after_s = serve_after_s


#: Hold the poll this long before answering 204. **Must exceed the old
#: sandbox's 3-second retry window for the outage case to mean anything.** The
#: real server holds 30 s; 5 s is the smallest value that reproduces the
#: 2026-11-23 failure, and it was measured: with a 2-second hold the pre-fix
#: sandbox recovers, because its 3-second read timeout is longer than the hold.
#: A fake server that answers faster than the client's timeout cannot test the
#: timeout at all.
POLL_HOLD_S = 5.0


class State:
    def __init__(self, pack: Pack, cases: list[Case]):
        self.pack = pack
        self.cases = cases
        self.lock = threading.Lock()
        #: How many cases may be handed out. The sandbox runs evaluations
        #: concurrently, so without this it would claim every case at once and
        #: the cases could no longer be asserted one at a time. The runner
        #: advances it after each verdict.
        self.allowed = 1
        self.index = 0
        #: True while the server is "down". Every poll is answered 503 and no
        #: case can be handed out. 503 rather than a refused connection on
        #: purpose: a refusal fails at `connect()`, a different branch of the
        #: client, while the 2026-11-23 failure was a *hold that outlived the
        #: client's read timeout* -- the request reached the server.
        self.outage = False
        #: A dispatch that must not be visible until this many seconds into
        #: the poll holding it. See `Case.serve_after_s`.
        self.serve_gate = 0.0
        self.poll_started = 0.0
        self.results: list[tuple[str, dict]] = []
        self.expired: list[dict] = []
        self.polls = 0
        self.outage_polls = 0

    def take(self):
        with self.lock:
            if self.outage or self.index >= min(self.allowed, len(self.cases)):
                return None
            if self.serve_gate:
                # A gated case waits inside the hold. The gate is measured
                # from the start of the poll that will serve it, so the answer
                # lands at a known point in the client's window either way.
                if time.time() - self.poll_started < self.serve_gate:
                    return None
            case = self.cases[self.index]
            self.index += 1
        files = dict(self.pack.files)
        files["player_a.py"] = player(case.a)
        files["player_b.py"] = player(case.b)
        return {
            "evaluationId": case.name,
            "key": f"key-{case.name}",
            "files": files,
            "entry": self.pack.entry(),
            "killLimits": self.pack.limits(),
            "maxPlayers": self.pack.max_players(),
        }


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, code, body=None):
            payload = b"" if body is None else json.dumps(body).encode()
            self.send_response_only(code)
            self.send_header("Server", "e2e")
            self.send_header("Date", time.strftime("%a, %d %b %Y %H:%M:%S GMT",
                                                   time.gmtime()))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def do_GET(self):
            if self.path != "/api/sandbox/work":
                return self._send(404)
            with state.lock:
                state.polls += 1
                # The outage: 503 and no work, until the runner lifts it. The
                # sandbox has to fall into backoff, and then has to come back
                # on its own -- the 2026-11-23 failure was that it did not.
                if state.outage:
                    state.outage_polls += 1
                    down = True
                else:
                    down = False
            if down:
                return self._send(503)
            deadline = time.time() + POLL_HOLD_S
            with state.lock:
                state.poll_started = time.time()
            while time.time() < deadline:
                pack = state.take()
                if pack is not None:
                    return self._send(200, pack)
                time.sleep(0.02)
            return self._send(204)

        def do_POST(self):
            if self.path != "/api/sandbox/result":
                return self._send(404)
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._send(400)
            with state.lock:
                state.results.append((body.get("key", "?"), body))
            return self._send(200, {"ok": True})

    return Handler


# --- running ---------------------------------------------------------------


def run_case(state: State, case: Case, timeout_s: float) -> dict:
    """Dispatch one case and wait for its result.

    Scans every result rather than the last one: cases run concurrently once
    the sandbox has more than one thread free, so two answers can arrive
    between two checks and the second must not hide the first.
    """
    wanted = f"key-{case.name}"
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        with state.lock:
            for key, body in state.results:
                if key == wanted:
                    return body
        time.sleep(0.05)
    return {}


def check(case: Case, body: dict) -> list[str]:
    """Compare the posted outcome against what the case says to expect."""
    problems = []
    if not body:
        return ["no result arrived"]
    if not body.get("ok"):
        return [f"posted a failure: {body.get('error')}"]

    outcome = body.get("outcome") or {}
    for field, want in case.expect.items():
        got = outcome.get(field)
        if callable(want):
            if not want(got):
                problems.append(f"{field}: {got!r} failed the predicate")
        elif got != want:
            problems.append(f"{field}: expected {want!r}, got {got!r}")
    return problems


CASES = [
    # The outage and the mechanism behind 2026-11-23, in one case:
    #
    #   0 s     the sandbox polls; the server answers 503 (down)
    #   8 s     the server comes back -- but the case is gated
    #   ...     a poll starts; the game becomes claimable 4.0 s into that hold
    #
    # 4.0 sits between the OLD retry window (3 s) and the hold (5 s) on
    # purpose. The old code gives up at 3 s, every retry starts a fresh hold,
    # and the work appears each time just after it has gone -- so it never
    # gets in, exactly as on 2026-11-23. The fixed code holds for 35 s and
    # receives it. Measured: pre-fix times out at 108 s with no result; fixed
    # completes in about 20 s.
    #
    # Timing: 8 s down + up to 16 s of backoff sleep + 4 s into the hold.
    Case("recovers-from-outage", "diagonal.py", "first_empty.py",
         expect={"result": lambda r: r in ("a_win", "b_win"),
                 "reason": "five_in_a_row"},
         down_s=8.0, serve_after_s=4.0),

    Case("diagonal-vs-empty", "diagonal.py", "first_empty.py",
         expect={"result": lambda r: r in ("a_win", "b_win"),
                 "reason": "five_in_a_row"}),

    # Two players filling the first empty square in reading order run into the
    # renju foul rules: black builds a forbidden shape long before five. The
    # real judge has to detect it from the real board and name black's loss.
    # (A draw is not reachable this way, and a real `board_full` needs players
    # that steer around forbidden shapes -- not worth a hand-written player.)
    Case("foul-forbidden", "first_empty.py", "first_empty.py",
         expect={"result": lambda r: r in ("a_win", "b_win"),
                 "reason": "foul:forbidden"}),

    Case("garbage-protocol", "garbage.py", "first_empty.py",
         expect={"reason": lambda r: r in ("protocol:unreadable",)
                 or str(r).startswith("protocol"),
                 "result": lambda r: r in ("a_violation", "b_violation")}),

    Case("illegal-move", "repeat_move.py", "first_empty.py",
         expect={"reason": "illegal_move",
                 "result": lambda r: r in ("a_win", "b_win")}),

    # The judge's own comment explains why this cannot be pinned to one word:
    # it kills both players at the end, and whether the already-dead player is
    # reaped first decides between `nonzero_exit` and `killed`. What must hold
    # is that the crash is a loss for that side, and that the evidence reached
    # the outcome block a player would read.
    Case("player-crashes", "crashes.py", "first_empty.py",
         expect={"result": lambda r: r in ("a_violation", "b_violation"),
                 "reason": lambda r: r in ("crashed", "unresponsive")}),

    Case("player-burns-cpu", "burns_cpu.py", "first_empty.py",
         expect={"result": lambda r: r in ("a_violation", "b_violation"),
                 "reason": "limit:cpu"}),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", default=DEFAULT_PACK)
    parser.add_argument("--only", default="")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("needs root, cgroups and unisolate: sudo python3 tests/e2e/run_e2e.py",
              file=sys.stderr)
        return 2
    if not os.path.isdir(args.pack):
        print(f"pack not found: {args.pack}", file=sys.stderr)
        return 2

    pack = Pack(args.pack)
    cases = [c for c in CASES if not args.only or args.only in c.name]
    state = State(pack, cases)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    token = os.urandom(32).hex()
    token_file = f"/tmp/heurena-e2e-{os.getpid()}.token"
    with open(token_file, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    os.chmod(token_file, 0o600)

    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(SANDBOX_ROOT, "src")
    env["HEURENA_TEST_TOKEN"] = token

    sandbox = subprocess.Popen(
        [sys.executable, "-m", "heurena_sandbox",
         "--server-url", f"http://127.0.0.1:{port}",
         "--token-file", token_file,
         "--lock-file", f"/tmp/heurena-e2e-{os.getpid()}.lock",
         "--tmp-root", f"/tmp/heurena-e2e-{os.getpid()}",
         "--log-level", "debug" if args.verbose else "info"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    log: list[str] = []
    threading.Thread(target=lambda: [log.append(l.rstrip())
                                     for l in sandbox.stdout],
                     daemon=True).start()

    failures = 0
    try:
        print(f"pack  {pack.directory}")
        print(f"cases {len(cases)}")
        for position, case in enumerate(cases):
            with state.lock:
                state.allowed = position + 1
            if case.down_s:
                # Start the outage before this case may be claimed, so the
                # first poll it makes meets a dead server.
                with state.lock:
                    state.outage = True
                    state.serve_gate = case.serve_after_s
            started = time.time()
            if case.down_s:
                # Lift the outage mid-wait: the case was already dispatched to
                # the runner, but `take` refuses while `outage` is set, so the
                # sandbox only gets it once the server is back. The failing
                # poll happens first, which is what puts the sandbox in
                # backoff. This is the 2026-11-23 sequence.
                time.sleep(case.down_s)
                with state.lock:
                    state.outage = False
            body = run_case(state, case, args.timeout)
            elapsed = time.time() - started
            if case.down_s:
                with state.lock:
                    down_polls = state.outage_polls
                    state.outage_polls = 0
                    state.serve_gate = 0.0
                print(f"        (server was down; {down_polls} polls answered 503)")
            problems = check(case, body)
            outcome = (body.get("outcome") or {}) if body else {}
            verdict = outcome.get("result", "-")
            reason = outcome.get("reason", "-")
            if problems:
                failures += 1
                print(f"  FAIL  {case.name:<24} {elapsed:5.1f}s  {verdict} / {reason}")
                for p in problems:
                    print(f"        {p}")
            else:
                print(f"  ok    {case.name:<24} {elapsed:5.1f}s  {verdict} / {reason}")
    finally:
        sandbox.terminate()
        try:
            sandbox.wait(timeout=15)
        except subprocess.TimeoutExpired:
            sandbox.kill()
            sandbox.wait()
        httpd.shutdown()
        httpd.server_close()
        for path in (token_file,):
            try:
                os.unlink(path)
            except OSError:
                pass

    print(f"\n{len(cases) - failures}/{len(cases)} cases passed")
    if failures or args.verbose:
        print("\nsandbox output:")
        for line in log[-40:]:
            print("  ", line)
    return 1 if failures else 0


if __name__ == "__main__":
    _sys.stderr.write(
    "run_e2e.py targets the pre-isolate payload and spawn interface, both of "
    "which have been removed. Use tests/test_e2e.py or tools/play_one_game.py.\n")
    raise SystemExit(2)
