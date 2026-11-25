"""`decide`: the judge's ending, classified.

A pure function over a facts dict, so every branch is reachable without
isolate. The dicts here are `facts.from_meta` outputs, not raw meta -- that
translation has its own tests, and mixing the two would make a failure here
ambiguous.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import verdict                      # noqa: E402
from heurena_sandbox.verdict import Outcome, decide      # noqa: E402


def judge(**overrides) -> dict:
    """Facts for a judge that ran and finished. Overrides name the change."""
    base = {
        "status": "killed",          # what a judge looks like after `finish`
        "exitCode": None,
        "signal": 15,
        "cpuMs": 100.0,
        "wallMs": 200.0,
        "memPeakKb": 4096,
        "reason": "killed by the driver",
        "stderrTail": "",
        "wrapperExit": 1,
    }
    base.update(overrides)
    return base


class TestTheFivePaths(unittest.TestCase):
    def test_the_wall_clock_fires_first(self):
        out = decide(wall_hit=True, judge=judge(), finished_outcome=None)
        self.assertEqual(out.kind, verdict.WALL_KILLED)

    def test_the_wall_clock_wins_even_over_a_finished_outcome(self):
        # The outcome arrived, but after the clock. Reporting a success would
        # tell the server an evaluation it has already given up on ended well.
        out = decide(wall_hit=True, judge=judge(),
                     finished_outcome={"result": "a_win"})
        self.assertEqual(out.kind, verdict.WALL_KILLED)

    def test_a_judge_oom_is_mem_killed(self):
        """§6.1: over `judgeMemMb` is a platform error, not a player's loss."""
        out = decide(wall_hit=False,
                     judge=judge(status="mem_exceeded", signal=9),
                     finished_outcome=None)
        self.assertEqual(out.kind, verdict.MEM_KILLED)
        self.assertIn("judgeMemMb", out.detail)

    def test_an_oom_is_tested_before_the_judge_exit_status(self):
        """An OOM kill also makes the exit status non-zero. Without the
        ordering, every memory kill would read as a crash."""
        out = decide(wall_hit=False,
                     judge=judge(status="mem_exceeded", wrapperExit=1),
                     finished_outcome=None)
        self.assertNotEqual(out.kind, verdict.JUDGE_CRASHED)
        self.assertEqual(out.kind, verdict.MEM_KILLED)

    def test_finish_wins_over_a_bad_exit(self):
        out = decide(wall_hit=False, judge=judge(status="nonzero_exit"),
                     finished_outcome={"result": "draw"})
        self.assertTrue(out.ok)
        self.assertEqual(out.outcome, {"result": "draw"})

    def test_a_crash(self):
        out = decide(wall_hit=False,
                     judge=judge(status="nonzero_exit", reason="exited with status 1"),
                     finished_outcome=None)
        self.assertEqual(out.kind, verdict.JUDGE_CRASHED)

    def test_a_crash_keeps_the_log_tail(self):
        out = decide(wall_hit=False, judge=judge(status="nonzero_exit"),
                     finished_outcome=None,
                     judge_log=b"Traceback...\nKeyError: 'black'")
        self.assertIn("Traceback", out.detail)
        self.assertIn("KeyError", out.detail)

    def test_clean_exit_without_finish_is_no_outcome(self):
        """exit 0 is not success (S72). The only success signal is finish."""
        out = decide(wall_hit=False, judge=judge(status="ok"),
                     finished_outcome=None)
        self.assertEqual(out.kind, verdict.NO_OUTCOME)


