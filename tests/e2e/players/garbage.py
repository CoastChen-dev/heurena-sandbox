#!/usr/bin/env python3
"""Prints a line the protocol does not allow. The judge should report
`protocol:unreadable` and give the game to the other side."""

import sys

sys.stdin.readline()                 # start <color> <seed>
print("I refuse to play by these rules", flush=True)
sys.stdin.readline()