"""How to drive isolate: one box, two `--run`s, three exit codes.

This is the boundary from `docs/契约-work载荷与judge接口.md` §四, and it is
deliberately small. Nothing here knows what an evaluation is, what a player
is, or what a CPU millisecond means. It knows isolate's command line, its
meta file, and the fact that a box has to be cleaned before it is created.

The three invariants the driver relies on:

  1. `compile_in_box` that fails leaves **no artifact** in `ev_dir`.
  2. `reset_box` leaves every file in `ev_dir` in place (`--init` clears the
     box directory, which is why artifacts live outside it).
  3. once the `Popen` from `run_in_box` has been waited for, `meta_path` has
     already been written.

Each is enforced here rather than promised, and each has a test that would
fail if it stopped being true. They are what lets the driver treat a player
as "compiled, then run" without knowing anything about isolate.

**Why the artifact is staged.** g++ is not required to remove a half-written
output file when it fails, and "the artifact exists" is the driver's second
check on a successful compile (isolate cannot tell a compiler failure from a
program failure -- `调研-isolate最佳实践.md` §4.6). So the compiler writes
`.prog.tmp` and this module renames it to `prog` only after the compiler
exited zero **and** the file is there. A failed compile therefore cannot
leave something that looks like an artifact.

**Why every box call is `--cg`.** isolate refuses to mix: a box created with
`--cg` cannot be used without it and vice versa. Passing it unconditionally
removes the chance of getting that wrong in one of the five call sites.

**Why `--silent`.** Without it isolate writes `OK (0.001 sec real, ...)` to
stderr, interleaved with the program's own output, and the driver's only
source of a player's diagnostics is that stderr (`调研` §三). With it, the
pipe carries the program's output and nothing else. isolate's own fatal
messages still appear -- they are the exit-2 case, and they are exactly what
a reader needs there.
"""

from __future__ import annotations

import os
import subprocess

from . import config

#: Where the box directory is mounted inside the sandbox. Every `--run` gets
#: `-c /box` so a relative argv ("./prog", "main.py") means the same thing for
#: the driver and for the program.
BOX_CWD = "/box"

#: The artifact a compiled language produces, inside `ev_dir`. Read by the
#: driver only as "did the compile work"; the run argv refers to it as
#: `./prog`.
ARTIFACT = "prog"

#: Staging name for the compiler's output. Starts with a dot so it is never
#: mistaken for the artifact, and is removed whether the compile worked or not.
_STAGING = ".prog.tmp"

#: isolate's own exit codes (`isolate.1.txt:403-406`, verified against all
#: eight endings in `调研-isolate最佳实践.md` §三).
EXIT_OK = 0        # the sandbox ran; the program's own status is in the meta
EXIT_PROGRAM = 1   # the sandbox ran; the program failed (RE/SG/TO/OOM)
EXIT_ISOLATE = 2   # the sandbox itself failed. Not the program's fault.


class IsolateError(Exception):
    """isolate itself failed: exit 2, `status:XX`, or it could not be run.

    Never the player's fault, and always worth retrying somewhere else. The
    driver reports these as `internal_error` so the server re-dispatches
    rather than recording a loss.
    """


class CompileFailed(Exception):
    """The submission does not build. A fact about the source, not the box.

    `stderr` is the compiler's output with the box path stripped: the judge
    shows it to a person, and `/var/lib/isolate/1007/box/main.cpp` names a box
    that will not exist by the time anyone reads it (`最终架构` §七).
    """

    def __init__(self, reason: str, stderr: str = ""):
        self.reason = reason
        self.stderr = stderr
        super().__init__(f"{reason}: {stderr}" if stderr else reason)


# --- the five calls --------------------------------------------------------


