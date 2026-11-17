#!/usr/bin/env python3
"""A five-in-a-row judge, and the reference for what a judge looks like.

It is deliberately small and deliberately complete: the protocol between a
judge and two players, the violation handling, and the one `finish` that
settles the game. Everything a real judge does that this one skips --
searching, heuristics, opening books -- belongs to the game, not to the
sandbox, and is exactly the part an author should write themselves.

What this file demonstrates:

  - a judge is an executable with a shebang; the sandbox chmods it and execs it
  - it reads the socket path from the environment, not an argument
  - it names its players ("black", "white"), it is not handed numbers
  - `read_line(max_bytes=...)` is the only read; there is no unbounded mode
  - a player breaking the line protocol raises Violation, with the name
  - `finish` is called exactly once, and after it the process may die

The wire protocol between the judge and the players is this judge's own
invention -- four numbers per line, `row col` 1-based, newline-terminated
including the last one. The sandbox knows none of it.
"""

import sys

from rpc_client import Sandbox, Violation

BOARD = 8
WIN = 5

#: A move is at most "8 8\n". Anything longer is not a move.
MAX_LINE = 64

#: Time each player gets, and how much of it may be CPU. Both are required;
#: the sandbox rejects a spawn that leaves either out.
PLAYER_WALL_MS = 20_000
PLAYER_CPU_MS = 10_000
PLAYER_MEM_MB = 64
PLAYER_PROCS = 8


def main() -> int:
    box = Sandbox()
    try:
        black = box.spawn(
            name="black",
            files={"main.py": open("player_black.py", encoding="utf-8").read()},
            command=["python3", "-u", "-I", "main.py"],
            limits={"wallMs": PLAYER_WALL_MS, "cpuMs": PLAYER_CPU_MS,
                    "memMb": PLAYER_MEM_MB, "procLimit": PLAYER_PROCS})

        white = box.spawn(
            name="white",
            files={"main.py": open("player_white.py", encoding="utf-8").read()},
            command=["python3", "-u", "-I", "main.py"],
            limits={"wallMs": PLAYER_WALL_MS, "cpuMs": PLAYER_CPU_MS,
                    "memMb": PLAYER_MEM_MB, "procLimit": PLAYER_PROCS})

        board = Board()
        players = {"black": black, "white": white}
        turn = "black"

        # Black moves first. Each move is: send the board's last move, read the
        # reply. The first turn has no previous move to report, so the judge
        # sends nothing and just reads.
        result = _play(box, board, players, turn)

    except Violation as v:
        # One exception for every way a player misbehaves: a line that never
        # ends, bytes that are not text, a stream that stops mid-line, or a
        # player that stopped listening. The player's name is in the
        # exception, so there is nothing to guess.
        result = {"result": f"{v.player}_violation", "reason": v.kind}
        box.finish(result)
        return 0

    box.finish(result)
    return 0


def _play(box, board, players, turn):
    """Alternate until someone wins, loses, or stops playing.

    Each turn: send the opponent's last move, read one move back.

    The first turn is the exception. A player that waits for input before
    producing output -- the natural shape of a stdin/stdout program -- would
    otherwise deadlock: black waits for a line, the judge waits for black's
    line, and nothing moves until the wall clock. So black is told to move
    first with an explicit marker, and white is later told what black played.
    """
    last_move = None
    first = True

    for _ in range(BOARD * BOARD):
        player = players[turn]

        if first:
            player.write("go\n")        # black's opening move
            first = False
        else:
            player.write(f"{last_move[0]} {last_move[1]}\n")

        line = player.read_line(max_bytes=MAX_LINE)
        if line is None:
            # End of stream between moves. The player is gone; the other one
            # did not lose, so this is a forfeit rather than a win.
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
    return "white" if colour == "black" else "black"


class Board:
    """Just enough of the rules to recognise a win.

    Deliberately plain. A real judge would validate more (it does not check
    that a move is in range before `place` does, for instance), and that is
    fine: the point here is the shape of the judge, not the strength of the
    game.
    """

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