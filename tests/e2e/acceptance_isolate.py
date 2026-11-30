#!/usr/bin/env python3
"""Acceptance for the isolate migration: the old verdicts, through the new path.

`docs/基线-对拍verdict.md` recorded fourteen verdicts before `unisolate` was
deleted. This runner re-runs the same seven scenarios against both real packs
and compares each line **verbatim**. Nothing here asserts "a result arrived":
the assertion is the `result` / `reason` string the real judge produced.

Why a separate file from `run_e2e.py`: that one drives the retired payload and
is kept for its `CASES` table only. The scenarios below are the same seven
names, rebuilt against the current `/work` shape (`契约-work载荷与judge接口.md`
§1.1) and the current `spawn(side)` interface (§2.1).

**The sandbox runs as its own process**, the way production does
(`python -m heurena_sandbox`). That matters for one scenario and only one:
`recovers-from-outage` exists to prove the *poll loop* falls into backoff
against a dead server and comes back on its own. Driving `Evaluation`
directly would skip the loop entirely and the scenario would pass in 0.1 s
without testing anything -- which is exactly what the first version of this
harness did.

    sudo -u heurena env PYTHONPATH=<repo>/src python3 tests/e2e/acceptance_isolate.py

What it needs: isolate usable by the invoking user, a real pack directory, and
a scratch root on a native filesystem.

What it records, because the report needs it:

  - the verdict of every scenario, in the baseline's exact format
  - wall time per scenario (the outage scenario must stay ~19 s)
  - box ids in 1000-1999, cgroups, and stray processes before and after
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
SANDBOX_ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(SANDBOX_ROOT, "src"))

PLAYERS = os.path.join(HERE, "players")

from heurena_sandbox import config       # noqa: E402


# --- the baseline ----------------------------------------------------------
#
# Transcription of `docs/基线-对拍verdict.md`. Kept as a literal so a drift in
# the check itself is visible: if the migration changed a verdict, the diff is
# between these strings and what the judge says now.

BASELINE = {
    "gomoku": [
        ("recovers-from-outage", "a_win / five_in_a_row"),
        ("diagonal-vs-empty",    "a_win / five_in_a_row"),
        ("foul-forbidden",       "b_win / foul:forbidden"),
        ("garbage-protocol",     "a_violation / protocol:unreadable"),
        ("illegal-move",         "b_win / illegal_move"),
        ("player-crashes",       "a_violation / unresponsive"),
        ("player-burns-cpu",     "a_violation / limit:cpu"),
    ],
    "gomoku-reverse": [
        ("recovers-from-outage", "b_win / reversed:five"),
        ("diagonal-vs-empty",    "b_win / reversed:five"),
        ("foul-forbidden",       "a_win / illegal_move"),
        ("garbage-protocol",     "a_violation / protocol:unreadable"),
        ("illegal-move",         "b_win / illegal_move"),
        ("player-crashes",       "a_violation / unresponsive"),
        ("player-burns-cpu",     "a_violation / limit:cpu"),
    ],
}

#: The baseline's wall times, for the two numbers that mean something: the
#: outage (polling recovery) and the CPU burn (the pack's cpuMs).
BASELINE_SECONDS = {
    ("gomoku", "recovers-from-outage"): 19.2,
    ("gomoku", "player-burns-cpu"): 10.1,
    ("gomoku-reverse", "recovers-from-outage"): 19.2,
    ("gomoku-reverse", "player-burns-cpu"): 5.1,
}

#: The seed the baseline used. `run_e2e.py` wrote `{"seed": "e2e-seed"}` into
#: `heurena.json`, and the judge turns that into black-or-white with
#: `random.Random(seed).random() < 0.5`. Reproducing the verdicts verbatim
#: requires the same seed: a different one flips every `a_win` to `b_win`.
SEED = "e2e-seed"

#: scenario -> (player a, player b). Same players, same sides, as the baseline.
SCENARIOS = [
    ("recovers-from-outage", "diagonal.py",    "first_empty.py"),
    ("diagonal-vs-empty",    "diagonal.py",    "first_empty.py"),
    ("foul-forbidden",       "first_empty.py", "first_empty.py"),
    ("garbage-protocol",     "garbage.py",     "first_empty.py"),
    ("illegal-move",         "repeat_move.py", "first_empty.py"),
    ("player-crashes",       "crashes.py",     "first_empty.py"),
    ("player-burns-cpu",     "burns_cpu.py",   "first_empty.py"),
]

#: Which scenarios had a server outage before them, how long, and how deep
#: into the poll that finally serves them the work became claimable.
#:
#: `serve_after_s` is not a delay for its own sake. It is the 2026-11-23 shape:
#: the server was holding a request, the game was created behind it, and the
#: answer went to a socket the client had already abandoned. 4.0 s sits between
#: the old 3-second retry window and the hold, so a client that gives up at 3 s
#: never sees the work -- and that is what the 19.2 s baseline was measured
#: against.
OUTAGES = {"recovers-from-outage": (8.0, 4.0)}

#: How long the fake server holds each poll. The real server holds 30 s;
#: `run_e2e.py` used 5 s and that is what the 19 s outage figure was measured
#: against, so the same number is what makes the two comparable.
POLL_HOLD_S = 5.0


# --- reading a pack the way the server does --------------------------------


class Pack:
    """One pack, with the fields `/work` needs (`契约` §1.1)."""

    def __init__(self, directory: str):
        self.directory = directory
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            self.meta = json.load(f)
        self.limits = dict(self.meta["limits"])
        self.judge_mem_mb = self.meta.get("judgeMemMb", 64)

    def judge_files(self) -> dict[str, str]:
        """The entry and every declared resource. Not the players' code."""
        names = [self.meta["judge"], *self.meta.get("resources", [])]
        out = {}
        for name in names:
            path = os.path.join(self.directory, name)
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as f:
                    out[name] = f.read()
        out["heurena.json"] = json.dumps({"seed": SEED})
        return out

    def evaluation_wall_ms(self) -> int:
        # `packs.evaluation_wall_ms`: 2 x wallMs + 5000, and `validate`
        # refuses anything not strictly greater than 2 x wallMs.
        return 2 * self.limits["wallMs"] + 5000

    def payload(self, key: str, a: str, b: str) -> dict:
        resources = list(self.meta.get("resources", []))
        return {
            "evaluationId": key,
            "key": key,
            "judge": {"entry": self.meta["judge"], "files": self.judge_files()},
            "players": {
                "a": {"source": _player(a), "language": "python",
                      "modelRef": None, "resources": resources},
                "b": {"source": _player(b), "language": "python",
                      "modelRef": None, "resources": resources},
            },
            "limits": dict(self.limits),
            "judgeMemMb": self.judge_mem_mb,
            "evaluationWallMs": self.evaluation_wall_ms(),
            "maxPlayers": 2,
        }


