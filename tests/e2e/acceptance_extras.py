#!/usr/bin/env python3
"""The five failure kinds, numpy, and eight evaluations at once.

`acceptance_isolate.py` answers "are the fourteen baseline verdicts still the
same". This answers the neighbouring questions, each with real judge, real
pack, real isolate and real cgroups:

  1. **Five failure kinds**, one case each, and the assertion is the *kind* the
     platform records -- not "something failed":

        compile failure   cpp with a syntax error -> `{side}_violation` / `compile_failed`
        runtime crash     a player that raises on import -> `.../ crashed`
        timeout           a player that never answers -> `.../ limit:wall`
        out of memory     a player that allocates past `playerMemMb` -> `.../ limit:memory`
        violation         a player that writes a line the protocol forbids ->
                          `.../ protocol:unreadable`

  2. **numpy imports** under the limits a player actually gets
     (`最终架构-isolate.md` §6.2: `OPENBLAS_NUM_THREADS=1`, `procLimit` from the
     pack). The player prints what it computed, and the value comes back
     through `stderrTail` -- so this is the sandbox's own evidence, not a
     subprocess run beside it.

  3. **Eight evaluations concurrently**, against one sandbox process, with
     every verdict checked. The point is that they do not interfere: one
     run's box, uid, cgroup and directory must not touch another's.

    sudo -u heurena env PYTHONPATH=<repo>/src python3 tests/e2e/acceptance_extras.py

Every case uses the real gomoku pack's judge unless it says otherwise. The
*limits* are lowered in some cases (a 60-second wall clock would make the
timeout case a minute long); the judge does not read them -- the driver
enforces them from the payload -- so lowering them changes nothing about what
is being tested.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import acceptance_isolate as acc       # noqa: E402


# --- the players -----------------------------------------------------------

#: A cpp submission that cannot build. The judge catches `CompileFailed` and
#: reports the compiler's own message (契约 §2.2).
CPP_BROKEN = "int main( { this is not c++ }\n"

#: Dies during import: the judge's first write raises, `play` reports
#: `forfeit:died`, and `_refine` turns it into a violation.
CRASHES = "import sys\nsys.stdin.readline()\nraise RuntimeError('boom')\n"

#: Reads its start line, then never answers. The CPU budget is not what kills
#: this -- it is idle -- so the wall clock has to.
SLEEPS_FOREVER = (
    "import sys, time\n"
    "sys.stdin.readline()\n"
    "time.sleep(600)\n"
)

#: Allocates past the box's `--cg-mem`. `bytearray` is touched page by page so
#: the kernel actually charges it; a bare `malloc` would not.
EATS_MEMORY = (
    "import sys\n"
    "sys.stdin.readline()\n"
    "blocks = []\n"
    "while True:\n"
    "    blocks.append(bytearray(16 * 1024 * 1024))\n"
)

#: Prints a line the protocol does not allow. `read_line` refuses it as
#: unreadable rather than treating it as a move.
GARBAGE = (
    "import sys\n"
    "sys.stdin.readline()\n"
    "print('I refuse to play by these rules', flush=True)\n"
    "sys.stdin.read()\n"
)

#: Plays legally and reports what numpy did. The matmul sum is the number
#: `verify_threads_budget.sh` measured (54005824.257755615 with a particular
#: input); here the input is fixed in the source so the value is reproducible.
#:
#: The player writes its report to **stderr**, which the driver keeps the
#: newest 4 KB of and the judge copies into `players.<side>.stderrTail`. That
#: is the path a person debugging a submission actually reads.
NUMPY_PLAYER = '''\
import sys
import numpy

SIZE = 15

def report(text):
    print("NUMPY-REPORT " + text, file=sys.stderr, flush=True)

try:
    a = numpy.full((256, 256), 3.0)
    b = numpy.full((256, 256), 7.0)
    total = float((a @ b).sum())
    report("version=%s threads_env=%s matmul_sum=%.9f" % (
        numpy.__version__,
        __import__("os").environ.get("OPENBLAS_NUM_THREADS", "unset"),
        total))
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

#: The eight-evaluation case needs each game to still be running when the
#: next one starts; `first_empty` vs `first_empty` finishes in about 40 ms and
#: eight of those complete before the observer sees more than one box. This
#: player waits before its first move, so all eight overlap. It plays exactly
#: like `first_empty` afterwards, which keeps the expected verdict the same.
SLOW_FIRST_EMPTY = """import sys, time
time.sleep(2.0)
SIZE = 15
header = sys.stdin.readline().split()
color = header[1] if len(header) > 1 else "black"
board = [[None] * SIZE for _ in range(SIZE)]
my_turn = color == "black"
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
"""

FIRST_EMPTY = None      # filled from the pack's players directory below


def first_empty() -> str:
    global FIRST_EMPTY
    if FIRST_EMPTY is None:
        FIRST_EMPTY = acc._player("first_empty.py")
    return FIRST_EMPTY


# --- cases -----------------------------------------------------------------

#: name -> (a source, b source, limits override, expected (result, reason))
CASES = [
    ("compile-failure", CPP_BROKEN, "first_empty.py",
     {"language_a": "cpp", "wallMs": 15000, "cpuMs": 5000},
     ("a_violation", "compile_failed")),

    ("runtime-crash", CRASHES, "first_empty.py",
     {"wallMs": 15000, "cpuMs": 5000},
     ("a_violation", "crashed")),

    ("timeout", SLEEPS_FOREVER, "first_empty.py",
     # `cpuMs` must not exceed `wallMs` (validate refuses it: a process cannot
     # use more CPU than elapsed time). The wall clock has to be the one that
     # fires, so the CPU budget sits *above* it and the idle player never
     # spends it.
     {"wallMs": 4000, "cpuMs": 3500},
     ("a_violation", "limit:wall")),

    ("out-of-memory", EATS_MEMORY, "first_empty.py",
     {"wallMs": 20000, "cpuMs": 15000, "playerMemMb": 64},
     ("a_violation", "limit:memory")),

    ("protocol-violation", GARBAGE, "first_empty.py",
     {"wallMs": 15000, "cpuMs": 5000},
     ("a_violation", "protocol:unreadable")),
]


def build_payload(pack: acc.Pack, key: str, source_a: str, name_b: str,
                  overrides: dict) -> dict:
    """A payload with this case's limits and languages.

    `overrides["language_a"]` is `cpp` when the case is a compile failure. It
    is popped here because it is a property of this harness, not a field of
    the contract payload.

    `source_a` is the program's **text**. It used to be allowed to be a
    fixture name, and the concurrency case passed `"first_empty.py"` -- which
    then became a ten-character "program" that died at once, and every
    concurrent verdict read `crashed`. Source text only, no second meaning.
    """
    overrides = dict(overrides)
    language_a = overrides.pop("language_a", "python")

    limits = dict(pack.limits)
    for name in ("wallMs", "cpuMs", "playerMemMb", "procLimit"):
        if name in overrides:
            limits[name] = overrides[name]

    payload = pack.payload(key, "first_empty.py", name_b)
    payload["limits"] = limits
    payload["evaluationWallMs"] = 2 * limits["wallMs"] + 5000
    payload["players"]["a"]["source"] = source_a
    payload["players"]["a"]["language"] = language_a
    payload["players"]["b"]["source"] = (
        first_empty() if name_b == "first_empty.py" else name_b)
    payload["players"]["b"]["language"] = "python"
    return payload


def run_payload(fake, sandbox, payload: dict, timeout_s: float) -> tuple[dict, float]:
    key = payload["key"]
    fake.forget(key)
    fake.outage = False
    fake.set_gate(0.0)
    started = time.time()
    fake.offer(payload)
    body = fake.wait_for(key, timeout_s)
    return body, time.time() - started


# --- the sandbox start ------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack-root",
                        default=os.environ.get("HEURENA_PACK_ROOT", ""))
    parser.add_argument("--scratch-root", default="/tmp/heurena-extras")
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--concurrent", type=int, default=8)
    parser.add_argument("--skip-concurrent", action="store_true")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    if not args.pack_root:
        print("--pack-root (or HEURENA_PACK_ROOT) is required: these cases read "
              "real problem packs from the Heurena server repository, which is "
              "a separate project. Point it at that repo's server/problems.",
              file=sys.stderr)
        return 2

    scratch = os.path.join(args.scratch_root, f"run-{os.getpid()}")
    os.makedirs(scratch, mode=0o700, exist_ok=True)

    before = acc.leak_report("before")
    fake = acc.FakeServer()
    port = fake.start()
    sandbox = acc.SandboxProcess(scratch=scratch, port=port)
    sandbox.start()

    pack = acc.Pack(os.path.join(args.pack_root, "gomoku"))
    results = {"cases": [], "numpy": None, "concurrent": None}
    failures = []

    try:
        print("== the five failure kinds ==")
        for name, source_a, name_b, overrides, expected in CASES:
            source = first_empty() if source_a == "first_empty.py" else source_a
            payload = build_payload(pack, name, source, name_b, overrides)
            body, elapsed = run_payload(fake, sandbox, payload, args.timeout)
            outcome = body.get("outcome") or {}
            got = (outcome.get("result"), outcome.get("reason"))
            ok = got == expected
            if not ok:
                failures.append((name, expected, got))
            print(f"  {'PASS' if ok else 'FAIL':<5} {name:<22} {elapsed:6.1f}s  "
                  f"{got[0]} / {got[1]}")
            if not ok:
                print(f"        expected {expected[0]} / {expected[1]}")
                print(f"        body: {json.dumps(body, ensure_ascii=False)[:400]}")
            results["cases"].append({
                "name": name, "expected": list(expected), "got": list(got),
                "ok": ok, "elapsed": round(elapsed, 2),
                "outcome": {k: outcome.get(k) for k in
                            ("result", "reason", "violator", "deathStatus", "detail")},
            })

        # --- numpy ---------------------------------------------------------
        print("\n== numpy ==")
        payload = build_payload(pack, "numpy-import", NUMPY_PLAYER,
                                "first_empty.py", {"wallMs": 20000, "cpuMs": 15000})
        body, elapsed = run_payload(fake, sandbox, payload, args.timeout)
        outcome = body.get("outcome") or {}
        players = outcome.get("players") or {}
        tail = (players.get("a") or {}).get("stderrTail", "")
        report = next((l for l in tail.splitlines() if "NUMPY-REPORT" in l), "")
        numpy_ok = "NUMPY-REPORT" in tail and "FAILED" not in report
        print(f"  {'PASS' if numpy_ok else 'FAIL':<5} {report.strip() or '(no report)'}")
        if not numpy_ok:
            failures.append(("numpy", "a NUMPY-REPORT line", tail[:400]))
            print(f"        stderrTail: {tail[:600]}")
        results["numpy"] = {
            "ok": numpy_ok, "report": report.strip(),
            "verdict": f"{outcome.get('result')} / {outcome.get('reason')}",
            "elapsed": round(elapsed, 2),
            "status": (players.get("a") or {}).get("status"),
        }

        # --- eight at once -------------------------------------------------
        if not args.skip_concurrent:
            print(f"\n== {args.concurrent} evaluations at once ==")
            payloads = []
            for i in range(args.concurrent):
                payload = build_payload(
                    pack, f"concurrent-{i}", SLOW_FIRST_EMPTY, "first_empty.py",
                    {"wallMs": 20000, "cpuMs": 15000, "playerMemMb": 128})
                payloads.append(payload)
                fake.forget(payload["key"])

            started = time.time()
            for payload in payloads:
                fake.offer(payload)
            bodies = {}
            for payload in payloads:
                bodies[payload["key"]] = fake.wait_for(payload["key"], args.timeout)
            elapsed = time.time() - started

            rows = []
            for payload in payloads:
                key = payload["key"]
                outcome = (bodies[key].get("outcome") or {})
                got = (outcome.get("result"), outcome.get("reason"))
                # Every one of these is the same two players, so the same
                # verdict is the only correct answer. A run that interfered
                # would say something else -- or say nothing.
                ok = got == ("b_win", "foul:forbidden")
                if not ok:
                    failures.append((key, ("b_win", "foul:forbidden"), got))
                print(f"  {'PASS' if ok else 'FAIL':<5} {key:<16} {got[0]} / {got[1]}")
                rows.append({"key": key, "got": list(got), "ok": ok,
                             "error": bodies[key].get("error")})
            served = sum(1 for r in rows if r["got"][0] != None)
            print(f"  {served}/{len(rows)} completed in {elapsed:.1f}s")
            results["concurrent"] = {
                "count": args.concurrent, "elapsed": round(elapsed, 2), "rows": rows,
                "polls_served": served,
            }
    finally:
        sandbox.stop()
        fake.stop()

    after = acc.leak_report("after")
    print("\nleak check, after:")
    print(f"  boxes 1000-1099  {after['boxes'] or '(none)'}")
    print(f"  cgroups          {after['cgroups'] or '(none)'}")
    print(f"  processes        {after['processes'] or '(none)'}")
    print(f"  evaluation tree  "
          f"{os.listdir(sandbox.tmp_root) if os.path.isdir(sandbox.tmp_root) else '(gone)'}")

    if failures:
        print(f"\n{len(failures)} failure(s):")
        for name, want, got in failures:
            print(f"  {name}: wanted {want!r}, got {got!r}")
    else:
        print("\nall cases passed")

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({**results, "before": before, "after": after,
                       "sandbox_log": sandbox.log}, f, ensure_ascii=False, indent=2)
        print(f"json written to {args.json_out}")

    shutil.rmtree(scratch, ignore_errors=True)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:                            # noqa: BLE001
        traceback.print_exc()
        sys.exit(2)