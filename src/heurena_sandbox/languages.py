"""What languages a submission may be written in, and how each is built.

Driver-side. The judge no longer sees this module: under the new interface
(`docs/契约-work载荷与judge接口.md` §2) a pack says `box.spawn("a")` and the
driver decides the file name, the command and the limits from the `/work`
payload. That moved every number in here from "a pack's problem" to "the
platform's problem", which is the point -- the old file existed because two
packs' `LIMITS` had already drifted apart.

**Three names per language, and they have to agree.**

    source_name   the file the source is written to, beside the artifact
    compile_argv  what builds it, or None when there is nothing to build
    run_argv      what runs it, with the sandbox's cwd being the player's dir

`compile_argv` writes to a *staging* name supplied by the caller
(`isolate_runner`), not to the final artifact: a compiler is not obliged to
remove a half-written output when it fails, and the driver's second check on
a successful compile is that the artifact is there. The rename is the
driver's, after the compiler has exited zero.

**Why `-O2` and a fixed standard.** A submission is judged on speed; an
optimisation level that differed between two runs of the same source would
make the CPU measurement meaningless. One flag set, every time, for everybody.

**Why C links `-lm` unconditionally.** It comes *after* the source: putting
it before fails to link `sqrt` (measured 2026-11-25). Geometry and scoring
problems reach for `sqrt`/`pow`, it costs nothing when unused, and a
conditional link would need to know what the source imports.

**Every command is an absolute path.** isolate calls `execve` directly on the
argv it is given; it does not search `PATH`. Measured 2026-11-25: with
`-E PATH=/usr/bin:/bin` set, `g++` still fails with `execve("g++"): No such
file or directory`, while `/usr/bin/g++` works. The earlier research used
absolute paths throughout and so did not notice. A relative command is not a
portability win here -- it is a program that cannot start.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Language:
    """One language, and everything the driver needs to run a submission in it."""

    #: The contract's name for it (`/work`'s `players.<side>.language`).
    name: str

    #: Where the source is written inside the player's directory.
    source_name: str

    #: The build command, given the output's name; None means "nothing to
    #: build". Relative paths: the sandbox's cwd is the player's directory.
    build: Callable[[str], "list[str]"] | None

    #: What to exec for the run phase.
    run: Callable[[], "list[str]"]


#: Absolute paths on purpose -- isolate does not search PATH (see the module
#: docstring). These are the interpreter and compilers the deployment host has.
PYTHON = "/usr/bin/python3"
GXX = "/usr/bin/g++"
GCC = "/usr/bin/gcc"


def _python_run() -> list[str]:
    # `-E` ignores every `PYTHON*` environment variable and `-s` skips only the
    # *user* site directory. System site-packages stay on `sys.path`, so a
    # player can `import numpy`; `-S` would drop them too. The script's own
    # directory is `sys.path[0]`, so `import renju` keeps working -- which is
    # how the pack's declared `resources` reach a player.
    return [PYTHON, "-u", "-E", "-s", "main.py"]


def _cpp_build(out: str) -> list[str]:
    return [GXX, "-O2", "-std=c++17", "main.cpp", "-o", out]


def _c_build(out: str) -> list[str]:
    return [GCC, "-O2", "-std=c17", "main.c", "-o", out, "-lm"]


LANGUAGES: dict[str, Language] = {
    "python": Language(
        name="python",
        source_name="main.py",
        build=None,
        run=_python_run,
    ),
    "cpp": Language(
        name="cpp",
        source_name="main.cpp",
        build=_cpp_build,
        run=lambda: ["./prog"],
    ),
    "c": Language(
        name="c",
        source_name="main.c",
        build=_c_build,
        run=lambda: ["./prog"],
    ),
}

#: The languages a submission may declare, as a tuple for error messages.
NAMES = tuple(LANGUAGES)


def for_language(name: object) -> Language:
    """The language a `/work` payload names, or raise `KeyError`.

    **Raising is the point.** An unknown language means the server accepted a
    submission this driver cannot run. Falling back to Python would run a C++
    file through the interpreter and report a page of syntax errors that have
    nothing to do with the real problem.
    """
    try:
        return LANGUAGES[name]
    except (KeyError, TypeError):
        raise KeyError(
            f"unknown language {name!r}; this driver runs {', '.join(NAMES)}"
        ) from None


__all__ = ["Language", "LANGUAGES", "NAMES", "for_language",
           "PYTHON", "GXX", "GCC"]