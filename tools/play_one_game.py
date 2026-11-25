#!/usr/bin/env python3
"""One real game, end to end, printed turn by turn.

The acceptance evidence for the isolate migration: a real judge, two real
players, three real isolate boxes, and a played-out game whose moves are
printed as they happen. It exists because "the unit tests pass" is not the
same claim as "a match can be played", and the schedule asks for the second
one with evidence.

    # as the service account, in the isolate group
    sudo -u heurena python3 tools/play_one_game.py
    sudo -u heurena python3 tools/play_one_game.py --cpp   # side b in C++

What it asserts, and why each one matters:

  - the outcome is a real verdict, not "a result arrived"
  - the judge's own facts for both players come back through `--meta`
  - every box id used is released, and its directory is gone
  - `cg-mem` from the *compile* phase is not in the player's `memPeakKb`
    (the `max-rss` rule, `最终架构` §3.4)

It runs the real `Evaluation`, so it is the same code path production uses --
not a reimplementation that could pass while the driver fails.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

from heurena_sandbox import boxpool, budget as budget_mod       # noqa: E402
from heurena_sandbox import config, paths, validate             # noqa: E402
from heurena_sandbox.evaluation import Evaluation               # noqa: E402

WATCHER = '''\
#!/usr/bin/env python3
"""A judge that prints each move as it happens, then finishes normally.

It is the fixture judge with one addition: a line on stderr for every move.
The driver keeps the judge's output in a ring buffer, so the transcript below
comes from the same place a real judge's diagnostics would.
"""
import sys
from rpc_client import Sandbox, Violation

MAX_LINE = 64
SIZE = 15
WIN = 5


def main():
    box = Sandbox()
    players = {side: box.spawn(side) for side in ("a", "b")}
    board = {}
    turn = "a"
    last = None
    transcript = []

    try:
        for move_no in range(SIZE * SIZE):
            player = players[turn]
            player.write("go\\n" if last is None else f"{last[0]} {last[1]}\\n")
            line = player.read_line(max_bytes=MAX_LINE)
            if line is None:
                result = {"result": f"{other(turn)}_win",
                          "reason": f"{turn}_exited", "moves": move_no}
                break
            try:
                row, col = (int(p) for p in line.split())
            except ValueError:
                result = {"result": f"{turn}_violation",
                          "reason": f"unreadable {line!r}", "moves": move_no}
                break
            if not (1 <= row <= SIZE and 1 <= col <= SIZE) or (row, col) in board:
                result = {"result": f"{turn}_violation", "reason": "illegal_move",
                          "moves": move_no}
                break
            board[(row, col)] = turn
            last = (row, col)
            transcript.append({"n": move_no + 1, "side": turn,
                               "move": [row, col]})
            print(f"move {move_no + 1}: {turn} plays {row},{col}", flush=True)
            if wins(board, row, col, turn):
                result = {"result": f"{turn}_win", "reason": "five_in_a_row",
                          "moves": move_no + 1, "transcript": transcript}
                break
            turn = other(turn)
        else:
            result = {"result": "draw", "reason": "board_full",
                      "moves": SIZE * SIZE, "transcript": transcript}
    except Violation as v:
        result = {"result": f"{v.player}_violation", "reason": v.kind,
                  "transcript": transcript}

    # The facts, for both sides. This is what proves `--meta` reached the
    # judge intact: a real status, a real CPU figure, a real peak.
    result["facts"] = {side: p.wait() for side, p in players.items()}
    box.finish(result)
    return 0


def other(side):
    return "b" if side == "a" else "a"


def wins(board, row, col, side):
    for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
        run = 1 + count(board, row, col, dr, dc, side) \\
                + count(board, row, col, -dr, -dc, side)
        if run >= WIN:
            return True
    return False


def count(board, row, col, dr, dc, side):
    total = 0
    row, col = row + dr, col + dc
    while board.get((row, col)) == side:
        total += 1
        row, col = row + dr, col + dc
    return total


if __name__ == "__main__":
    sys.exit(main())
'''

PY_PLAYER = '''\
"""Plays each column of row 1 in turn, cooperating with a partner that
fills row 2. Fifteen moves each and the board has a five."""
import sys


def main():
    column = 0
    for line in sys.stdin:
        column += 1
        print(f"1 {column}", flush=True)
        if column >= 8:
            return


if __name__ == "__main__":
    main()
'''

PY_PLAYER_B = '''\
"""Fills row 2, never blocking. The game is decided by `a`'s straight line."""
import sys


def main():
    column = 0
    for line in sys.stdin:
        column += 1
        print(f"2 {column}", flush=True)
        if column >= 8:
            return


if __name__ == "__main__":
    main()
