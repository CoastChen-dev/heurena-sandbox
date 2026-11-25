#!/usr/bin/env python3
"""A five-in-a-row judge, and the reference for what a judge looks like now.

It is deliberately small and deliberately complete: the protocol between a
judge and two players, the violation handling, and the one `finish` that
settles the game. Everything a real judge does that this one skips --
searching, heuristics, opening books -- belongs to the game, not to the
sandbox, and is exactly the part an author should write themselves.

**What is new in this version.** `box.spawn(side)` takes one name. The source,
the language, the command and the limits all come from the `/work` payload that
the driver already has, so a judge cannot get any of them wrong. The old
`spawn(name=..., files=..., command=..., limits=...)` is refused by the driver
(契约 §2.3), which is why this fixture had to change in the same breath as
the driver.

**`CompileFailed` is caught here, but it does not have to be.** A pack that
lets it escape still gets a correct result -- the driver writes
`{side}_violation` / `compile_failed` before the verdict is taken. Catching it
buys a specific sentence in the outcome, which is what this fixture shows.
"""

import sys

from rpc_client import CompileFailed, Sandbox, Violation

BOARD = 8
WIN = 5

#: A move is at most "8 8\n". Anything longer is not a move.
MAX_LINE = 64


def main() -> int:
    box = Sandbox()
    try:
        handles = {}
        for side in ("a", "b"):
            try:
                handles[side] = box.spawn(side)
            except CompileFailed as e:
                box.finish({
                    "result": f"{side}_violation",
                    "reason": "compile_failed",
                    "detail": e.stderr[:2000],
                })
                return 0

        board = Board()
        result = _play(box, board, handles, "a")

        # **Kill first, then ask.** A game ends with both players still
        # blocked on stdin, so they have to be ended before `wait()` can
        # return. The order matters more than it looks: `kill()` sends
        # SIGTERM so isolate reaches its exit path and writes its meta, and
        # `wait()` reads that meta. Kill with SIGKILL instead and every
        # number below is zero (measured -- that was a real regression).
        for handle in handles.values():
            handle.kill()
        result["players"] = {side: _facts(handle)
                             for side, handle in handles.items()}

    except Violation as v:
        # One exception for every way a player misbehaves: a line that never
        # ends, bytes that are not text, a stream that stops mid-line, or a
        # player that stopped listening. The player's name is in the
        # exception, so there is nothing to guess.
        result = {"result": f"{v.player}_violation", "reason": v.kind}

    box.finish(result)
    return 0


def _play(box, board, players, turn):
    """Alternate until someone wins, loses, or stops playing.

    Each turn: send the opponent's last move, read one move back. The first
    turn is the exception -- a player that waits for input before producing
    output would otherwise deadlock, so `a` is told to move first with an
    explicit marker.
    """
    last_move = None
    first = True

    for _ in range(BOARD * BOARD):
        player = players[turn]

        if first:
            player.write("go\n")
            first = False
        else:
            player.write(f"{last_move[0]} {last_move[1]}\n")

        line = player.read_line(max_bytes=MAX_LINE)
        if line is None:
            return {"result": _other(turn) + "_win", "reason": f"{turn}_exited"}

        try:
            row, col = (int(part) for part in line.split())
        except ValueError:
            return {"result": f"{turn}_violation", "reason": f"bad move {line!r}"}

        if not board.place(row, col, turn):
            return {"result": f"{turn}_violation", "reason": "illegal move"}

        last_move = (row, col)

        if board.wins(row, col, turn):
            return {"result": f"{turn}_win", "reason": "five_in_a_row"}

        turn = _other(turn)

    return {"result": "draw", "reason": "board_full"}


def _other(colour: str) -> str:
    return "b" if colour == "a" else "a"


def _facts(handle) -> dict:
    """What the sandbox observed about one player, as the outcome carries it.

    The same shape a real judge builds (`problems/gomoku/judge.py`,
    `_player_facts`), and for the same reason: it is what the Server stores
    and what a player sees on their own game page. A judge that skips this
    still produces a correct verdict -- it just tells nobody what happened.
    """
    try:
        observed = handle.wait()
    except Exception as exc:                     # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "status": observed.get("status"),
        "exitCode": observed.get("exitCode"),
        "signal": observed.get("signal"),
        "cpuMs": observed.get("cpuMs"),
        "wallMs": observed.get("wallMs"),
        "memPeakKb": observed.get("memPeakKb"),
        "reason": observed.get("reason"),
    }


class Board:
    """Just enough of the rules to recognise a win."""

    def __init__(self, size: int = BOARD, win: int = WIN):
        self._size = size
        self._win = win
        self._cells: dict[tuple[int, int], str] = {}

    def place(self, row: int, col: int, colour: str) -> bool:
        if not (1 <= row <= self._size and 1 <= col <= self._size):
            return False
        if (row, col) in self._cells:
            return False
        self._cells[(row, col)] = colour
        return True

    def wins(self, row: int, col: int, colour: str) -> bool:
        for d_row, d_col in ((0, 1), (1, 0), (1, 1), (1, -1)):
            run = 1 + self._count(row, col, d_row, d_col, colour) \
                    + self._count(row, col, -d_row, -d_col, colour)
            if run >= self._win:
                return True
        return False

    def _count(self, row: int, col: int, d_row: int, d_col: int, colour: str) -> int:
        total = 0
        row, col = row + d_row, col + d_col
        while self._cells.get((row, col)) == colour:
            total += 1
            row, col = row + d_row, col + d_col
        return total


if __name__ == "__main__":
    sys.exit(main())