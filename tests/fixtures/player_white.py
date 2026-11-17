"""White answers on the second row, and never blocks black's line.

It plays a fixed sequence that is harmless: if it tried to block, the game
would last longer and the fixture would be testing the game rather than the
sandbox.
"""
import sys


def main():
    row = 2
    column = 0
    for line in sys.stdin:
        if line.strip() == "go":
            continue        # the judge saying "you move first"
        column = min(column + 1, 8)
        print(f"{row} {column}", flush=True)


if __name__ == "__main__":
    main()