def compile_in_box(*, box_id: int, ev_dir: str, language: str,
                   timeout_ms: int) -> None:
    """Build the submission in `ev_dir`, or raise `CompileFailed`.

    One `--run` of the compiler with its own limits: a compiler wants far more
    memory and more processes than the program it produces (measured peak
    291 MB for a template-heavy include set, and g++ needs at least three
    processes: driver, cc1plus, linker). Those are this module's constants,
    not the pack's -- a pack states what a *player* may use, and compiling is
    the platform's cost, not the player's budget.

    Python has nothing to build, so it gets a syntax check instead: the same
    interpreter parses the source and reports a `SyntaxError` the same way a
    compiler reports one. That turns "this submission cannot run" into a
    compile failure at spawn time rather than a mysterious death on the first
    move. `-B` keeps it from writing `__pycache__` into the player's
    directory.

    **It initialises the box first.** `--run` refuses an id that was never
    `--init`ed ("Box not found"), and the contract's four functions do not say
    who does that for the first phase. Doing it here makes each phase start from
    a clean box, which is also what `reset_box` does between them -- so the rule
    a reader has to hold is one sentence: *every phase begins with a reset*.
    """
    from . import languages

    _require_dir(ev_dir)
    lang = languages.for_language(language)

    meta_path = os.path.join(ev_dir, ".compile.meta")
    _unlink(meta_path)
    _unlink(os.path.join(ev_dir, _STAGING))

    reset_box(box_id=box_id)

    build = lang.build
    argv = build(_STAGING) if build is not None else _syntax_check_argv(lang)

    result = _run_isolate(
        box_id=box_id,
        args=[
            f"--cg-mem={config.COMPILE_MEM_KB}",
            f"--processes={config.COMPILE_PROCESSES}",
            f"--time={_seconds(timeout_ms)}",
            f"--wall-time={_seconds(timeout_ms * 2)}",
            "--silent",
            f"--meta={meta_path}",
            "-c", BOX_CWD,
            "-E", "PATH=/usr/bin:/bin",
            "--dir=box=",
            f"--dir=box={ev_dir}:rw",
            "--run",
            "--",
            *argv,
        ],
        capture=True,
    )

    raw = read_meta(meta_path)
    stderr = _clean_stderr(result.stderr)

    if result.returncode == EXIT_ISOLATE or raw.get("status") == "XX":
        raise IsolateError(
            f"isolate failed during compile: {raw.get('message') or stderr or 'no message'}")

    if raw.get("status") == "TO":
        _unlink(os.path.join(ev_dir, _STAGING))
        raise CompileFailed("compilation timed out", stderr)

    if raw.get("exitcode", "0") != "0":
        # Invariant 1: nothing that looks like an artifact survives a failed
        # compile. g++ is not obliged to remove a half-written output, and the
        # driver's second check is "the artifact is there" -- so the staging
        # file goes, whether this function wrote it or the compiler did.
        _unlink(os.path.join(ev_dir, _STAGING))
        raise CompileFailed("compilation failed", stderr)

    if lang.build is not None:
        staged = os.path.join(ev_dir, _STAGING)
        if not os.path.isfile(staged):
            # Exit zero and no output. A compiler that "succeeded" without
            # producing anything did not succeed; the driver must not go on to
            # run a file that is not there.
            raise CompileFailed(
                "the compiler exited 0 but produced no executable", stderr)
        # **No chmod here.** The file was written by the box uid (1000xx), and
        # a `chmod` by this process on a file it does not own is EPERM -- which
        # is what "spawn_failed: Operation not permitted" was, the first time
        # a C++ player was compiled. g++ already sets the execute bit on its
        # output, and if it did not the run phase would fail with a clear
        # message rather than a permissions error from the driver.
        #
        # `os.replace` rather than a copy: the artifact must appear whole or
        # not at all, and the driver's second check is "it exists".
        os.replace(staged, os.path.join(ev_dir, ARTIFACT))

    _unlink(meta_path)


def reset_box(*, box_id: int) -> None:
    """Clear the box so a second `--run` starts from zero.

    `--init` is the only thing that resets `cg-mem` and `cg-oom-killed`
    (writing `memory.peak` back does nothing -- `最终架构` §一.2), and it does
    that by **destroying the box directory**. Anything the first phase left
    there is gone; anything in `ev_dir` is a bind mount and survives, which is
    invariant 2 and the reason artifacts are not kept in the box.

    Cleanup first, then init: `--init` on a box whose previous run left a
    process or a dying cgroup fails, and an idempotent `--cleanup` beforehand
    removes that window (`调研` §零.2, CMS's `Sandbox.py:304-309`).
    """
    _cleanup_once(box_id)
    result = _run_isolate(
        box_id=box_id, args=["--init"], capture=True)
    if result.returncode != EXIT_OK:
        raise IsolateError(
            f"isolate --init failed for box {box_id}: "
            f"{_clean_stderr(result.stderr) or result.stdout.strip()}")


