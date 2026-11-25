"""isolate's `--meta` file, turned into the facts a judge already knows.

The vocabulary does not change. A pack's `_facts` reads `status`, `exitCode`,
`signal`, `cpuMs`, `wallMs`, `memPeakKb`, `reason`, `stderrTail`
(`docs/契约-work载荷与judge接口.md` §1.4), and the `status` **values** stay
the ones unisolate produced: `ok`, `cpu_exceeded`, `wall_exceeded`,
`mem_exceeded`, `killed`, `nonzero_exit`, `signaled`, `internal_error`. That
is what lets the two existing packs change one line each instead of rewriting
their verdict tables.

**Three rules from the meta file that are easy to get wrong, and each has
bitten someone:**

1. **A normal exit has no `status` field at all.** isolate only writes it when
   something went wrong (`isolate.1.txt:376`; CMS has a comment about getting
   this wrong, `Sandbox.py:425-426`). A reader that checks `status == OK` calls
   every success a failure. The absence *is* the success.

2. **`cg-oom-killed` must be tested before `SG`.** An OOM death looks exactly
   like a player's own `kill -9 $$` -- `status:SG exitsig:9` -- and the field
   is the only difference (`调研` §三).

3. **`memPeakKb` comes from `max-rss`, not `cg-mem`.** `cg-mem` is the
   *cgroup's* lifetime peak. Compile and run share a box, so it includes the
   compiler's 291 MB and would report a player that used 100 MB as having used
   a gigabyte (`最终架构` §3.4). `max-rss` is this run's largest process.

   What that costs: `max-rss` is one process's resident peak, so a player that
   forks and spreads its memory across children reads low. The pack's
   `playerMemMb` is still enforced exactly -- `--cg-mem` is a hard limit -- so
   the number reported here is a measurement, not the limit.

The one thing that does **not** come from the meta file is the stderr tail:
isolate writes the child's stderr to whatever the caller gave it, and the
driver keeps the newest bytes of it. It is passed in.
"""

from __future__ import annotations

from . import isolate_runner

# --- the eight statuses, unchanged from unisolate ---------------------------
#
# Written as plain strings because they travel to a judge as JSON.

OK = "ok"
CPU_EXCEEDED = "cpu_exceeded"
WALL_EXCEEDED = "wall_exceeded"
MEM_EXCEEDED = "mem_exceeded"
KILLED = "killed"
NONZERO_EXIT = "nonzero_exit"
SIGNALED = "signaled"
INTERNAL_ERROR = "internal_error"

ALL_STATUSES = (OK, CPU_EXCEEDED, WALL_EXCEEDED, MEM_EXCEEDED, KILLED,
                NONZERO_EXIT, SIGNALED, INTERNAL_ERROR)


