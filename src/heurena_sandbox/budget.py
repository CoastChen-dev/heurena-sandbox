"""Two accounts: memory and box ids. One question asked of both.

There is no "concurrency limit" variable. Capacity is whatever the two
accounts allow at the moment a task arrives, which means the answer to "how
many can run" is "however many are running". That is deliberate (S45a): a
fixed number would be wrong for both a small task and a large one, and the
ledger already rejected one.

There is also no "stop polling when short on memory" gate (S79). It was
designed, then the arithmetic showed it never closes: with ~5.9 GB usable and
a gate that needs under 512 MB free, a 2048 MB task is refused at the third
one anyway, so the gate would need 5.4 GB occupied to matter -- which admission
prevents. A branch that never runs is a question mark for every reader, so it
was removed. Always poll; refuse what does not fit.

**What the memory account now promises.** `playerMemMb + judgeMemMb` per
evaluation, not the old `totalMemoryMb`. That is the isolate architecture's
§3.3: one number was doing two jobs (the cgroup ceiling and the admission
reservation) and they were 7.8x apart. The reservation is the sum of the two
limits the boxes will actually enforce, so it is a ceiling rather than an
estimate -- which is the honest reading of "promised memory".

The box-id account lives in `boxpool`, not here: an id is not a countable
budget the way memory is, it is a resource with a lifetime, and releasing one
means running `--cleanup`.

The lock is the only concurrency control in the project. Evaluation threads
call `release`, the main thread calls `can_accept` and `reserve`.
"""

from __future__ import annotations

import threading

from . import config


class Budget:
    """What is running, and whether one more fits.

    Counts are keyed by dispatch `key`, so releasing is idempotent and a double
    release cannot corrupt the totals.
    """

    def __init__(self, *, total_mb: int | None = None,
                 reserve_mb: int = config.RESERVE_MB):
        self._lock = threading.Lock()

        if total_mb is None:
            total_mb = _mem_total_mb()
        self._usable_mb = total_mb - reserve_mb

        self._running: dict[str, int] = {}       # key -> mem_mb

    # --- the one question the main loop asks ------------------------------

    def can_accept(self, mem_mb: int) -> bool:
        """Whether one more task of this size fits, right now.

        The memory test is against *promised* memory, not observed usage:
        measuring what a judge actually allocated is not this layer's job
        (S43c), and a task that promised 2 GB and used 200 MB still has to be
        assumed capable of using 2 GB.
        """
        with self._lock:
            used_mb = sum(self._running.values())
        return used_mb + mem_mb <= self._usable_mb

    def why_not(self, mem_mb: int) -> str:
        """A sentence for the refusal, naming the number that was short.

        `insufficient_memory` goes to a server and then to a person, so it
        should say which number was too small.
        """
        with self._lock:
            used_mb = sum(self._running.values())
        if used_mb + mem_mb > self._usable_mb:
            return (f"memory: need {mem_mb} MB, "
                    f"{self._usable_mb - used_mb} MB free of "
                    f"{self._usable_mb} MB usable")
        return "fits"

    # --- take and give back -----------------------------------------------

    def reserve(self, key: str, mem_mb: int) -> None:
        """Record a task as running.

        Not checked against `can_accept`: the caller has just done that, and
        re-checking here would mean a second lock acquisition and a race
        between the two. The main thread is the only reserver.
        """
        with self._lock:
            self._running[key] = mem_mb

    def release(self, key: str) -> None:
        """Record a task as finished. Idempotent, safe from any thread."""
        with self._lock:
            self._running.pop(key, None)

    # --- reporting --------------------------------------------------------

    def load(self) -> int:
        """Memory in use, for a log line."""
        with self._lock:
            return sum(self._running.values())

    def describe(self) -> str:
        used_mb = self.load()
        return f"{len(self._running)} running: {used_mb}/{self._usable_mb} MB"

    @property
    def running(self) -> int:
        with self._lock:
            return len(self._running)


def _mem_total_mb() -> int:
    """MemTotal in MiB, from /proc/meminfo.

    Read once at construction rather than per call: it does not change, and
    this is called while holding nothing.
    """
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    # A host where /proc/meminfo is unreadable is not a host we can budget on.
    # Falling back to a small number makes admission refuse rather than
    # overcommit, which is the safer of the two wrong answers.
    return 0


__all__ = ["Budget", "_mem_total_mb"]