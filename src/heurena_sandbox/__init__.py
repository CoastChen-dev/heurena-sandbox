"""heurena-sandbox -- run an evaluation package and report what happened.

Give it a package and a set of limits; it starts the package's own judge,
serves that judge's requests for players, and reports a result or a reason
there was none. It does not know what the code is for, who won, or what a
good score is.

    python -m heurena_sandbox --help

Runs as an ordinary user on Linux with cgroup v2, inside WSL. The only
privileged component is `isolate` itself (setuid root); the service account
must be in the `isolate` group. Judging and players all live inside isolate
boxes -- the driver creates none of its own.
"""

__version__ = "0.2.0"