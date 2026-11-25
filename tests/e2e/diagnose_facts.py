"""How are a player's facts recorded when the judge ends a normal game?

`player.kill()` SIGKILLs the isolate wrapper. isolate writes its `--meta` file
during its own exit path, so a SIGKILLed wrapper may leave nothing behind --
and `facts.from_meta({})` then reports `internal_error`, which reads as "we do
not know how this ended" for a player that simply lost a game.

That is invisible in the verdict (a normal loss is decided by the board, not by
the facts), but it is the whole diagnostics block a person debugging a
submission reads.

    sudo -u heurena env PYTHONPATH=<repo>/src python3 tests/e2e/diagnose_facts.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import acceptance_isolate as acc       # noqa: E402


def main() -> int:
    scratch = os.path.join("/tmp/heurena-diagfacts", str(os.getpid()))
    os.makedirs(scratch, mode=0o700, exist_ok=True)

    fake = acc.FakeServer()
    port = fake.start()
    sandbox = acc.SandboxProcess(scratch=scratch, port=port)
    sandbox.start()
    try:
        pack = acc.Pack("/mnt/d/Fatalis/Projects/Heurena/server/problems/gomoku")
        payload = pack.payload("diag-facts", "diagonal.py", "first_empty.py")
        fake.offer(payload)
        body = fake.wait_for("diag-facts", 120)
        outcome = body.get("outcome") or {}
        print("verdict:", outcome.get("result"), "/", outcome.get("reason"))
        for side, facts in (outcome.get("players") or {}).items():
            print(f"  {side}: status={facts.get('status')!r} "
                  f"exitCode={facts.get('exitCode')!r} cpuMs={facts.get('cpuMs')} "
                  f"memPeakKb={facts.get('memPeakKb')} reason={facts.get('reason')!r}")
        print("deathStatus:", outcome.get("deathStatus"))
        print("detail:", outcome.get("detail"))

        # And again for a game the judge wins by a foul, so both endings are
        # represented: one where the players are still alive at the end.
        payload = pack.payload("diag-facts-2", "first_empty.py", "first_empty.py")
        fake.forget("diag-facts-2")
        fake.offer(payload)
        body = fake.wait_for("diag-facts-2", 120)
        outcome = body.get("outcome") or {}
        print("\nverdict:", outcome.get("result"), "/", outcome.get("reason"))
        for side, facts in (outcome.get("players") or {}).items():
            print(f"  {side}: status={facts.get('status')!r} "
                  f"exitCode={facts.get('exitCode')!r} cpuMs={facts.get('cpuMs')} "
                  f"memPeakKb={facts.get('memPeakKb')} reason={facts.get('reason')!r}")
    finally:
        sandbox.stop()
        fake.stop()
        shutil.rmtree(scratch, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())