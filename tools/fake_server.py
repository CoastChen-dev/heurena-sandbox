#!/usr/bin/env python3
"""A stand-in server, for exercising the sandbox end to end.

Implements the two endpoints for real -- long poll with a hold, and result
collection with the 409-on-expiry rule -- then dispatches a scripted sequence
of evaluations and prints what came back.

    sudo python3 tools/fake_server.py --scenario happy

It is a harness, not a server: no accounts, no rating, no queue. One sandbox,
one dispatch at a time, and the packages come from `tests/fixtures`.

Scenarios, in the order they are worth running:

  happy            a game plays out and a winner is reported
  crash            the judge dies; the server hears why
  wall             the judge hangs; the wall clock fires
  no-finish        the judge exits cleanly without deciding
  bad-json         the judge sends something that is not a request
  bad-utf8         the judge sends a request with invalid bytes in it
  too-many-players the judge asks for one player more than it was given
  player-violation the player violates the line protocol
  all              every scenario above, one after another

**The 409-on-expiry rule has no scenario of its own**, because it needs a
different server clock rather than a different judge. Pass `--grace -100` and
every result arrives expired:

    sudo python3 tools/fake_server.py --scenario happy --grace -100
      409     key-happy                      # sandbox logs "result dropped"

That is verified and is the whole end-to-end check for the drop path. The
status-code interpretation is unit-tested separately
(`tests/test_server.py::test_409_is_expired`).
"""

from __future__ import annotations

import argparse
import email.utils
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SANDBOX_ROOT = os.path.dirname(HERE)
FIXTURES = os.path.join(SANDBOX_ROOT, "tests", "fixtures")


# --- scripted packages -----------------------------------------------------


def _fixture_files(*names: str) -> dict[str, str]:
    files = {}
    for name in names:
        with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
            files[name] = f.read()
    return files


#: Fallback player source, for the scenarios whose judge never spawns anyone
#: (or spawns only to watch it fail). The two scenarios that play a real game
#: supply the fixture players instead -- see `_players`.
_PLAYER_SOURCE = {
    "a": "import sys\nfor line in sys.stdin:\n    print('1 1', flush=True)\n",
    "b": "import sys\nfor line in sys.stdin:\n    print('1 2', flush=True)\n",
}

#: A player that writes half a line and stops. `player-violation` is exactly
#: the case where the judge's `read_line` must notice that.
_VIOLATING_PLAYER = (
    "import sys, time\n"
    "sys.stdout.write('partial')\n"
    "sys.stdout.flush()\n"
    "time.sleep(0.2)\n"
)


def _players(name: str, sides: str = "ab") -> dict:
    """The dispatch's per-side source (contract §1.3).

    `spawn(side)` takes only a name now, so the source arrives here or not at
    all. `happy` uses the real fixture players because the fixture judge plays
    them against each other; everything else just needs something that starts.
    """
    if name == "happy":
        source = _fixture_files("player_black.py", "player_white.py")
        pair = {"a": source["player_black.py"], "b": source["player_white.py"]}
    elif name == "player-violation":
        pair = {"a": _VIOLATING_PLAYER, "b": _PLAYER_SOURCE["b"]}
    else:
        pair = _PLAYER_SOURCE

    return {side: {"source": pair[side], "language": "python",
                   "modelRef": None, "resources": []}
            for side in sides}


