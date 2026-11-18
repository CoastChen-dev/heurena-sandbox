#!/usr/bin/env python3
"""A minimal real-enough server, written from the integration report alone.

Purpose: prove that someone who has never read heurena-sandbox's source can
implement the server side from `对接报告.md` §七 and have it work. If this
needs a detail the report does not contain, that is a report bug.

Endpoints:
    GET  /api/sandbox/work    200 task / 204 held-then-empty / 401
    POST /api/sandbox/result  200 accepted / 409 expired / 401

Dispatches exactly one five-in-a-row game, then reports what came back.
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

TOKEN = "integration-test-token-0123456789abcdef"
EVAL_ID = "eval-int-1"
KEY = "key-int-1"

# The five-in-a-row judge: black plays centre-ish, white mirrors.
# Written only against `docs/Judge怎么写.md` and the protocol doc.
JUDGE = r'''#!/usr/bin/env python3
from rpc_client import Sandbox, SandboxError, Violation

LIMITS = {"wallMs": 8000, "cpuMs": 6000, "memMb": 64, "procLimit": 4}

PLAYER = r"""
import sys
n = 0
for line in sys.stdin:
    if line.strip() == "quit":
        break
    # ignore the board, play the nth cell of the diagonal
    print(f"{n} {n}", flush=True)
    n += 1
"""

def main():
    box = Sandbox()
    black = box.spawn(name="black", files={"m.py": PLAYER},
                      command=["python3", "-u", "-I", "m.py"], limits=LIMITS)
    white = box.spawn(name="white", files={"m.py": PLAYER},
                      command=["python3", "-u", "-I", "m.py"], limits=LIMITS)

    board = {}
    for turn in range(4):
        p = black if turn % 2 == 0 else white
        other = white if turn % 2 == 0 else black
        p.write("board\n")
        try:
            line = p.read_line(max_bytes=1024)
        except Violation as v:
            box.finish({"result": "violation", "kind": v.kind})
            return
        if line is None:
            box.finish({"result": "eof", "turn": turn})
            return
        try:
            r, c = (int(x) for x in line.split())
        except ValueError:
            box.finish({"result": "bad_move", "line": line})
            return
        board[(r, c)] = turn % 2

    for p in (black, white):
        p.write("quit\n")
        p.wait()

    box.finish({"result": "black_win", "moves": len(board),
                "reason": "integration probe"})

main()
'''


class State:
    def __init__(self, hold_s: float):
        self.lock = threading.Lock()
        self.pending = [
            {
                "evaluationId": EVAL_ID,
                "key": KEY,
                "files": {"judge.py": JUDGE},
                "entry": "judge.py",
                "killLimits": {"wallMs": 20000, "memMb": 512},
                "maxPlayers": 2,
            }
        ]
        self.dispatched_at = {}
        self.results = []
        self.expired = []
        self.hold_s = hold_s
        self.condition = threading.Condition(self.lock)

    def take(self, hold_s: float):
        """Long poll: return a task, or None after holding."""
        deadline = time.monotonic() + hold_s
        with self.condition:
            while True:
                if self.pending:
                    task = self.pending.pop(0)
                    self.dispatched_at[task["key"]] = time.time()
                    return task
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(remaining)

    def accept(self, body: dict) -> str:
        key = body.get("key")
        with self.lock:
            sent = self.dispatched_at.get(key)
            if sent is None:
                return "unknown"
            if time.time() - sent > 20.0:
                self.expired.append(body)
                return "expired"
            self.results.append(body)
            return "accepted"


STATE: State


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("  [server] " + (fmt % args) + "\n")

    def _auth(self) -> bool:
        got = self.headers.get("Authorization", "")
        if got == f"Bearer {TOKEN}":
            return True
        self._send(401, {"error": "unauthorized"})
        return False

    def _send(self, code: int, body: dict | None):
        # Date must be the dispatch moment, so it is written by hand below.
        # send_response() would inject one of its own and the client might
        # read that instead -- use send_response_only().
        self.send_response_only(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Date", email.utils.formatdate(usegmt=True))
        payload = b"" if body is None else json.dumps(body).encode()
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)
        self.wfile.flush()

    def do_GET(self):
        if self.path != "/api/sandbox/work":
            self._send(404, None)
            return
        if not self._auth():
            return
        task = STATE.take(STATE.hold_s)
        if task is None:
            self._send(204, None)
        else:
            self.log_message("dispatch %s", task["key"])
            self._send(200, task)

    def do_POST(self):
        if self.path != "/api/sandbox/result":
            self._send(404, None)
            return
        if not self._auth():
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        verdict = STATE.accept(body)
        self.log_message("result %s -> %s", body.get("key"), verdict)
        if verdict == "accepted":
            self._send(200, {"ok": True})
        elif verdict == "expired":
            self._send(409, {"error": "key_expired"})
        else:
            self._send(409, {"error": "unknown_key"})
        with STATE.condition:
            STATE.condition.notify_all()


def run_sandbox(server_url: str, token: str, seconds: float) -> subprocess.Popen:
    """Sandbox reads the token from a file, not an argument."""
    token_file = "/tmp/integration-sandbox.token"
    with open(token_file, "w", encoding="utf-8") as f:
        f.write(token)
        f.write(chr(10))
    os.chmod(token_file, 0o600)
    exe = ["heurena-sandbox", "--server-url", server_url,
           "--token-file", token_file]
    return subprocess.Popen(exe, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def main() -> int:
    global STATE
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--seconds", type=float, default=45.0)
    ap.add_argument("--hold", type=float, default=5.0)
    args = ap.parse_args()

    STATE = State(hold_s=args.hold)
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{args.port}"
    print(f"server on {url}, token={TOKEN}", flush=True)

    proc = run_sandbox(url, TOKEN, args.seconds)
    print(f"sandbox pid {proc.pid}", flush=True)

    deadline = time.monotonic() + args.seconds
    while time.monotonic() < deadline:
        with STATE.lock:
            if STATE.results:
                break
        time.sleep(0.25)

    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    httpd.shutdown()

    print()
    print("=== sandbox output (tail) ===")
    for line in (out or "").strip().splitlines()[-16:]:
        print(" ", line)

    print()
    print("=== what the server got ===")
    with STATE.lock:
        if not STATE.results:
            print("  nothing")
            return 1
        for r in STATE.results:
            print("  ok =", r.get("ok"))
            print("  outcome =", json.dumps(r.get("outcome") or r.get("error"),
                                           ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())