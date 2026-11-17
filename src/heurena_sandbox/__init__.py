"""heurena-sandbox -- run an evaluation package and report what happened.

Give it a package and a set of limits; it starts the package's own judge,
serves that judge's requests for players, and reports a result or a reason
there was none. It does not know what the code is for, who won, or what a
good score is.

    python -m heurena_sandbox --help

Requires root and Linux with cgroup v2, inside WSL. The judge's players are
run through unisolate, which must be installed.
"""

__version__ = "0.1.0"