def _package(name: str) -> dict[str, str]:
    """The files for a scenario.

    A scenario either uses the real fixture judge or a two-line judge written
    here, and which one it uses is the point: the small ones isolate one
    failure path, the fixture one proves the whole pipeline.
    """
    if name == "happy":
        # Judge only. The players are source on the dispatch now, not files in
        # the pack -- a pack that still shipped them would be copying them into
        # every evaluation directory for nothing.
        return _fixture_files("judge.py")

    if name == "crash":
        return {"judge.py":
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "print('starting up', file=sys.stderr, flush=True)\n"
                "raise SystemExit('THE_ACTUAL_ERROR')\n"}

    if name == "wall":
        return {"judge.py":
                "#!/usr/bin/env python3\n"
                "import time\n"
                "print('hanging', flush=True)\n"
                "time.sleep(600)\n"}

    if name == "no-finish":
        return {"judge.py":
                "#!/usr/bin/env python3\n"
                "print('done, but forgot to finish')\n"}

    if name == "bad-json":
        return {"judge.py":
                "#!/usr/bin/env python3\n"
                "import os, socket, time\n"
                "path = os.environ['HEURENA_SOCKET']\n"
                "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
                "s.connect(path)\n"
                "s.sendall(b'this is not json\\n')\n"
                "time.sleep(0.2)\n"
                "s.sendall(b'{\"id\":1,\"op\":\"finish\","
                "\"outcome\":{\"result\":\"a_win\"}}\\n')\n"
                "time.sleep(0.5)\n"}

    if name == "bad-utf8":
        return {"judge.py":
                "#!/usr/bin/env python3\n"
                "import os, socket, time\n"
                "path = os.environ['HEURENA_SOCKET']\n"
                "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
                "s.connect(path)\n"
                "s.sendall(b'{\"id\":1,\"op\":\"\\xff\\xfe\"}\\n')\n"
                "time.sleep(0.2)\n"
                "s.sendall(b'{\"id\":2,\"op\":\"finish\","
                "\"outcome\":{\"result\":\"b_win\"}}\\n')\n"
                "time.sleep(0.5)\n"}

    if name == "too-many-players":
        # Three `spawn` calls against a dispatch that allows two. The third
        # has to be refused by the driver, not by this script -- the point is
        # that `maxPlayers` is enforced where the boxes are.
        return {"judge.py":
                "#!/usr/bin/env python3\n"
                "from rpc_client import Sandbox, SandboxError\n"
                "box = Sandbox()\n"
                "box.spawn('a')\n"
                "box.spawn('b')\n"
                "try:\n"
                "    box.spawn('c')\n"
                "except SandboxError as e:\n"
                "    box.finish({'result': 'refused', 'reason': getattr(e, 'reason', '')"
                " or str(e)})\n"
                "else:\n"
                "    box.finish({'result': 'should_not_happen'})\n"}

    if name == "player-violation":
        return {"judge.py":
                "#!/usr/bin/env python3\n"
                "from rpc_client import Sandbox, Violation\n"
                "box = Sandbox()\n"
                "p = box.spawn('a')\n"
                "p.write('go\\n')\n"
                "try:\n"
                "    p.read_line(max_bytes=1024)\n"
                "except Violation as v:\n"
                "    box.finish({'result': 'violation', 'kind': v.kind})\n"
                "else:\n"
                "    box.finish({'result': 'no_violation'})\n"}

    raise SystemExit(f"unknown scenario {name!r}")


#: How many players each scenario's dispatch allows. `maxPlayers` is validated
#: against the dispatch, so a scenario that wants a third `spawn` refused must
#: still declare room for the two it makes first.
PLAYER_COUNT = {
    "happy": 2,
    "crash": 1,
    "wall": 1,
    "no-finish": 1,
    "bad-json": 1,
    "bad-utf8": 1,
    "too-many-players": 2,
    "player-violation": 1,
}

SCENARIOS = {
    "happy":            dict(wall_ms=20000, mem_mb=512, max_players=2),
    "crash":            dict(wall_ms=20000, mem_mb=512, max_players=1),
    "wall":             dict(wall_ms=1500,  mem_mb=512, max_players=1),
    "no-finish":        dict(wall_ms=20000, mem_mb=512, max_players=1),
    "bad-json":         dict(wall_ms=20000, mem_mb=512, max_players=1),
    "bad-utf8":         dict(wall_ms=20000, mem_mb=512, max_players=1),
    "too-many-players": dict(wall_ms=20000, mem_mb=512, max_players=2),
    "player-violation": dict(wall_ms=20000, mem_mb=512, max_players=1),
}


# --- the server ------------------------------------------------------------


