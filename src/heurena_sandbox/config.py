"""Every constant the sandbox uses, in one place.

Two kinds live here and the split matters:

  Deployment numbers   where files live, how big the pool is. Real
                       configuration -- overridable by environment variable
                       where a deployment could plausibly want a different
                       value.

  Protocol numbers     limits that the wire format depends on. Not knobs:
                       changing one silently changes what a server or a judge
                       is allowed to send.

**Every time constant is tagged with a number from 协议设计.md §十一.** Those ten
timeouts have four different kinds of origin, and mixing up an origin is how a
system starts killing things nobody did wrong. Adding a new time constant means
answering "which chain, and where does it start" first.
"""

from __future__ import annotations

import os


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None


# --- deployment ------------------------------------------------------------

#: Where the sandbox keeps its own state. /run is tmpfs, so the lock does not
#: survive a reboot -- which is what we want: a stale lock file must never
#: block a fresh start.
LOCK_FILE = _env("HEURENA_LOCK_FILE", "/run/heurena-sandbox.lock")

#: The device token. A real credential (S35): a leak is a leak.
TOKEN_FILE = _env("HEURENA_TOKEN_FILE", "/etc/heurena/sandbox.token")

#: Evaluation directories. Must be a native filesystem, not /mnt (9p).
TMP_ROOT = _env("HEURENA_TMP_ROOT", "/tmp/heurena")

#: isolate. A setuid binary (`4754 root:isolate`): the only component that
#: needs root, which is why this driver does not (`最终架构-isolate.md` §3.7).
#: The service account must be in the `isolate` group or this is EPERM.
ISOLATE_BIN = _env("HEURENA_ISOLATE_BIN", "/usr/bin/isolate")

#: Where isolate keeps a box directory (`<root>/<box-id>/box`). Read only by
#: the startup sweep, to tell a clean host from one with leftovers.
ISOLATE_BOX_ROOT = _env("HEURENA_ISOLATE_BOX_ROOT", "/var/lib/isolate")

#: The box id range this driver owns. Both ends inclusive; nothing outside it
#: is ever touched, so a person debugging by hand can use ids below 1000.
#: 1000 ids is 300 concurrent evaluations at three boxes each -- more than the
#: host's memory admits, which is the real limit.
BOX_ID_FIRST = _env_int("HEURENA_BOX_ID_FIRST", 1000)
BOX_ID_LAST = _env_int("HEURENA_BOX_ID_LAST", 1999)

#: How long to wait before the one retry of a failed `--cleanup`. Measured:
#: a cgroup from a killed run drains in ~50 ms.
CLEANUP_RETRY_S = 0.2


# --- budgets ---------------------------------------------------------------

#: Memory kept for WSL itself and the page cache. The admission test subtracts
#: this from MemTotal before comparing against a task's `playerMemMb` +
#: `judgeMemMb`.
RESERVE_MB = _env_int("HEURENA_RESERVE_MB", 1536)

#: No fixed concurrency ceiling exists: admission decides (S79). This is only
#: used to describe capacity in logs.
#: (Kept as a name so nobody reintroduces a "max evaluations" knob by accident.)


# --- compiling -------------------------------------------------------------
#
# Compiling is the platform's cost, not the player's budget: a pack states
# what a *player* may use, and a compiler wants far more of both. Measured
# (`调研-isolate最佳实践.md` §四, `heurena-sandbox/docs/`): g++ peaks at 291 MB
# on a template-heavy include set, and needs at least three processes (driver,
# cc1plus, linker -- with fewer it fails as `vfork: Resource temporarily
# unavailable`, which reads like a system fault rather than a limit).

#: The compile phase's memory ceiling, in KB (`--cg-mem` takes KB).
COMPILE_MEM_KB = _env_int("HEURENA_COMPILE_MEM_KB", 2 << 20)      # 2 GiB

#: The compile phase's process ceiling (`--processes`, counts threads).
COMPILE_PROCESSES = _env_int("HEURENA_COMPILE_PROCESSES", 64)

#: The compile phase's CPU budget, before the pack's own is considered. A
#: compile that takes longer than this is a template bomb, not a submission.
COMPILE_TIMEOUT_MS = _env_int("HEURENA_COMPILE_TIMEOUT_MS", 60_000)


# --- running ---------------------------------------------------------------

#: The judge's box. It is a real process with real diagnostics and no player
#: to blame, so its limits are the driver's, not a pack's.
#:
#: `--processes=16` rather than 1: a judge may fork (`subprocess` for an
#: external tool), and one that cannot fork fails in a way that looks like a
#: judge bug. 16 is headroom, not a precise figure (`最终架构` §6.1).
#:
#: The judge's memory is `judgeMemMb` from `meta.json` (`--cg-mem`); its CPU
#: and wall clock come from the evaluation wall clock, because a judge that
#: has not finished by then is out of time by definition.
JUDGE_PROCESSES = _env_int("HEURENA_JUDGE_PROCESSES", 16)
JUDGE_MEM_MB_DEFAULT = _env_int("HEURENA_JUDGE_MEM_MB", 64)

#: Largest single file a player's process may create, in KB. Resource
#: protection, not a verdict: a program that catches the write error and exits
#: zero is still a program that exited zero (`调研` §四).
RUN_FSIZE_KB = _env_int("HEURENA_RUN_FSIZE_KB", 64 << 10)          # 64 MiB