def _player(name: str) -> str:
    with open(os.path.join(PLAYERS, name), encoding="utf-8") as f:
        return f.read()


# --- the fake server -------------------------------------------------------


class FakeServer:
    """`/work` and `/result`, with a hold and an outage, nothing else.

    The hold and the outage are not decoration: `recovers-from-outage` is the
    one scenario whose reason for existing is that the sandbox fell into
    backoff against a dead server and came back on its own. A server that
    answered instantly would not test it.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.outage = False
        self.serve_gate = 0.0
        self.posts: dict[str, dict] = {}
        self.polls = 0
        self.outage_polls = 0
        self._queue: list[dict] = []
        self._httpd = None

    def start(self) -> int:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        state = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send(self, code, body=None):
                payload = b"" if body is None else json.dumps(body).encode()
                self.send_response_only(code)
                self.send_header("Server", "acceptance")
                # The real server's Date is the dispatch moment (S80). Here it
                # is "now", which is what `Evaluation` falls back to anyway --
                # see the `no usable Date header` warning in the log.
                self.send_header("Date", time.strftime(
                    "%a, %d %b %Y %H:%M:%S GMT", time.gmtime()))
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            def do_GET(self):
                if self.path != "/api/sandbox/work":
                    return self._send(404)
                with state.lock:
                    state.polls += 1
                    down = state.outage
                    if down:
                        state.outage_polls += 1
                if down:
                    return self._send(503)
                deadline = time.time() + POLL_HOLD_S
                started_holding = time.time()
                while time.time() < deadline:
                    # **The outage is re-checked every tick, not only at
                    # entry.** A poll that was already holding when the
                    # outage began must not be the one that quietly delivers
                    # the work: it would skip the backoff the scenario exists
                    # to exercise. The baseline's `take()` refused while the
                    # outage was set, for the same reason.
                    with state.lock:
                        if state.outage:
                            return self._send(503)
                        gate = state.serve_gate
                        if gate and time.time() - started_holding < gate:
                            work = None
                        elif state._queue:
                            # A **queue**, not one slot: the concurrency test
                            # offers eight dispatches before any is claimed,
                            # and a single slot silently dropped seven of
                            # them -- the run then sat in its hold until the
                            # timeout.
                            work = state._queue.pop(0)
                        else:
                            work = None
                    if work is not None:
                        return self._send(200, work)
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
                    state.posts[body.get("key", "?")] = body
                return self._send(200, {"ok": True})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self._httpd.server_address[1]

    def stop(self):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()

    def offer(self, payload: dict):
        with self.lock:
            self._queue.append(payload)

    def wait_for(self, key: str, timeout_s: float) -> dict:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            with self.lock:
                body = self.posts.get(key)
            if body is not None:
                return body
            time.sleep(0.05)
        return {}

    def forget(self, key: str) -> None:
        """Drop any body recorded for `key` before a new dispatch uses it.

        Scenario names double as keys, and the two packs run the same seven
        names. Without this the reverse pack's first scenario reads the
        forward pack's answer and "passes" in 0.0 s with the wrong verdict --
        measured, in the first full run.
        """
        with self.lock:
            self.posts.pop(key, None)

    def reset_outage_counter(self):
        with self.lock:
            self.outage_polls = 0

    def set_gate(self, seconds: float):
        with self.lock:
            self.serve_gate = seconds


# --- leak checks -----------------------------------------------------------


def box_ids_in_range(first: int = 1000, last: int = 1099) -> list[int]:
    out = []
    for name in os.listdir(config.ISOLATE_BOX_ROOT):
        if not name.isdigit():
            continue
        value = int(name)
        if first <= value <= last:
            out.append(value)
    return sorted(out)


def cgroup_entries() -> list[str]:
    """Anything under the isolate cgroup root that is a box, not accounting."""
    root = "/sys/fs/cgroup/isolate.slice"
    found = []
    for base, dirs, _files in os.walk(root):
        rel = os.path.relpath(base, root)
        for d in dirs:
            found.append(os.path.join(rel, d) if rel != "." else d)
    return sorted(found)


def stray_processes() -> list[str]:
    """Processes whose uid is in isolate's subuid range, or named isolate.

    Two checks because they catch different leaks: a player whose wrapper was
    SIGKILLed keeps its 1000xx uid, and a wrapper that outlived its driver is
    `isolate` with no box.
    """
    out = []
    for entry in glob.glob("/proc/[0-9]*/status"):
        try:
            with open(entry, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        uid_line = next((l for l in text.splitlines() if l.startswith("Uid:")), "")
        name_line = next((l for l in text.splitlines() if l.startswith("Name:")), "")
        fields = uid_line.split()
        uid = int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else -1
        if 100000 <= uid < 165536 or name_line.strip() == "Name:\tisolate":
            pid = entry.split("/")[2]
            out.append(f"pid {pid} uid {uid} {name_line.strip()}")
    return sorted(out)


def leak_report(label: str) -> dict:
    return {
        "label": label,
        "boxes": box_ids_in_range(),
        "cgroups": cgroup_entries(),
        "processes": stray_processes(),
    }


# --- the sandbox process ---------------------------------------------------


class SandboxProcess:
    """`python -m heurena_sandbox`, exactly as the service starts it."""

    def __init__(self, *, scratch: str, port: int):
        self.token_file = os.path.join(scratch, "token")
        self.lock_file = os.path.join(scratch, "lock")
        self.tmp_root = os.path.join(scratch, "evals")
        self.port = port
        #: Set before `start()` to poll somewhere other than 127.0.0.1:port --
        #: the model test uses a real server, which picks its own port.
        self.server_url: str | None = None
        self.log: list[str] = []
        self.proc = None

    def start(self):
        # 32+ hex characters, 0600: `token._load` refuses anything less.
        if not os.path.exists(self.token_file):
            fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(os.urandom(32).hex() + "\n")

        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.join(SANDBOX_ROOT, "src")
        url = self.server_url or f"http://127.0.0.1:{self.port}"
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "heurena_sandbox",
             "--server-url", url,
             "--token-file", self.token_file,
             "--lock-file", self.lock_file,
             "--tmp-root", self.tmp_root,
             "--reserve-mb", "0",
             "--log-level", "debug"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1)
        threading.Thread(target=self._drain, daemon=True).start()

        # Wait for the preflight to pass: the first poll is the signal.
        deadline = time.time() + 20
        while time.time() < deadline:
            if any("sandbox starting" in line for line in self.log):
                return
            if self.proc.poll() is not None:
                raise RuntimeError(
                    "the sandbox exited before starting:\n" + "\n".join(self.log[-20:]))
            time.sleep(0.05)
        raise RuntimeError("the sandbox did not start:\n" + "\n".join(self.log[-20:]))

    def _drain(self):
        for line in self.proc.stdout:
            self.log.append(line.rstrip())

    def stop(self):
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


# --- the report ------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack-root",
                        default=os.environ.get("HEURENA_PACK_ROOT", ""))
    parser.add_argument("--scratch-root", default="/tmp/heurena-acceptance",
                        help="native filesystem, never /mnt")
    parser.add_argument("--only", default="")
    parser.add_argument("--packs", default="gomoku,gomoku-reverse")
    parser.add_argument("--timeout", type=float, default=150.0)
    parser.add_argument("--json-out", default="")
    parser.add_argument("--keep-scratch", action="store_true")
    args = parser.parse_args()

    if not args.pack_root:
        print("--pack-root (or HEURENA_PACK_ROOT) is required: these cases read "
              "real problem packs from the Heurena server repository, which is "
              "a separate project. Point it at that repo's server/problems.",
              file=sys.stderr)
        return 2

    scratch = os.path.join(args.scratch_root, f"run-{os.getpid()}")
    os.makedirs(scratch, mode=0o700, exist_ok=True)

    before = leak_report("before")
    print("leak check, before:")
    print(f"  boxes 1000-1099  {before['boxes'] or '(none)'}")
    print(f"  cgroups          {before['cgroups'] or '(none)'}")
    print(f"  processes        {before['processes'] or '(none)'}")

    fake = FakeServer()
    port = fake.start()
    sandbox = SandboxProcess(scratch=scratch, port=port)
    sandbox.start()
    print(f"\nfake server on 127.0.0.1:{port}; seed {SEED!r}; "
          f"sandbox pid {sandbox.proc.pid}")

    results: dict[str, list] = {}
    failures = []
    try:
        for pack_name in [p.strip() for p in args.packs.split(",") if p.strip()]:
            directory = os.path.join(args.pack_root, pack_name)
            if not os.path.isdir(directory):
                print(f"\npack not found: {directory}", file=sys.stderr)
                return 2
            pack = Pack(directory)
            print(f"\n== {pack_name} "
                  f"(cpuMs {pack.limits['cpuMs']}, wallMs {pack.limits['wallMs']}) ==")
            rows = []
            for name, a, b in SCENARIOS:
                if args.only and args.only not in name:
                    continue
                fake.reset_outage_counter()
                # Both must be cleared before every scenario, not only set
                # before an outage one: a leftover gate makes the *next*
                # scenario wait out the gate inside its first poll. Measured:
                # every scenario after `recovers-from-outage` took exactly
                # 4.0 s longer than it should have.
                fake.outage = False
                fake.set_gate(0.0)
                fake.forget(name)

                outage = OUTAGES.get(name, (0.0, 0.0))
                if outage[0]:
                    # In place before the first poll, so the sandbox meets a
                    # dead server and enters backoff. Lifting it mid-wait is
                    # the 2026-11-23 sequence.
                    fake.outage = True
                    fake.set_gate(outage[1])
                    threading.Timer(outage[0], _lift, args=(fake,)).start()

                started = time.time()
                fake.offer(pack.payload(name, a, b))
                body = fake.wait_for(name, args.timeout)
                elapsed = time.time() - started
                fake.outage = False

                outcome = body.get("outcome") or {}
                verdict = f"{outcome.get('result', '-')} / {outcome.get('reason', '-')}"
                if not body:
                    verdict = "(no result)"
                # The key is the scenario name in both packs, so a body that
                # survived from the previous pack would look like a pass.
                # `forget` above is the fix; this is the check that it worked.
                if body and body.get("key") != name:
                    verdict = f"(stale body for key {body.get('key')!r})"
                want = dict(BASELINE[pack_name]).get(name, "(not in the baseline)")
                status = "PASS" if verdict == want else "REGRESSION"
                if status == "REGRESSION":
                    failures.append((pack_name, name, want, verdict))

                note = ""
                if outage[0]:
                    note = f"  ({fake.outage_polls} polls 503)"
                expected_s = BASELINE_SECONDS.get((pack_name, name))
                if expected_s is not None:
                    note += f"  [baseline {expected_s:.1f}s]"

                print(f"  {status:<10} {name:<22} {elapsed:6.1f}s  {verdict}{note}")
                if status == "REGRESSION":
                    print(f"             baseline: {want}")
                rows.append({"name": name, "elapsed": round(elapsed, 2),
                             "verdict": verdict, "want": want, "status": status,
                             "outage_polls": fake.outage_polls})
            results[pack_name] = rows
    finally:
        sandbox.stop()
        fake.stop()

    after = leak_report("after")
    print("\nleak check, after:")
    print(f"  boxes 1000-1099  {after['boxes'] or '(none)'}")
    print(f"  cgroups          {after['cgroups'] or '(none)'}")
    print(f"  processes        {after['processes'] or '(none)'}")
    print(f"  evaluation tree  "
          f"{os.listdir(sandbox.tmp_root) if os.path.isdir(sandbox.tmp_root) else '(gone)'}")

    total = sum(len(r) for r in results.values())
    print(f"\n{total - len(failures)}/{total} verdicts match the baseline")
    for pack_name, name, want, got in failures:
        print(f"  REGRESSION {pack_name}/{name}: baseline {want!r}, got {got!r}")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"results": results, "before": before, "after": after,
                       "sandbox_log": sandbox.log}, f, ensure_ascii=False, indent=2)
        print(f"\njson written to {args.json_out}")

    if not args.keep_scratch:
        shutil.rmtree(scratch, ignore_errors=True)

    return 1 if failures else 0


def _lift(fake: FakeServer):
    fake.outage = False


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:                            # noqa: BLE001
        traceback.print_exc()
        sys.exit(2)