def run_in_box(*, box_id: int, ev_dir: str, argv: list[str], limits: dict,
               meta_path: str, stdin, stdout,
               stderr=None, env: dict | None = None) -> subprocess.Popen:
    """Start one `--run` and hand back the wrapper process.

    The caller waits, kills and reads the meta; this returns immediately so a
    judge can hold two of these at once and relay between them.

    **`stderr` is an extension to the contract's signature.** The contract
    lists `stdin` and `stdout` only, and a player's diagnostics have to reach
    the judge's facts somehow. `None` means "give me a pipe" -- the caller
    must drain it, or a program that writes more than a pipe buffer to stderr
    blocks forever. `subprocess.STDOUT` merges it into `stdout`, which is what
    the judge itself wants (one stream, one drain thread).

    **`argv` runs with cwd `/box`.** So `["./prog"]` and
    `["python3", "-u", "-E", "-s", "main.py"]` both resolve inside the
    mounted directory, and nothing has to guess the host path of a file the
    sandbox sees under a different name.

    **The environment is a whitelist.** isolate clears it; `env` is what the
    program gets, plus `PATH`. The player default forces BLAS single-threaded
    (`最终架构` §6.2) -- not a courtesy: `--processes` counts threads, and
    OpenBLAS opens one per core, so numpy cannot start at all under a
    `procLimit` of 8 without it.
    """
    _require_dir(ev_dir)
    environment = dict(config.PLAYER_ENV if env is None else env)
    environment.setdefault("PATH", "/usr/bin:/bin")

    args = [
        "--cg",
        f"--cg-mem={int(limits['playerMemMb']) * 1024}",
        f"--processes={int(limits['procLimit'])}",
        f"--wall-time={_seconds(limits['wallMs'])}",
        # Resource protection only, not a verdict: a program that catches the
        # write error and exits zero is still a program that exited zero
        # (`调研` §四). 64 MB covers anything a player legitimately writes.
        f"--fsize={config.RUN_FSIZE_KB}",
        "--silent",
        f"--meta={meta_path}",
        "-c", BOX_CWD,
    ]
    if limits.get("cpuMs"):
        args.append(f"--time={_seconds(limits['cpuMs'])}")
    for name, value in environment.items():
        args.append(f"-E{name}={value}")
    args += [
        "--dir=box=",
        # No `:rw`: the bare rule is a read-only bind. The default rule is
        # `box=./box:rw`, so the empty rule above is what has to be deleted
        # first -- adding a rule does not override it (`调研` §一).
        f"--dir=box={ev_dir}",
        "--run",
        "--",
        *argv,
    ]

    command = [config.ISOLATE_BIN, f"--box-id={box_id}", *args]
    try:
        return subprocess.Popen(
            command,
            stdin=stdin,
            stdout=stdout,
            stderr=subprocess.PIPE if stderr is None else stderr,
            # Unbuffered: the caller reads this pipe with select() and
            # os.read(), and a buffered file object would hide bytes inside
            # its own buffer where select cannot see them.
            bufsize=0,
            close_fds=True,
            # **Its own session, and this is load-bearing.** `PlayerRun.kill`
            # does `killpg(getpgid(wrapper))`. Without a new session the
            # wrapper shares the driver's process group, so that call would
            # SIGKILL the driver -- which is exactly what happened the first
            # time this ran (the test runner died mid-test with no output).
            # It also means a Ctrl-C on the driver's terminal does not reach
            # into a running player: the driver decides when a player dies.
            start_new_session=True,
        )
    except OSError as e:
        raise IsolateError(f"cannot execute {config.ISOLATE_BIN}: {e}") from e


