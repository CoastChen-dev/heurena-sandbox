#!/usr/bin/env python3
"""Two limit probes the attack suite cannot make.

The attack cases assert on outcomes -- "the player stopped", "the status is
mem_exceeded". They cannot say *which* limit stopped it, because by the time
the outcome is assembled the losing limit has already won. These probes run
one limit at a time, with the others set wide enough not to compete, so the
number in the output is attributable.

  threads   does pids.max count threads, and at what number
  forks     does pids.max count forked processes, and at what number

    sudo python3 tools/limit_probe.py            # both
    sudo python3 tools/limit_probe.py threads

Why this exists: `docs/测试报告.md` §3.3 says the thread-bomb case does *not*
prove that pids.max counts threads, because cpuMs wins first. These are the
measurements behind that claim. Without them the report would be asserting
something no test in the repository shows.

Not part of the attack suite: these are one-time measurements of kernel
behaviour, not regressions of sandbox code.
"""

from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("UNISOLATE_POOL_SIZE", "32")

from unisolate import cgroup                          # noqa: E402
import unisolate                                      # noqa: E402

#: Deliberately 8: the suite uses 8, and a mismatch between this and the
#: constant in the report is exactly the kind of thing that goes unnoticed.
PROC_LIMIT = 8

#: Wide enough that it cannot be what stops the child. Both probes below are
#: about procLimit, so every other limit has to be out of the way.
LOOSE = {"wallMs": 10_000, "cpuMs": 5_000, "memMb": 128,
         "procLimit": PROC_LIMIT}


THREAD_CODE = """\
import sys, threading, time

def burn():
    x = 0
    while True:
        x += 1

n = 0
try:
    for _ in range(500):
        threading.Thread(target=burn, daemon=True).start()
        n += 1
except RuntimeError as e:
    # pthread_create returned EAGAIN. Not a Python-imposed ceiling: the
    # kernel refused, which is pids.max.
    print('RuntimeError at %d: %s' % (n, e), file=sys.stderr, flush=True)
print('started %d' % n, file=sys.stderr, flush=True)
time.sleep(10)
"""

FORK_CODE = """\
import os, sys, time

n = 0
try:
    while n < 100:
        pid = os.fork()
        if pid == 0:
            time.sleep(30)
            os._exit(0)
        n += 1
except OSError as e:
    print('OSError at %d: %s' % (n, e), file=sys.stderr, flush=True)
print('forked %d' % n, file=sys.stderr, flush=True)
time.sleep(2)
"""


def run_probe(name: str, code: str) -> int:
    ev = cgroup.create_group(f"/sys/fs/cgroup/unisolate/probe-{name}")
    try:
        cgroup.set_budget(ev, mem_mb=LOOSE["memMb"])
        handle = unisolate.spawn(
            files={"m.py": code},
            command=["python3", "-I", "-u", "m.py"],
            limits=LOOSE,
            cgroup_parent=ev)
        facts = handle.wait()
        stderr = handle.stderr_stream().decode("utf-8", "replace").strip()

        print(f"\n{name}   procLimit={PROC_LIMIT}")
        print(f"  status  {facts.status.value}")
        for line in stderr.splitlines():
            print(f"  said    {line}")

        # The arithmetic this probe exists to check: the parent plus its
        # children should account for procLimit exactly.
        for line in stderr.splitlines():
            if "at " in line:
                n = int(line.split("at ", 1)[1].split(":", 1)[0])
                print(f"  → {n} children + 1 parent = {n + 1} "
                      f"(procLimit {PROC_LIMIT}); "
                      f"the next one was refused")
                return 0 if n + 1 == PROC_LIMIT else 1
        return 1
    finally:
        cgroup.remove_tree(ev)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("which", nargs="?", default="both",
                        choices=["both", "threads", "forks"])
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("needs root", file=sys.stderr)
        return 2

    bad = 0
    if args.which in ("both", "threads"):
        bad += run_probe("threads", THREAD_CODE)
    if args.which in ("both", "forks"):
        bad += run_probe("forks", FORK_CODE)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