def from_meta(meta: dict, *, stderr_tail: str = "",
              killed_by_caller: bool = False) -> dict:
    """The facts dict a `wait` reply carries, from one parsed meta file.

    `meta` is `isolate_runner.read_meta`'s output -- a dict of strings, `{}`
    when the wrapper died before writing one. An empty dict is not an error:
    it means the wrapper was SIGKILLed (the driver shutting down, or an OOM
    killer outside the box), and the honest answer is `internal_error`.

    `killed_by_caller` is the driver's own record that it ended this run on
    purpose. isolate reports that as `SG: Interrupted`, which is
    indistinguishable from an external SIGTERM -- and a judge that killed a
    player because the game ended must not see it as the player dying.
    """
    if not meta:
        return _facts(INTERNAL_ERROR, reason="the run left no meta file; "
                                            "isolate was killed before it could write one",
                      stderr_tail=stderr_tail)

    status = meta.get("status")

    if status is None:
        # No status means the program exited on its own, normally. This is
        # the success case, not a missing field.
        return _facts(OK, exit_code=_int(meta.get("exitcode"), 0),
                      cpu_ms=_seconds_ms(meta.get("time")),
                      wall_ms=_seconds_ms(meta.get("time-wall")),
                      mem_peak_kb=_int(meta.get("max-rss"), 0),
                      reason="exited 0",
                      stderr_tail=stderr_tail)

    if status == "XX":
        # isolate itself failed. Not a fact about the program at all.
        return _facts(INTERNAL_ERROR, reason=meta.get("message", "isolate failed"),
                      cpu_ms=_seconds_ms(meta.get("time")),
                      wall_ms=_seconds_ms(meta.get("time-wall")),
                      stderr_tail=stderr_tail)

    common = {
        "cpu_ms": _seconds_ms(meta.get("time")),
        "wall_ms": _seconds_ms(meta.get("time-wall")),
        "mem_peak_kb": _int(meta.get("max-rss"), 0),
        "stderr_tail": stderr_tail,
    }

    if meta.get("cg-oom-killed") == "1":
        # Before SG, always: the OOM death arrives as SG + exitsig 9, which is
        # also what a player's own SIGKILL looks like.
        return _facts(MEM_EXCEEDED, signal=9,
                      reason=meta.get("message", "killed by the memory limit"),
                      **common)

    if status == "SG":
        if killed_by_caller:
            return _facts(KILLED, signal=_int(meta.get("exitsig"), None),
                          reason="killed by the driver", **common)
        if meta.get("message") == "Interrupted":
            # A SIGTERM/SIGINT to the wrapper. The driver did not do it and
            # the player did not do it: somebody outside ended this run.
            return _facts(KILLED, signal=_int(meta.get("exitsig"), None),
                          reason="interrupted", **common)
        return _facts(SIGNALED, signal=_int(meta.get("exitsig"), None),
                      reason=meta.get("message", "died from a signal"), **common)

    if status == "TO":
        message = meta.get("message", "")
        # The wall-clock timeout says so in its message; the CPU one does not.
        # There is no separate field (`调研` §三 measured both).
        if "wall clock" in message:
            return _facts(WALL_EXCEEDED, reason="wall clock limit exceeded",
                          **common)
        return _facts(CPU_EXCEEDED, reason="CPU limit exceeded", **common)

    if status == "RE":
        return _facts(NONZERO_EXIT, exit_code=_int(meta.get("exitcode"), None),
                      reason=f"exited with status {meta.get('exitcode', '?')}",
                      **common)

    # A status value this module does not know. Reporting it verbatim beats
    # inventing a category, and `internal_error` is the honest bucket.
    return _facts(INTERNAL_ERROR, reason=f"unrecognised isolate status {status!r}",
                  **common)


def compile_outcome(meta: dict, *, stderr_tail: str = "") -> str | None:
    """Why a compile failed, in the driver's words, or None if it did not.

    Used for the `CompileFailed` message. isolate cannot tell a compiler
    failure from a program failure (`调研` §4.6) -- but a compile phase has no
    program to confuse it with, so the mapping is unambiguous here.
    """
    if not meta:
        return "the compile run left no meta file"
    status = meta.get("status")
    if status is None and meta.get("exitcode", "0") == "0":
        return None
    if status == "TO":
        return "compilation timed out"
    if status == "XX":
        return f"isolate failed: {meta.get('message', 'no message')}"
    if meta.get("cg-oom-killed") == "1":
        return "the compiler ran out of memory"
    if status == "SG":
        return f"the compiler was killed by signal {meta.get('exitsig', '?')}"
    if meta.get("exitcode", "0") != "0":
        return f"compilation failed (exit {meta.get('exitcode')})"
    return None


def read_player_meta(path: str) -> dict:
    """`isolate_runner.read_meta`, re-exported so callers need one import.

    Thin on purpose: the parsing is the runner's job (it knows the file's
    provenance), the interpretation is this module's.
    """
    return isolate_runner.read_meta(path)


# --- helpers ---------------------------------------------------------------


def _facts(status: str, *, exit_code: int | None = None,
           signal: int | None = None, cpu_ms: float = 0.0, wall_ms: float = 0.0,
           mem_peak_kb: int = 0, reason: str = "", stderr_tail: str = "") -> dict:
    """One facts dict. The keys are the ones the packs already read."""
    return {
        "status": status,
        "exitCode": exit_code,
        "signal": signal,
        "cpuMs": cpu_ms,
        "wallMs": wall_ms,
        "memPeakKb": mem_peak_kb,
        "reason": reason,
        "stderrTail": stderr_tail,
    }


def _int(value: object, default: int | None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _seconds_ms(value: object) -> float:
    """isolate writes seconds ("1.099"); the facts carry milliseconds."""
    try:
        return round(float(value) * 1000.0, 3)
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "ALL_STATUSES", "OK", "CPU_EXCEEDED", "WALL_EXCEEDED", "MEM_EXCEEDED",
    "KILLED", "NONZERO_EXIT", "SIGNALED", "INTERNAL_ERROR",
    "from_meta", "compile_outcome", "read_player_meta",
]