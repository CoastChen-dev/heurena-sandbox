"""Which isolate box ids this driver may use, and never leaking one.

A box id is not a free resource: each one owns a uid (1000xx) and a cgroup,
and a leaked id keeps both until someone cleans it. There are 65536 in total
(`/etc/subuid`), which is plenty, so the design is "never reuse a leaked id"
rather than "recover every id perfectly" -- but a leak that nobody notices is
still a slow one-way drain, which is why startup sweeps.

**A fixed range, 1000-1999.** CMS shards ids per worker (`Sandbox.py:222`);
this driver is one process on one host, so it uses one contiguous range and
sweeps exactly that range at startup. 1000 numbers at three boxes per
evaluation is 300 concurrent evaluations -- more than the host's memory would
admit. Below 1000 is left alone on purpose: that is where a person debugging
by hand will type a number.

**Cleanup before init, always** (`调研-isolate最佳实践.md` §零.2). `--init`
runs `do_cleanup` internally, so this is not strictly required -- but a
cleanup that fails on a dying cgroup leaves the box unusable until it
drains, and doing it explicitly is what makes `acquire` able to retry
*before* it commits to an id. The order is the whole reason `acquire` can
afford to be optimistic.

**Ownership.** The ids belong to the unix user that created them, and a box
created by a different user cannot be used (`This box belongs to a different
user`). The pool therefore remembers nothing on disk: a restart adopts any id
in range by cleaning it, which only works if the driver keeps running as one
user. It does -- that is a deployment rule, not something this module can
enforce.
"""

from __future__ import annotations

import os
import threading

from . import config, isolate_runner


class BoxPool:
    """Hands out box ids, one at a time, from a fixed range.

    Thread-safe: evaluations run on their own threads and each acquires three
    ids (two players' and the judge's). The lock is held only while looking
    for a free number, never across an isolate call -- a `--cleanup` takes
    milliseconds and holding the pool lock for it would serialise every
    spawn in the process behind one id.
    """

    def __init__(self, *, first: int = config.BOX_ID_FIRST,
                 last: int = config.BOX_ID_LAST):
        if last < first:
            raise ValueError(f"box id range is empty: {first}..{last}")
        self._first = first
        self._last = last

        self._lock = threading.Lock()
        self._in_use: set[int] = set()
        self._broken: set[int] = set()

    # --- the numbers -------------------------------------------------------

    @property
    def first(self) -> int:
        return self._first

    @property
    def last(self) -> int:
        return self._last

    def capacity(self) -> int:
        with self._lock:
            return (self._last - self._first + 1) - len(self._broken)

    def in_use(self) -> int:
        with self._lock:
            return len(self._in_use)

    def acquire(self) -> int:
        """A free id, cleaned and ready for `--init`.

        The id is **reserved before it is cleaned**, so two threads can never
        pick the same one; the cleanup itself happens outside the lock because
        it is an isolate call and holding the pool lock for it would serialise
        every spawn in the process behind one id.

        A cleanup that fails twice marks the id broken and tries the next one
        rather than retrying forever. 1000 ids is enough to be generous; a
        broken one is usually a process that has not finished dying, and it
        will be swept at the next start.
        """
        while True:
            with self._lock:
                candidate = self._first
                while candidate <= self._last:
                    if candidate not in self._in_use and candidate not in self._broken:
                        break
                    candidate += 1
                else:
                    raise BoxExhausted(
                        f"no free box id in {self._first}..{self._last} "
                        f"({len(self._in_use)} in use, {len(self._broken)} broken)")
                self._in_use.add(candidate)

            if isolate_runner.cleanup_box(box_id=candidate):
                return candidate

            # Failed twice. Give the id up as broken and look for another.
            with self._lock:
                self._in_use.discard(candidate)
                self._broken.add(candidate)

    def release(self, box_id: int, *, broken: bool = False) -> bool:
        """Give an id back, cleaning it first.

        Returns whether the box is gone. A False answer does not raise: the
        caller is in teardown, where an exception would skip the steps after
        it, and a leftover box is swept at the next start. The id is still
        given back -- a pool that ran out because of unreachable ids would be
        a worse failure than one leaked cgroup.

        **Not idempotent on purpose.** Releasing an id this pool does not hold
        is a bug in the caller (a double release would hand the same id to two
        evaluations), so it is ignored rather than cleaned: cleaning an id
        another thread owns would break that thread's run.
        """
        with self._lock:
            if box_id not in self._in_use:
                return True
            self._in_use.discard(box_id)
            if broken:
                self._broken.add(box_id)
                gone = isolate_runner.cleanup_box(box_id=box_id)
                return gone
        # Outside the lock: the cleanup is the slow part and the id is already
        # nobody else's.
        return isolate_runner.cleanup_box(box_id=box_id)

    # --- startup -----------------------------------------------------------

    def sweep(self, *, log=None) -> int:
        """Clean every id in range. Returns how many were actually in use.

        Run once at startup, before any evaluation exists. Anything found is
        from a run that died: nothing can be running yet, because the
        sandbox's lock is held and this is the first thing after it.

        **A box that cannot be cleaned here** is only a warning. Marking it
        broken would be permanent for the life of this process, and the reason
        a cleanup fails at startup (a process from the previous run still
        dying) is exactly the reason a later attempt would succeed.
        """
        cleaned = 0
        for box_id in range(self._first, self._last + 1):
            if not _box_exists(box_id):
                continue
            cleaned += 1
            if not isolate_runner.cleanup_box(box_id=box_id):
                self._broken.add(box_id)
                if log is not None:
                    log.warning("box %d is left over and could not be cleaned; "
                                "leaving it unused", box_id)
        if cleaned and log is not None:
            log.info("swept %d leftover box(es) from %d..%d",
                     cleaned, self._first, self._last)
        return cleaned


class BoxExhausted(Exception):
    """Every id in range is in use or broken."""


def _box_exists(box_id: int) -> bool:
    """Whether isolate has a directory for this id.

    Cheaper than running `--cleanup` a thousand times at startup: the check is
    one `stat` per id, and on a clean host that is the whole sweep. A missing
    directory does not mean the *cgroup* is gone (a killed wrapper can leave
    one), but `--init` cleans that path itself, so an id whose box directory
    is missing but whose cgroup lingers is still usable.
    """
    return os.path.isdir(os.path.join(config.ISOLATE_BOX_ROOT, str(box_id)))


__all__ = ["BoxPool", "BoxExhausted"]