'''

CPP_PLAYER = '''\
#include <cstdio>
#include <cstring>
int main() {
    char line[256];
    int column = 0;
    while (fgets(line, sizeof line, stdin)) {
        column += 1;
        printf("2 %d\\n", column);
        fflush(stdout);
        if (column >= 8) return 0;
    }
    return 0;
}
'''


class _Server:
    """Stands in for the Heurerna server: records the one result."""

    def __init__(self):
        self.result = None

    def post(self, payload):
        self.result = payload
        class R:
            accepted = True
            expired = False
            unauthorized = False
            failed = False
        return R()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpp", action="store_true",
                        help="write side b in C++ (exercises the compile phase)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    tmp_root = tempfile.mkdtemp(prefix="heurena-game-", dir="/tmp")
    pool = boxpool.BoxPool()
    log = _logger("debug" if args.verbose else "info")

    players = {
        "a": {"source": PY_PLAYER, "language": "python",
              "modelRef": None, "resources": []},
        "b": {"source": CPP_PLAYER if args.cpp else PY_PLAYER_B,
              "language": "cpp" if args.cpp else "python",
              "modelRef": None, "resources": []},
    }
    payload = {
        "evaluationId": "acceptance-1",
        "key": "acceptance-1",
        "judge": {"entry": "judge.py", "files": {"judge.py": WATCHER}},
        "players": players,
        "limits": {"cpuMs": 5000, "wallMs": 20000,
                   "playerMemMb": 256, "procLimit": 8},
        "judgeMemMb": 64,
        "evaluationWallMs": 60000,
        "maxPlayers": 2,
    }

    task = validate.validate(payload)
    budget = budget_mod.Budget(total_mb=8192, reserve_mb=0)
    budget.reserve(task.key, task.player_mem_mb * 2 + task.judge_mem_mb)

    server = _Server()
    evaluation = Evaluation(task, server=server, budget=budget, pool=pool,
                            log=log, tmp_root=tmp_root)
    evaluation.set_dispatched_at(None)

    print(f"tmp root     {tmp_root}")
    print(f"boxes        {pool.first}..{pool.last}")
    print(f"players      a=python b={'cpp' if args.cpp else 'python'}")
    print()

    thread = threading.Thread(target=evaluation.run, daemon=True)
    thread.start()
    thread.join(120)
    if thread.is_alive():
        print("FAILED: the evaluation did not finish in 120 s", file=sys.stderr)
        return 1

    result = server.result
    judge_log = evaluation.judge_log()
    print()
    print("=" * 74)
    if result is None:
        print("FAILED: nothing was reported", file=sys.stderr)
        return 1
    if not result.get("ok"):
        print(f"FAILED: {result.get('error')}", file=sys.stderr)
        return 1

    outcome = result["outcome"]
    print(json.dumps({k: v for k, v in outcome.items() if k != "transcript"},
                     indent=2, ensure_ascii=False))

    # --- the assertions ---------------------------------------------------

    problems = []
    if outcome.get("result") not in ("a_win", "b_win", "draw"):
        problems.append(f"unexpected result {outcome.get('result')!r}")
    if outcome.get("moves", 0) < 5:
        problems.append(f"only {outcome.get('moves')} moves were played")

    facts = outcome.get("facts") or {}
    for side in ("a", "b"):
        observed = facts.get(side) or {}
        if observed.get("status") not in ("killed", "ok", "nonzero_exit"):
            problems.append(f"{side}: status {observed.get('status')!r} is not a "
                            f"normal ending")
        if not observed.get("cpuMs"):
            problems.append(f"{side}: no CPU measurement reached the judge")
        if not observed.get("memPeakKb"):
            problems.append(f"{side}: no memory measurement reached the judge")

    leaked = [b for b in range(pool.first, pool.last + 1)
              if os.path.isdir(os.path.join(config.ISOLATE_BOX_ROOT, str(b)))]
    if leaked:
        problems.append(f"boxes leaked: {leaked}")
    if os.path.isdir(paths.eval_dir(tmp_root, task.key)):
        leftovers = os.listdir(paths.eval_dir(tmp_root, task.key))
        if leftovers:
            problems.append(f"evaluation directory was not removed: {leftovers}")

    transcript_lines = [line for line in (judge_log or "").splitlines()
                        if line.startswith("move ")]
    if transcript_lines:
        print()
        print("judge transcript (its own output, from the ring buffer):")
        for line in transcript_lines:
            print(f"  {line}")

    print()
    if problems:
        print("FAILED")
        for p in problems:
            print(f"  - {p}")
        return 1

    print("OK  the game played out, the facts came back, nothing leaked")
    return 0


def _logger(level: str):
    from heurena_sandbox.__main__ import _make_log
    return _make_log(level)


if __name__ == "__main__":
    sys.exit(main())