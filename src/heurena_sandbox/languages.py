"""What languages a submission may be written in, and how to run each one.

One shared copy, copied into every evaluation directory beside `rpc_client.py`.
A judge does `import languages` and asks it three things: which files to put in
the player's directory, what command to run, and what limits to use.

**Why shared rather than per-pack.** A judge already carries its own `LIMITS`,
and those numbers drifted: the reverse-renju pack ran with a 60-second player
wall clock inside a 40-second evaluation for weeks, and nothing noticed until a
checker compared them. Compile commands and per-language memory budgets would
drift the same way and be harder to see -- a wrong `-O` flag still produces a
working program, just a slower one. One file, one set of numbers.

**Why the compiler lives in the command, not in `runner.py`.** `runner.py` is
generic: it takes the source, the output path, and whatever compiler invocation
follows, and it never needs editing when a language is added. Adding a compiled
language is one entry in `LANGUAGES`.

**What this module does not do.** It does not decide whether a language is
*offered* -- the server has no per-problem language list, and neither does
this. Every language here is available on every problem. Keeping the list short
is the only thing that keeps that honest.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

#: The generic compile-then-exec launcher, shipped into the player's directory
#: for compiled languages. A compiled player's process *becomes* the program
#: (`os.execv`), so the judge talks to it exactly as it talks to an interpreted
#: one -- no wrapper process in between, and no change to the protocol.
#:
#: Exit code 2 means "the build failed". That value is unambiguous: after a
#: successful compile the runner no longer exists, so a player's own exit code
#: cannot be confused with it.
RUNNER_SOURCE = '''\
"""Compile, then become the program. Exit 2 means the build failed.

Started as:  runner.py <source> <output> <compiler> [args...] [-- link-args...]

Everything before `--` goes before the source; everything after it goes after.
That split is not cosmetic: **linker libraries must follow the object that
needs them**, so `-lm` placed before `main.c` fails with "undefined reference
to sqrt". The gcc invocation this runner builds is

    <compiler> [args...] -o <output> <source> [link-args...]

which is the order the toolchain expects.

