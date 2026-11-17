"""Turn what happened into the one word the server cares about.

A pure function over data. It reads no cgroup, starts no process, imports
nothing from the OS -- the caller collects a snapshot while the evaluation's
cgroup still exists and hands it here. That is what makes the branchiest logic
in the project testable without root: a dictionary of facts covers every path.

Two facts only exist before teardown -- `oom_group_kill` and the per-player
memory peaks -- which is why the caller must read them before removing the
cgroup, and why this module cannot do the reading itself.

The order of the checks is load-bearing. Group OOM is tested before the
judge's own exit status because a group kill also kills the judge, and a
judge killed with SIGKILL looks exactly like a judge that crashed. Only
`oom_group_kill` distinguishes them.
"""

from __future__ import annotations

from dataclasses import dataclass, field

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


@dataclass(frozen=True)
class Snapshot:
    """The cgroup facts that vanish when the evaluation is torn down.

    Filled by the caller while the cgroup is alive.
    """

    oom_group_kill: int = 0
    """How many times the kernel killed the whole group.

    Non-zero means the evaluation's *total* budget was exceeded, which is a
    package configuration problem (the judge's per-player limits add up past
    what the package declared), not a player's fault.
    """

    peaks_kb: dict[str, int] = field(default_factory=dict)
    """Per-player peak memory, read from each leaf's `memory.peak`.

    Needed because a group kill takes the judge too: nobody is left to say who
    ate the budget, and without this a single greedy player makes the same game
    replay forever with no diagnosis.
    """


def decide(*, wall_hit: bool,
           exit_status: int | None,
           finished_outcome: dict | None,
           snapshot: Snapshot,
           judge_log: bytes = b"",
           max_detail: int = 4096) -> Outcome:
    """Classify an evaluation. Pure; every input is already collected.

    The five steps, in order:

      1. wall clock fired          -> wall_killed
      2. the whole group was OOM'd -> mem_killed, naming the largest peak
      3. the judge called finish   -> ok
      4. the judge exited non-zero -> judge_crashed
      5. it exited cleanly anyway  -> no_outcome

    Step 2 must precede step 4: a group kill also kills the judge, and a judge
    killed by SIGKILL has a non-zero status. Without the ordering, every group
    OOM would be reported as a judge crash.
    """
    text = _tail(judge_log, max_detail)

    if wall_hit:
        return Outcome.failed(
            WALL_KILLED,
            _append("the evaluation wall clock expired", text))

    if snapshot.oom_group_kill > 0:
        return Outcome.failed(
            MEM_KILLED,
            _append(_largest_peak(snapshot.peaks_kb), text))

    if finished_outcome is not None:
        return Outcome.success(finished_outcome)

    if exit_status is None:
        # Reaping never happened. We do not know how it ended, and inventing
        # an answer here would be worse than saying so.
        return Outcome.failed(
            INTERNAL_ERROR,
            _append("the judge could not be reaped; its ending is unknown", text))

    if exit_status != 0:
        return Outcome.failed(
            JUDGE_CRASHED,
            _append(f"judge exited {exit_status}", text))

    return Outcome.failed(
        NO_OUTCOME,
        _append("judge exited cleanly without calling finish", text))


def _largest_peak(peaks_kb: dict[str, int]) -> str:
    """Name the player that used the most memory.

    Deliberately not a judgement: the sandbox does not decide who was at
    fault (S2). It reports the one measurement that makes the question
    answerable by someone who can -- measured 67x apart in the case that
    motivated this, so the number alone identifies the culprit.
    """
    if not peaks_kb:
        return "the evaluation's total memory budget was exceeded"
    name, kb = max(peaks_kb.items(), key=lambda item: item[1])
    return (f"the evaluation's total memory budget was exceeded; "
            f"largest peak: {name} at {kb // 1024} MB")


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
    "Outcome", "Snapshot", "decide", "check_outcome", "ALL_KINDS",
    "JUDGE_CRASHED", "NO_OUTCOME", "BAD_OUTCOME", "WALL_KILLED", "MEM_KILLED",
    "INSUFFICIENT_MEMORY", "KEY_DUPLICATE", "INTERNAL_ERROR",
]