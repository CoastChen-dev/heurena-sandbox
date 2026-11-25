"""`python -m heurena_sandbox` -- the entry point.

Order matters here more than it looks:

  1. parse arguments           so --help works without a token
  2. --show-token and return   a pure file operation, needs no lock
  3. smoke checks              cgroup v2, isolate, tmp root
  4. take the lock             one sandbox per machine
  5. clean up leftovers        our own temp tree, and the box id range
  6. run                       poll, admit, evaluate, report

**No root, and no UNISOLATE_POOL_SIZE.** Both were properties of unisolate: it
created cgroups (root) and handed out uids from an in-process pool (an
environment variable read at import time). isolate is setuid and a box id is
its own uid, so neither exists here -- and their absence is most of the reason
this process no longer needs to be root.
"""

from __future__ import annotations

import argparse
import sys

from . import __version__, config


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="heurena-sandbox",
        description="Run evaluation packages and report results to a server. "
                    "Runs as an ordinary user in the isolate group; isolate "
                    "itself is the only setuid component.",
        epilog="One sandbox per host: it holds the whole box id range, so a "
               "second instance would hand out ids the first is using.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    p.add_argument("--server-url", metavar="URL",
                   help="base URL of the server, e.g. https://example.org")
    p.add_argument("--show-token", action="store_true",
                   help="print the device token and exit; paste it into the "
                        "server's sandbox whitelist")

    p.add_argument("--token-file", metavar="PATH", default=config.TOKEN_FILE,
                   help=f"where the device token lives (default: {config.TOKEN_FILE})")
    p.add_argument("--tmp-root", metavar="PATH", default=config.TMP_ROOT,
                   help=f"evaluation directories (default: {config.TMP_ROOT})")
    p.add_argument("--lock-file", metavar="PATH", default=config.LOCK_FILE,
                   help=f"single-instance lock (default: {config.LOCK_FILE})")

    p.add_argument("--reserve-mb", type=int, default=config.RESERVE_MB,
                   metavar="MB",
                   help=f"memory kept for WSL itself (default: {config.RESERVE_MB})")
    p.add_argument("--log-level", default="info",
                   choices=("debug", "info", "warning", "error"),
                   help="how much to print (default: info)")

    # Testing hooks. Not part of the documented interface.
    p.add_argument("--print-paths", action="store_true", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.print_paths:
        from . import paths
        print(f"token       {args.token_file}")
        print(f"tmp root    {args.tmp_root}")
        print(f"lock        {args.lock_file}")
        print(f"isolate     {config.ISOLATE_BIN}")
        print(f"box ids     {config.BOX_ID_FIRST}..{config.BOX_ID_LAST}")
        print(f"host        {paths.cli_identity()}")
        return 0

    # --- token: a file operation, no lock ---------------------------------
    from .token import TokenError, load_or_create

    try:
        token = load_or_create(args.token_file)
    except TokenError as e:
        print(f"heurena-sandbox: {e}", file=sys.stderr)
        return 2

    if args.show_token:
        print(token)
        return 0

    if not args.server_url:
        print("heurena-sandbox: --server-url is required unless --show-token "
              "is given", file=sys.stderr)
        return 2

    # --- smoke checks ------------------------------------------------------
    from ._preflight import PreflightError, check

    try:
        check(token_file_mode_checked=True)
    except PreflightError as e:
        print(f"heurena-sandbox: {e}", file=sys.stderr)
        return 2

    # --- one sandbox per machine ------------------------------------------
    from .lock import AlreadyRunning, Lock

    single = Lock(args.lock_file)
    try:
        single.acquire()
    except AlreadyRunning as e:
        print(f"heurena-sandbox: {e}", file=sys.stderr)
        return 3
    except OSError as e:
        print(f"heurena-sandbox: {e}", file=sys.stderr)
        return 2

    # --- clean, then run ---------------------------------------------------
    from .supervisor import Supervisor

    log = _make_log(args.log_level)
    try:
        return Supervisor(
            token=token,
            server_url=args.server_url,
            tmp_root=args.tmp_root,
            reserve_mb=args.reserve_mb,
            lock=single,
            log=log,
        ).run()
    finally:
        single.release()


def _make_log(level: str):
    """A tiny logger: one line per event, no configuration, no dependencies.

    Deliberately not the `logging` module. This process prints to a terminal
    in WSL, the operator is the only reader, and a timestamp and a letter are
    all the structure anyone needs.

    A class rather than a function with attributes: `Evaluation` and
    `Supervisor` call `.info` / `.warning` / `.error` on it, and a function
    with attributes bolted on makes that contract invisible -- a test that
    passed a plain function would fail inside the evaluation, during teardown,
    where the failure is hardest to read.
    """
    import time

    levels = {"debug": 10, "info": 20, "warning": 30, "error": 40}
    threshold = levels[level]

    class Log:
        def _emit(self, severity: str, msg: str, *fmt_args) -> None:
            if levels[severity] < threshold:
                return
            stamp = time.strftime("%H:%M:%S")
            text = msg % fmt_args if fmt_args else msg
            print(f"{stamp} {severity[0].upper()} {text}",
                  file=sys.stderr, flush=True)

        def debug(self, msg, *a):
            self._emit("debug", msg, *a)

        def info(self, msg, *a):
            self._emit("info", msg, *a)

        def warning(self, msg, *a):
            self._emit("warning", msg, *a)

        def error(self, msg, *a):
            self._emit("error", msg, *a)

    return Log()


if __name__ == "__main__":
    sys.exit(main())