#: The environment every player process gets, on top of `PATH`. isolate
#: clears the environment; this is a whitelist, not an inheritance.
#:
#: **The three thread caps are not a courtesy.** `--processes` is
#: `RLIMIT_NPROC` and counts threads, and OpenBLAS opens one per core -- so
#: under the pack's `procLimit: 8`, `import numpy` cannot start at all.
#: Measured (`最终架构` §6.2): with the cap, numpy works under
#: `--processes=1`, and the floating-point result is unchanged (1 thread and
#: 18 threads both produce `54005824.257755615`). What a player loses is
#: speed, 17x CPU for 1.2x wall clock -- a loss under an accumulated CPU
#: budget, which the player can see and account for.
PLAYER_ENV = {
    "PATH": "/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
}


# --- time (协议设计.md §十一) ------------------------------------------------

#: ③ Server holds a long poll this long. It is the Server's
#: `long_poll_hold_seconds`; the number is duplicated because the two
#: repositories cannot read each other, and the read timeout below is derived
#: from it so the pair cannot drift apart in here.
POLL_HOLD_S = 30

#: ④ Our read timeout must exceed ③, or a normal 204 gets cut off by us and
#: looks like a network failure. Derived rather than written twice, because
#: the failure it prevents is silent: a poll shorter than the hold never sees
#: the 204 that ends it, and the retry loop has no other way out. That is how
#: a sandbox stayed in backoff for eleven minutes after a server restart on
#: 2026-11-23, and only a manual restart brought it back. 35 > 30.
POLL_READ_TIMEOUT_S = POLL_HOLD_S + 5

#: ④ Connecting must fail fast. On some hosts a connect to a port with
#: nothing listening stalls until the timeout rather than being refused --
#: measured: 30 s on WSL against 127.0.0.1:9. If that were the poll window, a
#: shutdown would wait it out, and there is no socket to select on until the
#: connect returns.
CONNECT_TIMEOUT_S = 3.0

#: ⑤ Backoff for /result and for long-poll failures: 1/2/4/8/16, five tries.
RETRY_DELAYS_S = (1, 2, 4, 8, 16)

#: ⑤ After the backoff is spent, keep retrying the long poll at this interval.
#: A 24/7 judging host should not die because the server restarted.
SLOW_RETRY_S = 30

#: ⑥ After refusing a task, pause before polling again -- the queue may hold
#: several tasks that are all too large.
REFUSE_BACKOFF_S = 5

#: ⑨ After `finish`, the judge has already decided. Give it a moment to close
#: its own files, then SIGKILL: it has nothing left to contribute.
JUDGE_EXIT_GRACE_S = 1.0

#: ⑨ How long to let a judge that is *already exiting* finish on its own before
#: deciding it is still running and killing it. Not the ⑨ grace above: that one
#: is the reap wait after a kill has been sent, this one is the window before
#: one is sent at all. Without it, a judge that called `sys.exit` but whose
#: interpreter is still tearing down gets SIGKILLed in that window, and a clean
#: exit 0 is rewritten as -9 -- which the verdict then reports as a crash.
#:
#: 0.2 s covers CPython shutdown (flush, atexit, GC) with wide margin. Erring
#: long costs a fifth of a second on a task whose judge already refused; erring
#: short mislabels a healthy judge as crashed.
JUDGE_EXIT_WINDOW_S = 0.2

#: ⑩ After the wall clock fires, SIGKILL is immediate but reaping is not.
JUDGE_KILL_WAIT_S = 5.0

#: Granularity at which the RPC loop wakes to re-check ①. The wall clock is
#: usually 30-120 s, so 200 ms is the worst-case delay in noticing it.
SELECT_TICK_S = 0.2

#: Minimum gap between two polls after a 204. A server that answers instantly
#: must not turn this into a busy loop.
POLL_MIN_GAP_S = 0.2


# --- protocol sizes --------------------------------------------------------
#
# The `/work` payload's caps (`docs/契约-work载荷与judge接口.md` §1.2). They are
# smaller than the old package cap because the shape changed: a judge package
# and two inline sources are now three separate budgets, and a player's source
# is the one that can arrive thousands of times a day.

#: `judge.files`, total, including file names (S49's rule, new budget).
MAX_JUDGE_FILES_BYTES = 4 << 20

#: One player's `source`.
MAX_SOURCE_BYTES = 256 << 10

#: /result `outcome` (S51).
MAX_OUTCOME_BYTES = 1 << 20

#: /result `error.detail`; a failure response should not be larger than a
#: successful one.
MAX_DETAIL_BYTES = 4 << 10

#: Judge stdout+stderr ring buffer (S64). Only the newest part is kept.
JUDGE_LOG_BYTES = 256 << 10

#: Read size for draining the judge's output.
JUDGE_LOG_READ = 4096

#: How much of a player's stderr reaches its facts. The old figure, unchanged:
#: two players share the outcome and 4 KB is a traceback plus slack.
PLAYER_STDERR_TAIL_BYTES = 4 << 10


# --- protocol shapes -------------------------------------------------------

#: `evaluationId` and `key` both have to be safe in a path and a log line.
IDENT_RE = r"^[A-Za-z0-9_-]{1,64}$"

#: A player name goes into log prefixes and the judge's own messages.
PLAYER_NAME_RE = r"^[A-Za-z0-9_-]{1,32}$"

#: The sides a `/work` payload may name. A set rather than a pattern: the
#: sides are a closed vocabulary, and `{"a", "b"}` is the whole of it.
PLAYER_SIDES = ("a", "b")

#: Longest a `judge.files` key may be.
MAX_FILENAME_BYTES = 255

#: The HTTP header the wall clock is calibrated against (N9).
DATE_HEADER = "Date"