#!/usr/bin/env python3
"""A gomoku player that blocks: the first empty cell in reading order.

Slow to lose and fast to write. Used against `diagonal` the judge's line
check sees a block, so the game runs longer than five moves -- which is the
point: one scenario that is not decided on move five.
"""

import sys

SIZE = 15


def main():
    header = sys.stdin.readline().split()
    if not header or header[0] != "start":
        return
    color = header[1] if len(header) > 1 else "black"

    board = [[None] * SIZE for _ in range(SIZE)]
    my_turn = color == "black"

    while True:
        line = sys.stdin.readline()
        if not line:
            return
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "end":
            return
        if parts[0] == "move":
            r, c = int(parts[1]), int(parts[2])
            if r >= 0:
                board[r][c] = "opponent"
            my_turn = True
        elif parts[0] == "pass":
            my_turn = True

        if not my_turn:
            continue

        for r in range(SIZE):
            for c in range(SIZE):
                if board[r][c] is None:
                    board[r][c] = "me"
                    print(f"move {r} {c}", flush=True)
                    my_turn = False
                    break
            else:
                continue
            break


if __name__ == "__main__":
    main()