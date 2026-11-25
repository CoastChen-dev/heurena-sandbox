"""Turn what happened into the one word the server cares about.

A pure function over data. It reads no cgroup, starts no process, imports
nothing from the OS -- the caller collects the judge's facts from its meta file
and hands them here. That is what makes the branchiest logic in the project
testable without root: a dictionary of facts covers every path.

**What replaced the cgroup snapshot.** The old version read `oom_group_kill`
and per-player memory peaks out of a cgroup before teardown. There is no
evaluation cgroup any more: each box has its own and isolate owns it. What
matters for the *evaluation's* verdict is only the judge's own ending, and the
judge now has facts like any other process (`facts.from_meta`). A judge that
was OOM-killed reports `mem_exceeded` there, which is exactly the case the old
`oom_group_kill` branch existed to name.

The order of the checks is load-bearing. A judge killed for memory is tested
before its own exit status because an OOM death and a SIGKILL look alike, and
only the meta's `cg-oom-killed` tells them apart.
"""

from __future__ import annotations

from dataclasses import dataclass

# The eight kinds. Kept as strings rather than an enum because they travel to
# a server as JSON, and an enum would just need one more conversion at both
# ends.
JUDGE_CRASHED = "judge_crashed"
NO_OUTCOME = "no_outcome"
BAD_OUTCOME = "bad_outcome"
WALL_KILLED = "wall_killed"
MEM_KILLED = "mem_killed"
INSUFFICIENT_MEMORY = "insufficient_memory"
KEY_DUPLICATE = "key_duplicate"
INTERNAL_ERROR = "internal_error"

ALL_KINDS = (JUDGE_CRASHED, NO_OUTCOME, BAD_OUTCOME, WALL_KILLED,
             MEM_KILLED, INSUFFICIENT_MEMORY, KEY_DUPLICATE, INTERNAL_ERROR)


@dataclass(frozen=True)
class Outcome:
    """What gets posted. `ok` with an outcome, or a kind and a detail."""

    ok: bool
    outcome: dict | None = None
    kind: str | None = None
    detail: str = ""

    @classmethod
    def success(cls, outcome: dict) -> "Outcome":
        return cls(ok=True, outcome=outcome)

    @classmethod
    def failed(cls, kind: str, detail: str = "") -> "Outcome":
        if kind not in ALL_KINDS:
            raise ValueError(f"{kind!r} is not one of {ALL_KINDS}")
        return cls(ok=False, kind=kind, detail=detail)

    def describe(self) -> str:
        return "ok" if self.ok else f"{self.kind}: {self.detail}"


def decide(*, wall_hit: bool,
           judge: dict,
           finished_outcome: dict | None,
           judge_log: bytes = b"",
           max_detail: int = 4096) -> Outcome:
    """Classify an evaluation. Pure; every input is already collected.

    The five steps, in order:

      1. wall clock fired            -> wall_killed
      2. the judge ran out of memory -> mem_killed (not the player's fault)
      3. the judge called finish     -> ok
      4. the judge failed to run     -> judge_crashed or internal_error
      5. it exited cleanly anyway    -> no_outcome

    Step 2 must precede step 4: an OOM kill also makes the judge's own exit
    non-zero, and without the ordering every memory kill would be reported as
    a crash.

    **`internal_error` and `judge_crashed` are deliberately different.**
    `internal_error` means isolate itself failed or left no record -- a
    platform problem, retry it. `judge_crashed` means the judge ran and died --
    a package problem, and retrying the same package will fail the same way.
    Neither is a player's loss (`最终架构` §6.1).
    """
    text = _tail(judge_log, max_detail)
    status = judge.get("status")
    reason = judge.get("reason") or ""

    if wall_hit:
        return Outcome.failed(
            WALL_KILLED,
            _append("the evaluation wall clock expired", text))

    if status == "internal_error":
        # isolate failed, or the wrapper left no meta. Not the judge's fault
        # and not the package's: the server should try again elsewhere.
        return Outcome.failed(
            INTERNAL_ERROR,
            _append(f"the judge's box failed: {reason}", text))

    if status == "mem_exceeded":
        return Outcome.failed(
            MEM_KILLED,
            _append("the judge exceeded judgeMemMb; raise it in meta.json",
                    text))

    if finished_outcome is not None:
        return Outcome.success(finished_outcome)

    if status == "killed" and judge.get("wrapperExit") == 2:
        # The wrapper could not do its job at all (exit 2), even though it
        # wrote something. That is isolate, not the judge.
        return Outcome.failed(
            INTERNAL_ERROR,
            _append(f"isolate failed to run the judge: {reason}", text))

    if status in ("cpu_exceeded", "wall_exceeded"):
        # Only reachable when the judge is killed by its own box clock, which
        # for the judge is the evaluation's wall clock -- so the branch above
        # usually fires first. Kept for the case where it does not.
        return Outcome.failed(
            WALL_KILLED,
            _append("the judge's box clock expired", text))

    if status == "ok":
        # It exited 0 without calling finish. exit 0 is not success (S72).
        return Outcome.failed(
            NO_OUTCOME,
            _append("judge exited cleanly without calling finish", text))

    if status == "killed":
        return Outcome.failed(
            JUDGE_CRASHED,
            _append("the judge was stopped before it finished", text))

    # nonzero_exit, signaled, or anything unrecognised: the judge ran and
    # died. It is the package's problem, and the detail says how.
    detail = reason or f"the judge ended with status {status!r}"
    return Outcome.failed(
        JUDGE_CRASHED, _append(f"judge {detail}", text))


def _tail(judge_log: bytes, max_detail: int) -> str:
    """The judge's last words, as text, safe to put in JSON.

    Decoded with replacement rather than strict: the tail is diagnostics, and
    refusing to report a crash because the crash message was not valid UTF-8
    would be a poor trade. Newlines are kept -- a traceback is unreadable
    without them -- and the JSON encoder escapes them.
    """
    if not judge_log:
        return ""
    return judge_log[-max_detail:].decode("utf-8", errors="replace").strip()


def _append(head: str, tail: str) -> str:
    return f"{head}\n{tail}" if tail else head


def check_outcome(outcome: object, max_bytes: int) -> str | None:
    """Whether a judge's `finish` payload is acceptable. None means yes.

    Checks that it is JSON-serialisable and within the size cap. Does not look
    at what it means -- that is the game's business and the sandbox has no
    opinion (S2, S51).
    """
    import json

    if not isinstance(outcome, dict):
        return f"outcome must be a JSON object, got {type(outcome).__name__}"
    try:
        encoded = json.dumps(outcome).encode()
    except (TypeError, ValueError) as e:
        return f"outcome is not JSON-serialisable: {e}"
    if len(encoded) > max_bytes:
        return f"outcome is {len(encoded)} bytes, over the {max_bytes} byte cap"
    return None


__all__ = [
    "Outcome", "decide", "check_outcome", "ALL_KINDS",
    "JUDGE_CRASHED", "NO_OUTCOME", "BAD_OUTCOME", "WALL_KILLED", "MEM_KILLED",
    "INSUFFICIENT_MEMORY", "KEY_DUPLICATE", "INTERNAL_ERROR",
]