#!/usr/bin/env python3
"""End to end through the real server: a 64 MiB `model.bin` reaches a player.

What is being proved, in order, and why each step is not a mock:

  1. a real HTTP `PUT .../mysubmission` with `multipart/form-data` carries the
     bytes -- the route's own `_multipart_submission`, not a direct call into
     `versus.put_submission`;
  2. the server writes a content-addressed blob under `models_dir`;
  3. `/api/sandbox/work` returns `players.a.modelRef` as an **absolute path**
     to that blob, and no bytes (contract §1.3 ①);
  4. the driver copies it into the player's directory as `model.bin`
     (`handlers._write_player_dir`);
  5. the player process, inside its isolate box, reads all 64 MiB and reports
     the size and sha256 back through `stderrTail`.

Step 5 is the one that matters: the file has to cross into a sandbox that
mounts only `EV/a`, under a uid that is not the driver's.

    # WSL, as root; the server and the sandbox both run on this host.
    sudo -u heurena env PYTHONPATH=<sandbox>/src python3 acceptance_model.py \\
        --server-python /opt/e-verify/venv/bin/python \\
        --server-src    /opt/e-verify/heurena/server/src \\
        --problems-dir  /opt/e-verify/heurena/server/problems

The two players are hand-written for this: side a reports the model's size and
digest and then plays; side b plays. Both are trivial, because the assertion
is the digest, not the game.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "src"))

import acceptance_isolate as acc       # noqa: E402

#: The model is 64 MiB because that is the cap (`versus.store.MODEL_MAX_BYTES`)
#: and the whole point of the path contract is that a file this size never
#: enters JSON. A 1 MB test would pass through a design that inlined bytes.
MODEL_BYTES = 64 * 1024 * 1024

#: A player that reads `model.bin`, reports what it found, then plays the
#: first-empty-square game. The report goes to stderr, which the driver keeps
#: the newest 4 KB of and the judge copies into `players.<side>.stderrTail`.
MODEL_PLAYER = '''\
import hashlib
import os
import sys

SIZE = 15

def report(text):
    print("MODEL-REPORT " + text, file=sys.stderr, flush=True)

try:
    if not os.path.exists("model.bin"):
        report("MISSING model.bin in %s" % os.getcwd())
    else:
        digest = hashlib.sha256()
        total = 0
        with open("model.bin", "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                digest.update(chunk)
        report("size=%d sha256=%s cwd=%s" % (total, digest.hexdigest(), os.getcwd()))
except Exception as exc:
    report("FAILED %s: %s" % (type(exc).__name__, exc))
    raise

header = sys.stdin.readline().split()
color = header[1] if len(header) > 1 else "black"
my_turn = color == "black"
board = [[None] * SIZE for _ in range(SIZE)]

while True:
    line = sys.stdin.readline()
    if not line:
        break
    parts = line.split()
    if not parts:
        continue
    if parts[0] == "end":
        break
    if parts[0] == "move":
        r, c = int(parts[1]), int(parts[2])
        if r >= 0:
            board[r][c] = "opponent"
        my_turn = True
    elif parts[0] == "pass":
        my_turn = True
    if not my_turn:
        continue
    placed = False
    for r in range(SIZE):
        for c in range(SIZE):
            if board[r][c] is None:
                board[r][c] = "me"
                print("move %d %d" % (r, c), flush=True)
                my_turn = False
                placed = True
                break
        if placed:
            break
    if not placed:
        print("pass", flush=True)
        my_turn = False
'''

PLAYER_B = '''\
import sys
SIZE = 15
header = sys.stdin.readline().split()
color = header[1] if len(header) > 1 else "white"
my_turn = color == "black"
board = [[None] * SIZE for _ in range(SIZE)]
while True:
    line = sys.stdin.readline()
    if not line:
        break
    parts = line.split()
    if not parts:
        continue
    if parts[0] == "end":
        break
    if parts[0] == "move":
        r, c = int(parts[1]), int(parts[2])
        if r >= 0:
            board[r][c] = "opponent"
        my_turn = True
    elif parts[0] == "pass":
        my_turn = True
    if not my_turn:
        continue
    placed = False
    for r in range(SIZE):
        for c in range(SIZE):
            if board[r][c] is None:
                board[r][c] = "me"
                print("move %d %d" % (r, c), flush=True)
                my_turn = False
                placed = True
                break
        if placed:
            break
    if not placed:
        print("pass", flush=True)
        my_turn = False
'''


# --- the server ------------------------------------------------------------


class RealServer:
    """`python -m heurena_server` on a throwaway database and models dir."""

    def __init__(self, *, python: str, src: str, problems_dir: str,
                 scratch: str):
        self.python = python
        self.src = src
        self.problems_dir = problems_dir
        self.scratch = scratch
        self.db = os.path.join(scratch, "heurena.db")
        #: Filled by `start()` from the server's own `Config()`. Not settable
        #: here because the server has no way to be told -- see `start`.
        self.models_dir = ""
        self.port = 0
        self.proc = None
        self.log: list[str] = []
        #: The token this sandbox sends, and the invites the two players use.
        self.token = secrets.token_hex(32)
        self.invite_a = secrets.token_hex(10)
        self.invite_b = secrets.token_hex(10)

    def prepare(self):
        script = f'''
import sys
sys.path.insert(0, {self.src!r})
from heurena_server.api.app import ALL_SCHEMAS
from heurena_server.core import accounts, db
conn = db.connect({self.db!r})
db.create_schema(conn, ALL_SCHEMAS)
now = "2026-11-25T00:00:00Z"
with db.transaction(conn) as cur:
    for code in ({self.invite_a!r}, {self.invite_b!r}):
        cur.execute("INSERT INTO invites (code, created_at) VALUES (?,?)",
                    (code, now))
    cur.execute("INSERT INTO sandboxes (token_hash, label, created_at) "
                "VALUES (?,?,?)", (accounts.hash_token({self.token!r}), "model", now))
conn.close()
print("prepared")
'''
        result = subprocess.run([self.python, "-c", script],
                                capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"database setup failed:\n{result.stdout}\n{result.stderr}")

    def start(self):
        # A **fixed** port, picked from a free one first. uvicorn with
        # `--port 0` prints the requested 0, not the bound port, and parsing
        # that gave a URL nothing was listening on -- the register call then
        # reached a leftover process from an earlier run on that number, which
        # answered 201 and then 500 for a database it had never seen.
        self.port = _free_port()
        env = dict(os.environ)
        env["PYTHONPATH"] = self.src
        env["PYTHONUNBUFFERED"] = "1"
        # **The models directory is not a command-line option.** `Config`
        # defaults it to `/srv/heurena/models` and `__main__` constructs
        # `Config(secure_cookies=...)` only -- there is no `--models-dir` and
        # no environment variable. So the server writes wherever the code
        # says, and this test has to read that same path back.
        self.models_dir = _default_models_dir(self.src)
        os.makedirs(self.models_dir, mode=0o755, exist_ok=True)
        self.proc = subprocess.Popen(
            [self.python, "-m", "heurena_server",
             "--db", self.db,
             "--problems-dir", self.problems_dir,
             "--host", "127.0.0.1", "--port", str(self.port),
             "--log-level", "info"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1)
        threading.Thread(target=self._drain, daemon=True).start()

        deadline = time.time() + 60
        while time.time() < deadline:
            if any("Application startup complete" in line for line in self.log):
                return
            if self.proc.poll() is not None:
                raise RuntimeError("server exited:\n" + "\n".join(self.log[-30:]))
            time.sleep(0.1)
        raise RuntimeError("server did not start:\n" + "\n".join(self.log[-30:]))

    def _drain(self):
        for line in self.proc.stdout:
            self.log.append(line.rstrip())

    def stop(self):
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def _stored_outcome(db_path: str, record_id: int) -> dict:
    """The judge's outcome as the database holds it, verbatim.

    `/record/{id}` forwards only `data` (L57), so the per-player facts -- which
    is where a player's own stderr lands -- are reachable only here. Read-only,
    on a copy opened after the server has committed.
    """
    import sqlite3
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT v.outcome FROM versus_records v WHERE v.record_id=?",
            (record_id,)).fetchone()
    finally:
        conn.close()
    if row is None or row[0] is None:
        return {}
    try:
        parsed = json.loads(row[0])
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _default_models_dir(src: str) -> str:
    """What `Config()` says, asked of the server's own code.

    Not a copy of the constant: if the default moves, this test follows it.
    """
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys; sys.path.insert(0, %r); "
         "from heurena_server.config import Config; print(Config().models_dir)" % src],
        capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(
            "cannot read Config().models_dir: " + out.stderr)
    return out.stdout.strip()


def _free_port() -> int:
    """A port nothing is listening on, bound and released immediately.

    Racy in principle -- another process could take it in between -- and good
    enough in practice on a test host, which is the same trade every test
    runner makes. The alternative (`--port 0` and reading the bound port) is
    not available: uvicorn logs the argument it was given.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Client:
    """A browser: keeps its cookie, sends JSON or multipart."""

    def __init__(self, base: str):
        self.base = base
        self.cookie = None
        # Windows/WSL both may carry a proxy variable; a loopback test must
        # not honour it.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}))

    def call(self, method: str, path: str, body=None, *, expect: int | None = None,
             raw: bytes | None = None, content_type: str | None = None):
        headers = {}
        data = None
        if raw is not None:
            data = raw
            if content_type:
                headers["Content-Type"] = content_type
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.cookie:
            headers["Cookie"] = self.cookie

        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=120) as response:
                status = response.status
                payload = response.read()
                set_cookie = response.headers.get("set-cookie")
        except urllib.error.HTTPError as exc:
            status = exc.code
            payload = exc.read()
            set_cookie = None

        if set_cookie:
            self.cookie = set_cookie.split(";")[0]
        # A 500 with a traceback in the body is the most likely non-JSON
        # answer, and "Expecting value: line 1 column 1" hides it. Keep the
        # first bytes so the failure says what the server said.
        try:
            parsed = json.loads(payload) if payload else None
        except ValueError:
            head = payload[:600].decode("utf-8", errors="replace")
            raise AssertionError(
                f"{method} {path}: expected JSON, got {status}: {head!r}") from None
        if expect is not None and status != expect:
            raise AssertionError(f"{method} {path}: expected {expect}, got {status}: {parsed}")
        return status, parsed


def multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    """One multipart body. `files` is name -> (filename, bytes)."""
    boundary = "----heurena" + uuid.uuid4().hex
    out = bytearray()
    for name, value in fields.items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        out += value.encode() + b"\r\n"
    for name, (filename, data) in files.items():
        out += f"--{boundary}\r\n".encode()
        out += (f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n').encode()
        out += b"Content-Type: application/octet-stream\r\n\r\n"
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-python", default=sys.executable)
    parser.add_argument("--server-src",
                        default="/opt/e-verify/heurena/server/src")
    parser.add_argument("--problems-dir",
                        default="/mnt/d/Fatalis/Projects/Heurena/server/problems")
    parser.add_argument("--scratch-root", default="/tmp/heurena-model")
    parser.add_argument("--pack", default="gomoku")
    parser.add_argument("--track", default="ai",
                        help="the pack's track id; gomoku ships ai and human")
    parser.add_argument("--timeout", type=float, default=240.0)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    scratch = os.path.join(args.scratch_root, f"run-{os.getpid()}")
    os.makedirs(scratch, mode=0o700, exist_ok=True)

    # The model's content: deterministic, so the digest the player reports can
    # be checked against a value computed here. The unit is 33 bytes and 64 MiB
    # is not a multiple of it, so the multiplication has to round **up** before
    # the truncation -- rounding down gives 67108833 and the player would
    # correctly report a size the expectation then calls wrong.
    model = (b"heureka-model-v1:" + b"\0" * 16) * (-(-MODEL_BYTES // 33))
    model = model[:MODEL_BYTES]
    assert len(model) == MODEL_BYTES, len(model)
    model_digest = hashlib.sha256(model).hexdigest()

    server = RealServer(python=args.server_python, src=args.server_src,
                        problems_dir=args.problems_dir, scratch=scratch)
    server.prepare()
    server.start()
    base = f"http://127.0.0.1:{server.port}"
    print(f"server {base}  (models dir {server.models_dir})")

    # The sandbox polls the **real** server. A fake one in between would be
    # one more thing the model does not have to cross, and crossing is the
    # whole claim. `SandboxProcess` derives its token file path from the
    # scratch dir, so the real token is written there first.
    sandbox_scratch = os.path.join(scratch, "sandbox")
    os.makedirs(sandbox_scratch, mode=0o700, exist_ok=True)
    sandbox = acc.SandboxProcess(scratch=sandbox_scratch, port=server.port)
    with open(sandbox.token_file, "w", encoding="utf-8") as f:
        f.write(server.token + "\n")
    os.chmod(sandbox.token_file, 0o600)
    sandbox.server_url = base
    sandbox.start()
    print(f"sandbox pid {sandbox.proc.pid}, polling {base}")

    results = {"model_bytes": MODEL_BYTES, "model_sha256": model_digest}
    failures = []

    try:
        alice = Client(base)
        alice.call("POST", "/api/auth/register",
                   {"inviteCode": server.invite_a, "username": "alice",
                    "password": "alicepass"}, expect=201)
        bob = Client(base)
        bob.call("POST", "/api/auth/register",
                 {"inviteCode": server.invite_b, "username": "bob",
                  "password": "bobpass1"}, expect=201)
        print("   registered alice and bob")

        # -- 1. the upload, over real multipart ----------------------------
        print("\n1. upload 64 MiB through multipart")
        started = time.time()
        body, ctype = multipart(
            {"code": MODEL_PLAYER, "language": "python"},
            {"model": ("model.bin", model)})
        _, sub = alice.call(
            "PUT", f"/api/problem/{args.pack}/tracks/{args.track}/mysubmission",
            raw=body, content_type=ctype, expect=200)
        print(f"   upload {len(body) / 1048576:.1f} MiB in {time.time() - started:.1f}s; "
              f"modelHash {sub['modelHash']}")
        if sub["modelHash"] != model_digest:
            failures.append(("modelHash", model_digest, sub["modelHash"]))
        results["upload_seconds"] = round(time.time() - started, 2)
        results["modelHash"] = sub["modelHash"]
        results["modelBytesCharged"] = sub.get("modelBytes")

        # -- 2. the blob on disk -------------------------------------------
        blob = os.path.join(server.models_dir, f"{model_digest}.bin")
        present = os.path.exists(blob)
        size = os.path.getsize(blob) if present else 0
        print(f"2. blob {'at' if present else 'MISSING at'} {blob} ({size} bytes)")
        if not present or size != MODEL_BYTES:
            failures.append(("blob", (blob, MODEL_BYTES), (present, size)))
        results["blob"] = {"path": blob, "present": present, "size": size}

        # -- 3. bob submits, then they match --------------------------------
        bob.call("PUT", f"/api/problem/{args.pack}/tracks/{args.track}/mysubmission",
                 {"code": PLAYER_B, "language": "python"}, expect=200)
        _, match = alice.call(
            "POST", f"/api/problem/{args.pack}/tracks/{args.track}/match", {}, expect=201)
        print(f"3. match started: {json.dumps(match)[:200]}")

        # -- 4. wait for the sandbox to play the games ----------------------
        #
        # A match is a series of games and the count is the server's business,
        # so this waits for the match to disappear from the running view
        # rather than for a specific number of records.
        deadline = time.time() + args.timeout
        view = None
        while time.time() < deadline:
            _, view = alice.call(
                "GET", f"/api/problem/{args.pack}/tracks/{args.track}/match", expect=200)
            if not view.get("match"):
                break
            time.sleep(1.0)
        print(f"4. match finished: {not view.get('match')}")

        _, games = alice.call(
            "GET", f"/api/problem/{args.pack}/tracks/{args.track}/games", expect=200)
        print(f"   {games['total']} game(s) recorded")
        results["games"] = games["total"]
        if games["total"] < 1:
            failures.append(("games", "at least one", games["total"]))
            raise SystemExit(1)

        # -- 5. the player's own report, out of the stored outcome ----------
        #
        # **Two sources, on purpose.** `/record/{id}` deliberately forwards
        # only `outcome.data` (L57), so `players.<side>.stderrTail` -- where a
        # player's own words live -- is not in the HTTP answer. That is the
        # design, not a gap: the diagnostics stay in the database for the
        # person debugging a submission. So the assertion reads the stored
        # row directly, and the HTTP `data` is checked for what it does carry.
        record_id = games["items"][0]["recordId"]
        _, detail = alice.call(
            "GET", f"/api/problem/{args.pack}/record/{record_id}", expect=200)
        verdict = detail.get("result") or detail.get("verdict")
        print(f"5. verdict {verdict}; /record carried data keys "
              f"{sorted((detail.get('data') or {}).keys())}")

        stored = _stored_outcome(server.db, record_id)
        players = stored.get("players") or {}
        tail_a = (players.get("a") or {}).get("stderrTail", "")
        tail_b = (players.get("b") or {}).get("stderrTail", "")
        report = next((l for l in tail_a.splitlines() if "MODEL-REPORT" in l), "")
        print(f"   a: {report.strip() or '(no MODEL-REPORT)'}")
        if tail_b.strip():
            print(f"   b: {tail_b.strip().splitlines()[0][:120]}")

        expected = f"size={MODEL_BYTES} sha256={model_digest}"
        if expected not in report:
            failures.append(("player report", expected,
                             report.strip() or tail_a[:400]))
        results["verdict"] = verdict
        results["player_report"] = report.strip()
        results["record_id"] = record_id
        results["stored_players"] = {
            side: {k: v for k, v in (facts or {}).items()
                   if k in ("status", "exitCode", "cpuMs", "memPeakKb")}
            for side, facts in players.items()
        }
        results["data_keys"] = sorted((detail.get("data") or {}).keys())
        results["verdict"] = verdict
        results["player_report"] = report.strip()
        results["record_id"] = record_id
    finally:
        sandbox.stop()
        server.stop()

    if failures:
        print("\nFAILURES:")
        for name, want, got in failures:
            print(f"  {name}: wanted {want!r}, got {got!r}")
        # The server's own traceback is the only way to explain a 500, and it
        # lives in the child process's output, which nothing else prints.
        print("\nserver log, last 40 lines:")
        for line in server.log[-40:]:
            print("  ", line)
    else:
        print("\nmodel.bin reached the player intact")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({**results, "failures": failures,
                       "server_log": server.log[-80:],
                       "sandbox_log": sandbox.log[-80:]},
                      f, ensure_ascii=False, indent=2)
        print(f"json written to {args.json_out}")

    shutil.rmtree(scratch, ignore_errors=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())