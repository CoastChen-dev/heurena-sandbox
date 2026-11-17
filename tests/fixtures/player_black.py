"""Black plays the first row left to right: five in a row, quickly.

The fixture has one job: produce a decisive game in a few moves so the
end-to-end tests finish in under a second. It is not a good player and does
not try to be.

The protocol is this fixture's own invention and has nothing to do with the
sandbox:

    "go\\n"       the judge saying "you move first"
    "R C\\n"      the opponent's last move; answer with yours

Every line ends with a newline and every reply is flushed. Both are the
player's obligation: a line that never ends is a protocol violation, and an
unflushed line is a player that spent its time saying nothing.
"""
import sys


def main():
    column = 0
    for line in sys.stdin:
        # "go" and a move both mean it is black's turn. The difference is only
        # that the first turn has no opponent move to look at.
        if line.strip() != "go":
            try:
                int(line.split()[0]), int(line.split()[1])
            except (ValueError, IndexError):
                return      # not our protocol; stop rather than guess

        column = min(column + 1, 8)
        print(f"1 {column}", flush=True)
        if column >= 5:
            return          # five in a row; the judge will notice


if __name__ == "__main__":
    main()