The compile runs with the player's own CPU, memory and process limits --
the cage is already around this process, so the build pays the same budget the
program will. On success `execv` replaces this process, keeping the same pid,
stdin and stdout, which is why the judge sees no difference.
"""
import os
import subprocess
import sys

argv = sys.argv[1:]
if "--" in argv:
    split = argv.index("--")
    head, link_args = argv[:split], argv[split + 1:]
else:
    head, link_args = argv, []

if len(head) < 3:
    sys.stderr.write("runner: need <source> <output> <compiler>\\n")
    sys.exit(2)

source, output, *compiler = head
build = subprocess.run([*compiler, "-o", output, source, *link_args],
                       capture_output=True, text=True)
if build.returncode != 0:
    # The judge turns this into a platform violation, not a loss: a program
    # that does not compile cannot play, and leaving it in the pool would cost
    # one evaluation per match until someone resubmits.
    sys.stderr.write(build.stderr[:2000])
    sys.exit(2)

os.execv("./" + output, ["./" + output])
'''


@dataclass(frozen=True)
class Language:
    """One language, and everything needed to run a submission in it."""

    #: Suffix of the file the player's program is written to. Also the suffix
    #: the server appends to `player_a`/`player_b` in the record's `files`, so
    #: the judge can recover the language from the filename alone.
    suffix: str

    #: The file map for the player's directory, given its source.
    files: Callable[[str], "dict[str, str]"]

    #: The spawn command. Callables rather than tuples so a language that needs
    #: the source's name can build it; every caller passes no arguments today.
    command: Callable[[], "list[str]"]

    #: The player's limits, adjusted from the pack's stated base.
    #:
    #: The base comes from the pack's `LIMITS` (the Python figures). A language
    #: that needs more -- a compiler's peak memory -- says so here, once.
    limits: Callable[["dict[str, int]"], "dict[str, int]"]


def _python(source: str) -> dict[str, str]:
    return {"main.py": source}


def _cpp(source: str) -> dict[str, str]:
    return {"main.cpp": source, "runner.py": RUNNER_SOURCE}


def _c(source: str) -> dict[str, str]:
    return {"main.c": source, "runner.py": RUNNER_SOURCE}


LANGUAGES: dict[str, Language] = {
    "python": Language(
        suffix=".py",
        files=_python,
        command=lambda: ["python3", "-u", "-E", "-s", "main.py"],
        # `-E` ignores every `PYTHON*` environment variable and `-s` skips only
        # the *user* site directory (`~/.local/lib`), which is empty when HOME
        # is the player's work directory. System site-packages stay on
        # `sys.path`, so a player can `import numpy`; `-S` (the previous flag)
        # dropped them too, which made every third-party library unreachable.
        # The script's own directory is still `sys.path[0]`, so `import renju`
        # keeps working.
        limits=lambda base: dict(base),
    ),
    "cpp": Language(
        suffix=".cpp",
        files=_cpp,
        command=lambda: ["python3", "-u", "-E", "-s", "runner.py",
                         "main.cpp", "prog", "g++", "-O2", "-std=c++17"],
        # Measured on the deployment host (2026-11-25), peak RSS of one compiler:
        #
        #     <cstdio>              12 MB
        #     <bits/stdc++.h>      181 MB
        #     Eigen/Dense          260 MB
        #     Eigen Dense+Sparse   291 MB
        #
        # The compile peak does not stack with the run peak: runner.py `execv`s
        # into the program, so the compiler is gone before the program starts
        # allocating. The per-player figure only has to cover max(compile, run),
        # and the heaviest measured runtime is 36 MB (1M-entry table plus a
        # 200k-entry unordered_map).
        #
        # Two players compile at the same time in one cgroup, so the *pack's*
        # totalMemoryMb has to cover two of these -- 583 MB at the worst
        # measured header set. 512 per player leaves 221 MB of headroom over
        # the 291 MB worst case; at 384 it would be 93 MB, which is thin for a
        # header set nobody has tried yet. Overshooting a memory limit surfaces
        # as `compile_failed`, which does not say "out of memory", so the
        # headroom is worth more than the megabytes.
        #
        # **Must match `DEFAULT_LANGUAGE_MEM_MB` in
        # server/src/heurena_server/core/checkpack.py.**
        limits=lambda base: {**base, "memMb": max(base.get("memMb", 0), 512)},
    ),
    "c": Language(
        suffix=".c",
        files=_c,
        # `-lm` comes **after** the source, which is why it follows the `--`
        # separator: putting it before `main.c` fails to link `sqrt` (measured
        # 2026-11-25: `undefined reference to 'sqrt'`). C submissions reach for
        # `sqrt`/`pow` in any geometry or scoring problem, so the library is
        # linked unconditionally -- it costs nothing when unused.
        # `-std=c17` and `-O2` match the C++ entry so the two are comparable.
        command=lambda: ["python3", "-u", "-E", "-s", "runner.py",
                         "main.c", "prog", "gcc", "-O2", "-std=c17",
                         "--", "-lm"],
        # Same 512 as `cpp`, and it must stay the same: the number is the
        # per-player ceiling for every compiled language, and the pack's
        # `totalMemoryMb` is sized against it. See the comment on `cpp` for the
        # measurements. **Must match `DEFAULT_LANGUAGE_MEM_MB` in
        # server/src/heurena_server/core/checkpack.py.**
        limits=lambda base: {**base, "memMb": max(base.get("memMb", 0), 512)},
    ),
}


#: Suffixes the server may put on `player_a`/`player_b`. Kept as a function
#: rather than a second dict so there is one place that knows each suffix.
def for_suffix(suffix: str) -> Language:
    """The language for a file suffix, or raise.

    **Raising is the point.** The suffix arrived from the record's filename,
    which the server built from a submission's language. An unknown suffix
    means the two sides disagree about the language list -- the server accepted
    something this sandbox cannot run. Falling back to Python would run a C++
    file through the Python interpreter and report a page of syntax errors that
    have nothing to do with the real problem.
    """
    for language in LANGUAGES.values():
        if language.suffix == suffix:
            return language
    raise KeyError(
        f"no language for suffix {suffix!r}; this sandbox runs "
        f"{sorted(lang.suffix for lang in LANGUAGES.values())}. The server "
        f"offered a language this sandbox does not know.")


def for_name(name: str) -> Language:
    """The language for a player file name (`player_a.cpp`).

    Its own function because this is how a judge actually finds out: dispatch
    names the file after the submission's language, and the judge globs for it.
    """
    dot = name.rfind(".")
    if dot < 0:
        raise KeyError(f"{name!r} has no suffix; cannot tell what language it is")
    return for_suffix(name[dot:])