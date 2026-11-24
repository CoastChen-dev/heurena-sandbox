#!/usr/bin/env python3
"""Dies immediately: an import-time error. The judge should report
`forfeit:died`, and the refinement step should call it a violation."""

sys.stdin.readline()               # start <color> <seed>
raise RuntimeError("this player cannot even start")