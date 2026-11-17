"""The five-step decision, exhaustively.

This is the one part of the project that can be tested without a kernel, and
it is also the branchiest. Every combination of the five inputs that means
something gets a case here.

The order matters more than the individual outcomes: a group OOM kills the
judge, so the judge's exit status is non-zero, so testing the exit status
first would report every group OOM as a judge crash.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import verdict                       # noqa: E402
from heurena_sandbox.verdict import Outcome, Snapshot, decide  # noqa: E402


def snap(**kwargs) -> Snapshot:
    return Snapshot(**kwargs)


class TestFiveSteps(unittest.TestCase):
    def test_wall_clock_wins_over_everything(self):
        # Even with a finished outcome in hand: if the wall clock fired, the
        # evaluation ran out of time and the result is not to be trusted.
        out = decide(wall_hit=True, exit_status=None, finished_outcome={"x": 1},
                     snapshot=snap(oom_group_kill=1))
        self.assertEqual(out.kind, verdict.WALL_KILLED)

    def test_group_oom_beats_the_judge_exit_status(self):
        """The ordering this module exists to get right.

        A group kill also SIGKILLs the judge, so exit_status is -9 -- which
        looks exactly like a crash. Only oom_group_kill tells them apart.
        """
        out = decide(wall_hit=False, exit_status=-9, finished_outcome=None,
                     snapshot=snap(oom_group_kill=1, peaks_kb={"black": 1900 * 1024}))
        self.assertEqual(out.kind, verdict.MEM_KILLED)
        self.assertNotEqual(out.kind, verdict.JUDGE_CRASHED)

    def test_group_oom_names_the_largest_peak(self):
        # S67. Without a name, the same greedy player replays forever.
        out = decide(wall_hit=False, exit_status=-9, finished_outcome=None,
                     snapshot=snap(oom_group_kill=1,
                                   peaks_kb={"black": 1843 * 1024,
                                             "white": 3 * 1024}))
        self.assertIn("black", out.detail)
        self.assertIn("1843", out.detail)
        self.assertNotIn("white", out.detail)

    def test_group_oom_with_no_peaks_still_reports(self):
        out = decide(wall_hit=False, exit_status=-9, finished_outcome=None,
                     snapshot=snap(oom_group_kill=2))
        self.assertEqual(out.kind, verdict.MEM_KILLED)
        self.assertTrue(out.detail)

    def test_finish_wins_over_a_nonzero_exit(self):
        """`finish` settles the result even if the judge then dies badly.

        The judge may crash while cleaning up; it has already decided.
        """
        out = decide(wall_hit=False, exit_status=1,
                     finished_outcome={"result": "draw"}, snapshot=snap())
        self.assertTrue(out.ok)
        self.assertEqual(out.outcome, {"result": "draw"})

    def test_finish_with_any_exit_status(self):
        for status in (0, 1, -9, -15):
            out = decide(wall_hit=False, exit_status=status,
                         finished_outcome={"result": "a_win"}, snapshot=snap())
            self.assertTrue(out.ok, f"exit {status} should still be ok")

    def test_crash(self):
        for status in (1, 2, 127, -9, -15):
            out = decide(wall_hit=False, exit_status=status,
                         finished_outcome=None, snapshot=snap())
            self.assertEqual(out.kind, verdict.JUDGE_CRASHED,
                             f"exit {status} should be a crash")

    def test_crash_detail_carries_the_log_tail(self):
        out = decide(wall_hit=False, exit_status=1, finished_outcome=None,
                     snapshot=snap(),
                     judge_log=b"Traceback...\nKeyError: 'black'")
        self.assertIn("Traceback", out.detail)
        self.assertIn("KeyError", out.detail)

    def test_clean_exit_without_finish_is_no_outcome(self):
        """exit 0 is not success (S72). The only success signal is finish."""
        out = decide(wall_hit=False, exit_status=0, finished_outcome=None,
                     snapshot=snap())
        self.assertEqual(out.kind, verdict.NO_OUTCOME)

    def test_unreaped_judge_is_internal_error(self):
        # exit_status None means the process was never collected. Inventing a
        # verdict would be worse than admitting we do not know.
        out = decide(wall_hit=False, exit_status=None, finished_outcome=None,
                     snapshot=snap())
        self.assertEqual(out.kind, verdict.INTERNAL_ERROR)


class TestDetail(unittest.TestCase):
    def test_detail_is_bounded(self):
        huge = b"x" * 100_000
        out = decide(wall_hit=False, exit_status=1, finished_outcome=None,
                     snapshot=snap(), judge_log=huge, max_detail=4096)
        # The cap applies to the log tail; the one-line reason and the newline
        # joining them are prepended.
        self.assertLessEqual(len(out.detail), 4096 + len("judge exited 1") + 1)

    def test_detail_keeps_the_end_not_the_beginning(self):
        # A traceback is at the end. Keeping the first 4 KB of a crash log
        # would keep the banner and drop the error.
        log = b"startup noise\n" * 1000 + b"THE_ACTUAL_ERROR"
        out = decide(wall_hit=False, exit_status=1, finished_outcome=None,
                     snapshot=snap(), judge_log=log, max_detail=20)
        self.assertIn("THE_ACTUAL_ERROR", out.detail)
        self.assertNotIn("startup noise", out.detail)

    def test_invalid_utf8_in_the_log_does_not_lose_the_verdict(self):
        out = decide(wall_hit=False, exit_status=1, finished_outcome=None,
                     snapshot=snap(), judge_log=b"\xff\xfe bad bytes")
        self.assertEqual(out.kind, verdict.JUDGE_CRASHED)

    def test_empty_log_gives_a_plain_detail(self):
        out = decide(wall_hit=False, exit_status=0, finished_outcome=None,
                     snapshot=snap())
        self.assertTrue(out.detail)
        self.assertNotIn("\n", out.detail)


class TestOutcomeShape(unittest.TestCase):
    def test_failed_rejects_an_unknown_kind(self):
        with self.assertRaises(ValueError):
            Outcome.failed("made_up")

    def test_all_eight_kinds_are_producible(self):
        produced = {
            decide(wall_hit=True, exit_status=None, finished_outcome=None,
                   snapshot=snap()).kind,
            decide(wall_hit=False, exit_status=-9, finished_outcome=None,
                   snapshot=snap(oom_group_kill=1)).kind,
            decide(wall_hit=False, exit_status=None, finished_outcome=None,
                   snapshot=snap()).kind,
            decide(wall_hit=False, exit_status=1, finished_outcome=None,
                   snapshot=snap()).kind,
            decide(wall_hit=False, exit_status=0, finished_outcome=None,
                   snapshot=snap()).kind,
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
        # S2/S51: any JSON object is acceptable, including nonsense.
        self.assertIsNone(
            verdict.check_outcome({"whatever": [1, 2, 3], "nested": {"a": None}},
                                  1 << 20))


if __name__ == "__main__":
    unittest.main()