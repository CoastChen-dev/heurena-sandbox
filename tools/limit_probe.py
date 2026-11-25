#!/usr/bin/env python3
"""Does procLimit actually bound threads and processes? Swept, not sampled.

The attack suite asserts outcomes -- "the player stopped", "the status is
mem_exceeded". It cannot say *which* limit stopped it, because by the time the
outcome is assembled the losing limit has already won. The thread-bomb case is
the clearest example: it reports cpu_exceeded, so it never shows whether
pids.max counts threads at all.

This probe answers that by making every other limit unable to win and sweeping
procLimit. One number proves little -- 7 threads from procLimit 8 could be a
coincidence, an RLIMIT_NPROC, or a stack-memory ceiling. Five numbers that
follow the input cannot.

Three independent readings have to agree for each row:

  pids.max          what the kernel was told
  peak pids.current the kernel's own count of tasks alive at the peak
  threads N         what the child could start before EAGAIN

    sudo python3 tools/limit_probe.py            # both sweeps
    sudo python3 tools/limit_probe.py threads
    sudo python3 tools/limit_probe.py forks

**The cgroup tree has three levels, and the limit is at the bottom:**

    EV/                 the evaluation; controllers on, holds no process
      host-<id>/        one per spawn call
        child-<uid>-<n>/  the leaf; pids.max lives here

Reading EV/pids.max gives "max" and looks like no limit at all.

Not part of `unittest discover`: this measures kernel behaviour once, not a
regression of sandbox code. It is the evidence behind docs/测试报告.md §3.3.
"""

from __future__ import annotations

# --- RETIRED: this tool still drives unisolate -------------------------------
#
# `unisolate/` was deleted when the driver moved to isolate (`docs/最终架构-
# isolate.md`). This tool was written against unisolate's `spawn`/`Handle`/
# `cgroup` API and has not been ported, so it cannot run.
#
# It is kept rather than deleted because the *cases* are still the right
# cases: "a player that forks without limit", "a judge that never closes its
# socket". Porting it means rewriting the harness half against
# `isolate_runner.run_in_box`, which is a piece of work in its own right and
# not part of the migration's phase 1.
#
# Failing loudly beats an ImportError three frames down.
import sys as _sys


# --- the original tool follows ---------------------------------------------

import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("UNISOLATE_POOL_SIZE", "32")

from unisolate import cgroup                          # noqa: E402
import unisolate                                      # noqa: E402

#: The values swept. Includes the 8 the attack suite uses, so the report can
#: quote a row that matches the case it is talking about, plus values on both
#: sides of it.
SWEEP = (2, 4, 8, 16, 32)

#: Wide enough that neither can be what stops the child. Both probes are about
#: procLimit, so every other limit has to be out of the way. `cpuMs` matters
#: most: the thread probe sleeps precisely so cpuMs never fires, which is the
#: confound that makes the attack case unable to answer this question.
LIMITS = {"wallMs": 15_000, "cpuMs": 10_000, "memMb": 128, "procLimit": 0}


THREAD_CODE = """\
import sys, threading, time

def idle():
    time.sleep(30)

n = 0
err = ''
try:
    for _ in range(200):
        threading.Thread(target=idle, daemon=True).start()
        n += 1
except RuntimeError as e:
    # pthread_create returned EAGAIN. Not a Python-imposed ceiling: the
    # kernel refused, which is pids.max.
    err = str(e)
print('threads %d err %s' % (n, err), file=sys.stderr, flush=True)
time.sleep(3)
"""

FORK_CODE = """\
import os, sys, time

n = 0
err = ''
try:
    while n < 200:
        pid = os.fork()
        if pid == 0:
            time.sleep(30)
            os._exit(0)
        n += 1
except OSError as e:
    err = str(e)
print('forks %d err %s' % (n, err), file=sys.stderr, flush=True)
time.sleep(3)
"""


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError as e:
        return f"<{e.strerror}>"


def _leaves(ev: str) -> list[str]:
    """The child-*/ directories. pids.max is there, not at EV or host-*."""
    found = []
    for host in sorted(os.listdir(ev)):
        if not host.startswith("host-"):
            continue
        host_path = os.path.join(ev, host)
        if not os.path.isdir(host_path):
            continue
        for leaf in sorted(os.listdir(host_path)):
            leaf_path = os.path.join(host_path, leaf)
            if os.path.isdir(leaf_path) and leaf.startswith("child-"):
                found.append(leaf_path)
    return found


def one(name: str, code: str, proc_limit: int) -> dict:
    """One child at one procLimit, with all three readings."""
    ev = cgroup.create_group(f"/sys/fs/cgroup/unisolate/probe-{name}-{proc_limit}")
    try:
        cgroup.set_budget(ev, mem_mb=256)
        limits = dict(LIMITS, procLimit=proc_limit)
        handle = unisolate.spawn(
            files={"m.py": code},
            command=["python3", "-I", "-u", "m.py"],
            limits=limits,
            cgroup_parent=ev)

        # Sample pids.current while the child is building its threads/children.
        # The peak is the interesting number: the limit is what it may not
        # exceed.
        peak_current = 0
        seen_max = "<none>"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            for leaf in _leaves(ev):
                cur = _read(os.path.join(leaf, "pids.current"))
                if cur.isdigit():
                    peak_current = max(peak_current, int(cur))
                seen_max = _read(os.path.join(leaf, "pids.max"))
            time.sleep(0.02)

        facts = handle.wait()
        return {
            "procLimit": proc_limit,
            "pids.max": seen_max,
            "peak_current": peak_current,
            "status": facts.status.value,
            "said": handle.stderr_stream().decode("utf-8", "replace").strip(),
        }
    finally:
        cgroup.remove_tree(ev)


def sweep(name: str, code: str, noun: str) -> int:
    header = (f"\n{name}\n"
              f"{'procLimit':>10} {'pids.max':>9} {'peak pids.current':>18} "
              f"{'status':>12}  said")
    print(header)
    print("-" * (len(header) - len(name) - 2))

    bad = 0
    for limit in SWEEP:
        r = one(name, code, limit)

        # The claim under test: procLimit tasks in total. One is the program
        # itself, so it gets to create limit-1 of whatever it is creating.
        want_children = limit - 1
        said = r["said"]
        got = (said.split(f"{noun} ", 1)[1].split(" ", 1)[0]
               if f"{noun} " in said else "?")

        print(f"{r['procLimit']:>10} {r['pids.max']:>9} "
              f"{r['peak_current']:>18} {r['status']:>12}  {said}")

        if got != str(want_children):
            print(f"           ^ MISMATCH: expected {want_children} {noun}, got {got}")
            bad += 1
        if r["pids.max"] != str(limit):
            print(f"           ^ pids.max is {r['pids.max']!r}, asked for {limit}")
            bad += 1
        if r["peak_current"] != limit:
            print(f"           ^ peak pids.current is {r['peak_current']}, "
                  f"expected {limit} (self + {want_children} {noun})")
            bad += 1

    print()
    if bad:
        print(f"  FAIL: {bad} mismatch(es)")
    else:
        print(f"  PASS: {noun} follow procLimit at all {len(SWEEP)} values, "
              f"and pids.current agrees")
    return 1 if bad else 0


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
        bad += sweep("threads", THREAD_CODE, "threads")
    if args.which in ("both", "forks"):
        bad += sweep("forks", FORK_CODE, "forks")
    return 1 if bad else 0


if __name__ == "__main__":
    _sys.stderr.write(
    "this tool still targets unisolate, which has been removed. "
    "It has not been ported to isolate; see the note at the top of the file.\n")
    raise SystemExit(2)
