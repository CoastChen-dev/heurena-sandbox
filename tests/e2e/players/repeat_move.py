#!/usr/bin/env python3
"""Plays the same square every turn. The judge should report `illegal_move`
and give the game to the other side."""

import sys


def main():
    sys.stdin.readline()             # start <color> <seed>
    while True:
        print("move 7 7", flush=True)
        line = sys.stdin.readline()
        if not line:
            return
        if line.split()[:1] == ["end"]:
            return


if __name__ == "__main__":
    main()