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

#: unisolate's cgroup root; our own tree is one level below it.
UNISOLATE_CGROUP_ROOT = _env("UNISOLATE_CGROUP_ROOT", "/sys/fs/cgroup/unisolate")

#: uid accounts unisolate may hand out. Must be set before `import unisolate`,
#: because unisolate.config reads it at import time and never again.
POOL_SIZE = _env_int("UNISOLATE_POOL_SIZE", 32)


# --- budgets ---------------------------------------------------------------

#: Memory kept for WSL itself and the page cache. The admission test subtracts
#: this from MemTotal before comparing against a task's killLimits.memMb.
RESERVE_MB = _env_int("HEURENA_RESERVE_MB", 1536)

#: No fixed concurrency ceiling exists: admission decides (S79). This is only
#: used to describe capacity in logs.
#: (Kept as a name so nobody reintroduces a "max evaluations" knob by accident.)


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
#: Matches unisolate's own REAP_TIMEOUT_S.
JUDGE_KILL_WAIT_S = 5.0

#: Granularity at which the RPC loop wakes to re-check ①. The wall clock is
#: usually 30-120 s, so 200 ms is the worst-case delay in noticing it.
SELECT_TICK_S = 0.2

#: Minimum gap between two polls after a 204. A server that answers instantly
#: must not turn this into a busy loop.
POLL_MIN_GAP_S = 0.2


# --- protocol sizes --------------------------------------------------------

#: /work `files`, total, including JSON overhead (S49).
MAX_FILES_BYTES = 64 << 20

#: /result `outcome` (S51).
MAX_OUTCOME_BYTES = 1 << 20

#: /result `error.detail`; a failure response should not be larger than a
#: successful one.
MAX_DETAIL_BYTES = 4 << 10

#: Judge stdout+stderr ring buffer (S64). Only the newest part is kept.
JUDGE_LOG_BYTES = 256 << 10

#: Read size for draining the judge's output.
JUDGE_LOG_READ = 4096


# --- protocol shapes -------------------------------------------------------

#: `evaluationId` and `key` both have to be safe in a path and a cgroup name.
IDENT_RE = r"^[A-Za-z0-9_-]{1,64}$"

#: A player name goes into log prefixes and the judge's own messages.
PLAYER_NAME_RE = r"^[A-Za-z0-9_-]{1,32}$"

#: Longest a single `files` key may be.
MAX_FILENAME_BYTES = 255

#: The HTTP header the wall clock is calibrated against (N9).
DATE_HEADER = "Date"