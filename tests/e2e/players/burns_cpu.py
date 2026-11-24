#!/usr/bin/env python3
"""Burns CPU until the limit kills it, never answering.

The judge is waiting for a reply, the process dies of `cpu_exceeded`, and the
verdict should name that limit rather than a generic word.
"""

import sys
import time


def main():
    sys.stdin.readline()           # start <color> <seed>
    deadline = time.process_time() + 3600
    while time.process_time() < deadline:
        pass


if __name__ == "__main__":
    main()