def cleanup_box(*, box_id: int) -> bool:
    """Remove the box. Idempotent; retried once; True when it is gone.

    A cleanup can fail for one reason that fixes itself: the previous `--run`
    was killed and its cgroup is still draining, so `rmdir` returns EBUSY.
    Cleanup *does* kill what is left, so a second attempt half a tick later
    usually succeeds (`调研` §二 measured 3/3). The retry is here rather than
    at every call site because every call site would get it wrong the same
    way.
    """
    for attempt in (1, 2):
        if _cleanup_once(box_id):
            return True
        if attempt == 1:
            import time
            time.sleep(config.CLEANUP_RETRY_S)
    return False


def read_meta(path: str) -> dict:
    """The meta file as a dict of strings, or `{}` if there is none.

    Not an error: a missing meta means the wrapper died before it could write
    one (SIGKILL, most likely), and the caller's job then is to say "we do not
    know how this ended" rather than to raise. A half-written file is the same
    story, so unparsable lines are skipped.

    Note what is *not* here: `status` is absent on a normal exit. isolate only
    writes it when something went wrong (`isolate.1.txt:376`), and a reader
    that checks for `status == OK` will call every success a failure. The
    driver's facts module is where that rule lives.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return {}

    out = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            out[key.strip()] = value.strip()
    return out


# --- internals -------------------------------------------------------------


def _run_isolate(*, box_id: int, args: list[str], capture: bool) -> subprocess.CompletedProcess:
    """Run one isolate command to completion.

    `--cg` is prepended here rather than at each call site: isolate refuses to
    mix a cgroup box and a non-cgroup one ("Options related to control groups
    require --cg to be set"), and one place that always passes it is one place
    that cannot forget.
    """
    command = [config.ISOLATE_BIN, f"--box-id={box_id}", "--cg", *args]
    try:
        return subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
            text=True,
            errors="replace",
        )
    except OSError as e:
        raise IsolateError(f"cannot execute {config.ISOLATE_BIN}: {e}") from e


def _cleanup_once(box_id: int) -> bool:
    try:
        result = _run_isolate(box_id=box_id, args=["--cleanup"], capture=True)
    except IsolateError:
        return False
    return result.returncode == EXIT_OK


def _syntax_check_argv(lang) -> list[str]:
    """Python's stand-in for a compiler: parse the source, write nothing.

    Absolute interpreter path for the same reason every other command is
    absolute: isolate does not search PATH (`languages`).
    """
    from . import languages
    return [languages.PYTHON, "-B", "-E", "-s", "-c",
            "import sys;compile(open(sys.argv[1],'rb').read(),sys.argv[1],'exec')",
            lang.source_name]


def _clean_stderr(text: str | None) -> str:
    """The compiler's message, with the sandbox's own paths taken out.

    isolate reports paths like `/var/lib/isolate/1007/box/main.cpp`, which
    names a box that is gone by the time a person reads the message -- and
    which the platform does not otherwise expose (`最终架构` §七). The box
    number is the part that must not leak, so the whole prefix goes.

    `re.sub` rather than a replace of a fixed prefix: the box id varies, and
    a message may mention several files.
    """
    if not text:
        return ""
    import re

    cleaned = re.sub(r"/var/lib/isolate/\d+/box/", "", text)
    cleaned = re.sub(r"/var/lib/isolate/\d+", "", cleaned)
    cleaned = cleaned.replace("/box/", "")
    return cleaned.strip()[-4000:]


def _require_dir(path: str) -> None:
    if not os.path.isabs(path):
        raise IsolateError(f"ev_dir must be absolute, got {path!r}")
    if not os.path.isdir(path):
        raise IsolateError(f"ev_dir does not exist: {path}")


def _seconds(ms) -> str:
    """Milliseconds to the seconds isolate wants, without a trailing `.0`."""
    seconds = float(ms) / 1000.0
    return f"{seconds:g}"


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


__all__ = [
    "CompileFailed", "IsolateError", "ARTIFACT", "BOX_CWD",
    "compile_in_box", "reset_box", "run_in_box", "cleanup_box", "read_meta",
]