class Task:
    def __init__(self, name: str):
        spec = SCENARIOS[name]
        self.name = name
        self.key = f"key-{name}"
        self.evaluation_id = f"eval-{name}"
        self.files = _package(name)
        self.entry = "judge.py"
        self.wall_ms = spec["wall_ms"]
        self.mem_mb = spec["mem_mb"]
        self.max_players = spec["max_players"]
        self.sides = "ab"[:PLAYER_COUNT[name]]
        #: The evaluation's outer clock, which is what the server's key window
        #: is measured against. Kept on the task so `do_POST` reads the same
        #: number the dispatch carried.
        self.evaluation_wall_ms = 2 * max(self.wall_ms, 2000) + 30000

    def envelope(self) -> dict:
        """The `/work` payload, in the shape `validate` accepts (contract §1.1).

        It used to carry `files`/`entry`/`killLimits` at the top level, and
        every scenario failed with "judge is missing or not an object" from the
        day `validate` was rewritten to the per-side shape. Nothing caught it
        because this harness is run by hand, not by `unittest discover` --
        which is the reason `run_scenarios.sh` is in the README's test list.
        """
        return {
            "evaluationId": self.evaluation_id,
            "key": self.key,
            "judge": {"entry": self.entry, "files": self.files},
            "players": _players(self.name, self.sides),
            "limits": {
                "cpuMs": 2000,
                # `cpuMs <= wallMs` is validated (contract §1.2): a process
                # cannot use more CPU than elapsed time, so the `wall` scenario
                # -- whose whole point is a 1.5 s clock -- would be rejected at
                # validation instead of reaching the clock it is testing.
                "wallMs": max(self.wall_ms, 2000),
                "playerMemMb": 256,
                "procLimit": 4,
            },
            "judgeMemMb": 64,
            # Must be greater than 2 x limits.wallMs (contract §1.2), or a
            # hung player is killed by the outer clock before its own limit
            # can name it -- and every `wall` scenario would report the wrong
            # reason.
            "evaluationWallMs": self.evaluation_wall_ms,
            "maxPlayers": self.max_players,
        }


class State:
    def __init__(self, names: list[str], hold_s: float, grace_s: float):
        self.lock = threading.Lock()
        self.queue = [Task(n) for n in names]
        self.by_key = {t.key: t for t in self.queue}
        self.hold_s = hold_s
        self.grace_s = grace_s

        self.token = ""
        self.dispatched: dict[str, float] = {}
        self.results: list[tuple[str, dict]] = []
        self.expired: list[dict] = []
        self.unauthorized = 0
        self.polls = 0

    def take(self) -> Task | None:
        with self.lock:
            if not self.queue:
                return None
            task = self.queue.pop(0)
            self.dispatched[task.key] = time.time()
            return task


def make_handler(state: State):
    """The two endpoints.

    `Date` is sent on every response: that header is what the sandbox uses to
    start the evaluation's wall clock at the moment of dispatch rather than at
    the moment of receipt.
    """

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _authorized(self) -> bool:
            ok = self.headers.get("Authorization") == f"Bearer {state.token}"
            if not ok:
                with state.lock:
                    state.unauthorized += 1
            return ok

        def do_GET(self):
            if self.path != "/api/sandbox/work":
                return self._send(404, None)
            if not self._authorized():
                return self._send(401, None)

            with state.lock:
                state.polls += 1

            deadline = time.time() + state.hold_s
            while time.time() < deadline:
                task = state.take()
                if task is not None:
                    return self._send(200, task.envelope())
                time.sleep(0.02)
            return self._send(204, None)

        def do_POST(self):
            if self.path != "/api/sandbox/result":
                return self._send(404, None)
            if not self._authorized():
                return self._send(401, None)

            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._send(400, None)

            key = body.get("key", "")
            with state.lock:
                dispatched_at = state.dispatched.get(key)
                task = state.by_key.get(key)

            if dispatched_at is None or task is None:
                with state.lock:
                    state.expired.append(body)
                return self._send(409, None)

            # A result older than the key's window is refused. The window is
            # the **evaluation's** clock, not a player's: a whole evaluation
            # legitimately runs for `evaluationWallMs` (players get `wallMs`
            # each, and the judge's overhead is on top). Measuring against
            # `wallMs` made the `wall` scenario -- whose player clock is short
            # and whose evaluation clock is not -- arrive a few seconds late
            # and get 409'd, which looked like a sandbox bug and was a
            # harness bug.
            window = task.evaluation_wall_ms / 1000.0 + state.grace_s
            if time.time() - dispatched_at > window:
                with state.lock:
                    state.expired.append(body)
                return self._send(409, None)

            with state.lock:
                state.results.append((key, body))
            return self._send(200, None)

        def _send(self, status: int, body):
            payload = b"" if body is None else json.dumps(body).encode()
            # send_response_only, not send_response: the latter injects its own
            # Date header, and the client would then see two -- possibly the
            # wrong one, which silently shifts every evaluation's wall clock.
            self.send_response_only(status)
            self.send_header("Server", "fake-heurena")
            self.send_header("Date", email.utils.formatdate(usegmt=True))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

    return Handler


# --- driving the sandbox ---------------------------------------------------


