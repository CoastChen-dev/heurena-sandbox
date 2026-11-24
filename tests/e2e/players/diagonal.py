#!/usr/bin/env python3
"""Plays the diagonal (0,0), (1,1), (2,2) ... and falls back to the first
empty square once the diagonal runs out or the opponent takes a cell.

Two of these make a long game with no five in it: the diagonal alternates
colour, and the fallback fills what is left in reading order. That is the case
proving a long game is still recorded correctly, not just that a five-move
win arrives fast.

Protocol, as `statement.md` describes it: read one line, write one line.
"""

import sys

SIZE = 15


def main():
    header = sys.stdin.readline().split()
    if not header or header[0] != "start":
        return

    taken = set()
    step = 0

    def choose():
        nonlocal step
        while step < SIZE and (step, step) in taken:
            step += 1
        if step < SIZE:
            move = (step, step)
            step += 1
            return move
        for r in range(SIZE):
            for c in range(SIZE):
                if (r, c) not in taken:
                    return (r, c)
        return None

    for line in sys.stdin:
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "end":
            return
        if parts[0] == "move":
            r, c = int(parts[1]), int(parts[2])
            if r >= 0:
                taken.add((r, c))
        elif parts[0] != "pass":
            continue

        move = choose()
        if move is None:
            print("pass", flush=True)
            continue
        taken.add(move)
        print(f"move {move[0]} {move[1]}", flush=True)


if __name__ == "__main__":
    main()