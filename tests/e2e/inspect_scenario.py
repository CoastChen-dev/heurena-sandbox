#!/usr/bin/env python3
"""Diagnose one scenario: same payload as the acceptance runner, full outcome.

`acceptance_isolate.py` asserts the verdict and nothing else. When a verdict
does not match the baseline, the next question is *which fact* the judge saw
that turned into that word -- `status`, `exitCode`, `signal`. This prints the
body the judge posted, including the per-side `players` block.

    sudo -u heurena env PYTHONPATH=<repo>/src python3 tests/e2e/inspect_scenario.py \
        --pack-root /path/to/problems --pack gomoku --case player-crashes

Not part of the verdict comparison: it exists so a regression can be
explained rather than merely reported.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import acceptance_isolate as acc       # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack-root",
                        default=os.environ.get("HEURENA_PACK_ROOT", ""))
    parser.add_argument("--scratch-root", default="/tmp/heurena-inspect")
    parser.add_argument("--pack", default="gomoku")
    parser.add_argument("--case", default="player-crashes")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()

    if not args.pack_root:
        print("--pack-root (or HEURENA_PACK_ROOT) is required: these cases read "
              "real problem packs from the Heurena server repository, which is "
              "a separate project. Point it at that repo's server/problems.",
              file=sys.stderr)
        return 2

    scratch = os.path.join(args.scratch_root, f"run-{os.getpid()}")
    os.makedirs(scratch, mode=0o700, exist_ok=True)

    fake = acc.FakeServer()
    port = fake.start()
    sandbox = acc.SandboxProcess(scratch=scratch, port=port)
    sandbox.start()
    try:
        pack = acc.Pack(os.path.join(args.pack_root, args.pack))
        name = args.case
        pair = dict((n, (a, b)) for n, a, b in acc.SCENARIOS)[name]

        outage = acc.OUTAGES.get(name, (0.0, 0.0))
        if outage[0]:
            fake.outage = True
            fake.set_gate(outage[1])
            import threading
            threading.Timer(outage[0], acc._lift, args=(fake,)).start()

        fake.offer(pack.payload(name, *pair))
        body = fake.wait_for(name, args.timeout)
        fake.outage = False

        print(json.dumps(body, ensure_ascii=False, indent=2))
        outcome = body.get("outcome") or {}
        print("\nverdict:", f"{outcome.get('result')} / {outcome.get('reason')}")
        print("players:", json.dumps(outcome.get("players"), ensure_ascii=False))
        print("deathStatus:", outcome.get("deathStatus"))
    finally:
        sandbox.stop()
        fake.stop()
        if not args.keep:
            shutil.rmtree(scratch, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())