def run(names: list[str], *, hold_s: float = 1.0, grace_s: float = 30.0,
        timeout_s: float = 120.0, verbose: bool = False,
        use_installed: bool = False) -> int:
    """Drive the sandbox through every scenario.

    `use_installed` launches `/usr/local/bin/heurena-sandbox` with no
    PYTHONPATH instead of `python -m heurena_sandbox` against the source tree.
    Both are worth having: the source form is what a developer iterating on a
    module wants, and the installed form is the only one that proves the thing
    an operator runs actually works. They import different files -- the
    installed copy under site-packages -- so passing one says nothing about
    the other.
    """
    state = State(names, hold_s=hold_s, grace_s=grace_s)
    state.token = os.environ["HEURENA_TEST_TOKEN"]

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    env = dict(os.environ)
    env["HEURENA_TOKEN_FILE"] = env["HEURENA_TEST_TOKEN_FILE"]
    if use_installed:
        env.pop("PYTHONPATH", None)
        argv = ["/usr/local/bin/heurena-sandbox"]
    else:
        env["PYTHONPATH"] = os.path.join(SANDBOX_ROOT, "src")
        argv = [sys.executable, "-m", "heurena_sandbox"]

    sandbox = subprocess.Popen(
        argv + ["--server-url", f"http://127.0.0.1:{port}",
                "--token-file", env["HEURENA_TEST_TOKEN_FILE"],
                "--lock-file", f"/tmp/hs-fake-{os.getpid()}.lock",
                "--tmp-root", "/tmp/heurena",
                "--log-level", "debug" if verbose else "info"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True)

    lines: list[str] = []

    def drain():
        for line in sandbox.stdout:
            lines.append(line.rstrip())

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()

    try:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            with state.lock:
                done = len(state.results) + len(state.expired)
            if done >= len(names):
                break
            if sandbox.poll() is not None:
                break
            time.sleep(0.05)
    finally:
        sandbox.terminate()
        try:
            sandbox.wait(timeout=10)
        except subprocess.TimeoutExpired:
            sandbox.kill()
            sandbox.wait()
        reader.join(2)
        httpd.shutdown()
        httpd.server_close()

    return report(state, lines)


def report(state: State, lines: list[str]) -> int:
    with state.lock:
        results = list(state.results)
        expired = list(state.expired)
        polls = state.polls
        unauthorized = state.unauthorized

    print(f"\n  polls {polls}   results {len(results)}   "
          f"expired {len(expired)}   unauthorized {unauthorized}")

    if not results:
        print("  NO RESULTS")
    for key, body in results:
        name = key.replace("key-", "")
        if body.get("ok"):
            outcome = json.dumps(body.get("outcome"), ensure_ascii=False)
            print(f"  ok      {name:<18} {outcome}")
        else:
            error = body.get("error") or {}
            detail = (error.get("detail") or "").replace("\n", " ⏎ ")
            if len(detail) > 90:
                detail = detail[:87] + "..."
            print(f"  {error.get('kind','?'):<18} {name:<18} {detail}")

    for body in expired:
        print(f"  409     {body.get('key')}")

    if not results and not expired:
        print("\n  sandbox output:")
        for line in lines[-30:]:
            print("   ", line)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", action="append", default=[],
                        help="one scenario name, repeatable (default: a standard set)")
    parser.add_argument("--all", action="store_true", help="every scenario")
    parser.add_argument("--hold", type=float, default=1.0,
                        help="how long to hold a poll with nothing to give (default 1)")
    parser.add_argument("--grace", type=float, default=30.0,
                        help="how long past its wall clock a key still accepts a "
                             "result (default 30). A negative value makes every "
                             "result arrive expired, which is how the 409 path "
                             "gets exercised: --grace -100")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="give up after this many seconds (default 120)")
    parser.add_argument("--verbose", action="store_true", help="sandbox at debug")
    parser.add_argument("--installed", action="store_true",
                        help="run /usr/local/bin/heurena-sandbox with no PYTHONPATH "
                             "instead of the source tree; proves ./install.sh worked")
    args = parser.parse_args()

    if args.all:
        names = list(SCENARIOS)
    elif args.scenario:
        names = args.scenario
    else:
        names = ["happy", "crash", "wall", "no-finish", "bad-json"]

    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        parser.error(f"unknown scenario(s): {', '.join(unknown)}")

    if not os.environ.get("HEURENA_TEST_TOKEN"):
        print("set HEURENA_TEST_TOKEN and HEURENA_TEST_TOKEN_FILE first; see "
              "tools/run_scenarios.sh", file=sys.stderr)
        return 2

    return run(names, hold_s=args.hold, grace_s=args.grace,
               timeout_s=args.timeout, verbose=args.verbose,
               use_installed=args.installed)


if __name__ == "__main__":
    sys.exit(main())