class TestPlatformErrors(unittest.TestCase):
    """isolate failing is not the judge's fault and not the player's.

    Both are `internal_error` rather than `judge_crashed` because the server's
    reaction differs: an internal error should be retried, and a crashed judge
    will fail identically the second time.
    """

    def test_no_meta_is_internal_error(self):
        out = decide(wall_hit=False, judge=judge(status="internal_error",
                                                 reason="no meta"),
                     finished_outcome=None)
        self.assertEqual(out.kind, verdict.INTERNAL_ERROR)
        self.assertIn("no meta", out.detail)

    def test_isolate_exit_two_with_no_outcome_is_internal_error(self):
        out = decide(wall_hit=False,
                     judge=judge(status="killed", wrapperExit=2,
                                 reason="isolate failed"),
                     finished_outcome=None)
        self.assertEqual(out.kind, verdict.INTERNAL_ERROR)

    def test_a_signaled_judge_is_a_crash_not_a_platform_error(self):
        out = decide(wall_hit=False,
                     judge=judge(status="signaled", signal=11, wrapperExit=1),
                     finished_outcome=None)
        self.assertEqual(out.kind, verdict.JUDGE_CRASHED)


class TestDetail(unittest.TestCase):
    def test_detail_is_bounded(self):
        huge = b"x" * 100_000
        out = decide(wall_hit=False, judge=judge(status="nonzero_exit"),
                     finished_outcome=None, judge_log=huge, max_detail=4096)
        self.assertLessEqual(len(out.detail), 4096 + 200)

    def test_detail_keeps_the_end_not_the_beginning(self):
        log = b"startup noise\n" * 1000 + b"THE_ACTUAL_ERROR"
        out = decide(wall_hit=False, judge=judge(status="nonzero_exit"),
                     finished_outcome=None, judge_log=log, max_detail=20)
        self.assertIn("THE_ACTUAL_ERROR", out.detail)
        self.assertNotIn("startup noise", out.detail)

    def test_invalid_utf8_does_not_lose_the_verdict(self):
        out = decide(wall_hit=False, judge=judge(status="nonzero_exit"),
                     finished_outcome=None, judge_log=b"\xff\xfe bad bytes")
        self.assertEqual(out.kind, verdict.JUDGE_CRASHED)


class TestOutcomeShape(unittest.TestCase):
    def test_failed_rejects_an_unknown_kind(self):
        with self.assertRaises(ValueError):
            Outcome.failed("made_up")

    def test_every_kind_is_producible(self):
        produced = {
            decide(wall_hit=True, judge=judge(), finished_outcome=None).kind,
            decide(wall_hit=False, judge=judge(status="mem_exceeded"),
                   finished_outcome=None).kind,
            decide(wall_hit=False, judge=judge(status="internal_error"),
                   finished_outcome=None).kind,
            decide(wall_hit=False, judge=judge(status="nonzero_exit"),
                   finished_outcome=None).kind,
            decide(wall_hit=False, judge=judge(status="ok"),
                   finished_outcome=None).kind,
        }
        # The other three are produced outside decide: a bad outcome is caught
        # at finish time, and the two admission refusals never reach here.
        produced |= {verdict.BAD_OUTCOME, verdict.INSUFFICIENT_MEMORY,
                     verdict.KEY_DUPLICATE}
        self.assertEqual(produced, set(verdict.ALL_KINDS))


class TestCheckOutcome(unittest.TestCase):
    def test_accepts_a_plain_dict(self):
        self.assertIsNone(verdict.check_outcome({"result": "a_win"}, 1 << 20))

    def test_rejects_non_dict(self):
        for bad in ("a_win", ["a_win"], 42, None):
            self.assertIsNotNone(verdict.check_outcome(bad, 1 << 20))

    def test_rejects_too_large(self):
        big = {"result": "x" * 1000}
        self.assertIsNotNone(verdict.check_outcome(big, 100))

    def test_rejects_unserialisable(self):
        self.assertIsNotNone(verdict.check_outcome({"x": object()}, 1 << 20))

    def test_does_not_look_at_meaning(self):
        # S2: the sandbox has no opinion about what a result means.
        self.assertIsNone(verdict.check_outcome({"anything": [1, 2, 3]}, 1 << 20))


if __name__ == "__main__":
    unittest.main()