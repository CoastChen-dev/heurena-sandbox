#!/usr/bin/env python3
"""Bulk and concurrency behaviour: overlap, admission, no-retry, no-leak.

The eight scenarios in `fake_server.py` prove each protocol path works once.
This proves what happens when they happen at the same time, or many times in a
row -- the properties a single pass cannot show:

  overlap    N slow judges run concurrently rather than one after another
  admission  a task that does not fit is refused with a number, not started
  no-retry   a 409 is terminal; the sandbox does not hammer the server
  no-leak    fifty evaluations leave no directories, cgroups or budget behind

Each of these was checked by hand while writing docs/测试报告.md, and each is
the kind of thing that silently regresses. They live here so the next person
can re-run them instead of trusting the report.

    sudo python3 tools/stress_probe.py            # all four
    sudo python3 tools/stress_probe.py overlap
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("UNISOLATE_POOL_SIZE", "32")


def _sandbox_env(prefix: str):
    """A fresh token and temp dir, the way run_scenarios.sh does it."""
    from heurena_sandbox import token
    d = tempfile.mkdtemp(prefix=prefix)
    path = os.path.join(d, "token")
    os.environ["HEURENA_TEST_TOKEN"] = token.load_or_create(path)
    os.environ["HEURENA_TEST_TOKEN_FILE"] = path
    return d


class _Patched:
    """Restore fake_server's globals after a check that rewrites them.

    Each check swaps `_package` and `SCENARIOS` to control what gets
    dispatched. Without this, the next check runs against the previous one's
    scenarios -- which is exactly what happened the first time: `no-retry`
    asked for `happy` and got "unknown scenario", because `admission` had
    replaced the whole table and never put it back.
    """

    def __enter__(self):
        import fake_server as F
        self._F = F
        self._package = F._package
        self._scenarios = dict(F.SCENARIOS)
        return F

    def __exit__(self, *exc):
        self._F._package = self._package
        self._F.SCENARIOS = self._scenarios


def _slow_judge(seconds: float) -> str:
    return (
        "#!/usr/bin/env python3\n"
        "import time\n"
        f"time.sleep({seconds})\n"
        "from rpc_client import Sandbox\n"
        "Sandbox().finish({'result': 'slept'})\n"
    )


# --- overlap ---------------------------------------------------------------


def check_overlap() -> int:
    """N judges sleeping S seconds each should finish in ~S, not N*S."""
    n, seconds = 4, 3.0
    judge = _slow_judge(seconds)

    with _Patched() as F:
        F._package = lambda name: {"judge.py": judge}
        F.SCENARIOS = {f"c{i}": dict(wall_ms=20000, mem_mb=256, max_players=1)
                       for i in range(n)}

        started = time.monotonic()
        F.run([f"c{i}" for i in range(n)], hold_s=0.2, timeout_s=90)
        elapsed = time.monotonic() - started

    serial = n * seconds
    print(f"  {n} judges x {seconds}s -> {elapsed:.1f}s "
          f"(serial would be ~{serial:.0f}s)")

    if elapsed >= serial * 0.7:
        print("  FAIL: evaluations did not overlap")
        return 1
    print("  PASS: they overlap")
    return 0


# --- admission -------------------------------------------------------------


def check_admission() -> int:
    """Oversized tasks are refused with a number, not started and failed."""
    n, mb = 6, 3072
    seen = {"refused": 0, "ok": 0}

    with _Patched() as F:
        F._package = lambda name: {"judge.py": _slow_judge(2.0)}
        F.SCENARIOS = {f"b{i}": dict(wall_ms=20000, mem_mb=mb, max_players=1)
                       for i in range(n)}

        orig_report = F.report

        def spy(state, lines):
            with state.lock:
                for _key, body in state.results:
                    if body.get("ok"):
                        seen["ok"] += 1
                    else:
                        kind = (body.get("error") or {}).get("kind")
                        if kind == "insufficient_memory":
                            seen["refused"] += 1
            return orig_report(state, lines)

        F.report = spy
        try:
            F.run([f"b{i}" for i in range(n)], hold_s=0.2, timeout_s=180)
        finally:
            F.report = orig_report

    print(f"  {n} tasks x {mb} MB -> {seen['refused']} refused, {seen['ok']} ran")
    if seen["refused"] == 0:
        print("  FAIL: everything was admitted; the budget was not enforced")
        return 1
    if seen["ok"] == 0:
        print("  FAIL: nothing ran; the refusal was too eager")
        return 1
    print("  PASS: some refused, some ran")
    return 0


# --- no retry on 409 -------------------------------------------------------


def check_no_retry() -> int:
    """A 409 must end the report loop, not feed five retries."""
    posts = []

    with _Patched() as F:
        orig_make = F.make_handler

        def make_handler(state):
            base = orig_make(state)

            class Counting(base):
                def do_POST(self):
                    posts.append(1)
                    return super().do_POST()

            return Counting

        F.make_handler = make_handler
        try:
            # A negative grace puts every result past its key's window.
            F.run(["happy"], hold_s=0.2, grace_s=-100.0, timeout_s=60)
        finally:
            F.make_handler = orig_make

    print(f"  POSTs for one expired result: {len(posts)}")
    if len(posts) != 1:
        print("  FAIL: the 409 was retried; it is supposed to be terminal")
        return 1
    print("  PASS: terminal, one attempt")
    return 0


# --- no leak ---------------------------------------------------------------


def check_no_leak() -> int:
    """Fifty evaluations, then look for anything left behind."""
    import attack_suite as A

    shapes = {"flood-no-newline", "exit-immediately", "judge-omits-limit"}
    cycle = [a for a in A.ATTACKS if a.name in shapes]
    rounds = 16

    A.setUpModule()
    try:
        worst_dirs = worst_groups = 0
        for i in range(rounds):
            for atk in cycle:
                atk.run()
            tmp = A._shared["tmp"]
            root = A._shared["root"]
            dirs = sum(1 for d in os.listdir(tmp)
                       if os.path.isdir(os.path.join(tmp, d)))
            groups = 0
            if os.path.isdir(root):
                groups = sum(1 for g in os.listdir(root)
                             if os.path.isdir(os.path.join(root, g)))
            worst_dirs = max(worst_dirs, dirs)
            worst_groups = max(worst_groups, groups)
    finally:
        A.tearDownModule()

    total = rounds * len(cycle)
    print(f"  {total} evaluations -> peak {worst_dirs} dirs, "
          f"{worst_groups} cgroups left")
    if worst_dirs or worst_groups:
        print("  FAIL: something accumulated")
        return 1
    print("  PASS: nothing accumulated")
    return 0


CHECKS = {
    "overlap": check_overlap,
    "admission": check_admission,
    "no-retry": check_no_retry,
    "no-leak": check_no_leak,
}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("which", nargs="?", default="all",
                        choices=["all", *CHECKS])
    parser.add_argument("--keep", action="store_true",
                        help="leave the temp token directory in place")
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("needs root", file=sys.stderr)
        return 2

    d = _sandbox_env("stress-")
    names = list(CHECKS) if args.which == "all" else [args.which]

    bad = 0
    try:
        for name in names:
            print(f"\n{name}")
            try:
                rc = CHECKS[name]()
            except Exception as e:                    # noqa: BLE001
                import traceback
                traceback.print_exc()
                print(f"  FAIL: {e}")
                rc = 1
            bad += rc
    finally:
        if not args.keep:
            shutil.rmtree(d, ignore_errors=True)
        else:
            print(f"\ntoken dir kept at {d}")

    print(f"\n{'FAILED' if bad else 'PASSED'}: "
          f"{len(names) - bad}/{len(names)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())