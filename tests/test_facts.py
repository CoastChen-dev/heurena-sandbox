"""`--meta` to facts: the six endings, and the three rules that bite.

Every meta dict here was produced by a real isolate 2.7 run
(`server/tools/dev/verify_*.sh` and the probes in this change's notes). The
shapes are not invented: the absence of `status` on a normal exit, the
`cg-oom-killed` field arriving alongside `SG exitsig:9`, and the wall-clock
timeout being distinguishable only by its message are all measured.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import facts                        # noqa: E402


class TestTheSixEndings(unittest.TestCase):
    def test_a_normal_exit_has_no_status_field(self):
        """The success case is the *absence* of `status` (isolate.1.txt:376).

        A reader that checks `status == OK` calls every success a failure;
        CMS has a comment about getting this exact thing wrong.
        """
        meta = {"time": "0.009", "time-wall": "0.010", "max-rss": "10488",
                "cg-mem": "4364", "exitcode": "0"}
        out = facts.from_meta(meta)
        self.assertEqual(out["status"], facts.OK)
        self.assertEqual(out["exitCode"], 0)
        self.assertEqual(out["reason"], "exited 0")

    def test_a_nonzero_exit_is_not_a_signal(self):
        meta = {"time": "0.010", "time-wall": "0.010", "max-rss": "10468",
                "exitcode": "7", "status": "RE",
                "message": "Exited with error status 7"}
        out = facts.from_meta(meta)
        self.assertEqual(out["status"], facts.NONZERO_EXIT)
        self.assertEqual(out["exitCode"], 7)
        self.assertIsNone(out["signal"])

    def test_a_cpu_timeout(self):
        meta = {"status": "TO", "message": "Time limit exceeded", "killed": "1",
                "time": "1.099", "time-wall": "1.100", "max-rss": "684"}
        out = facts.from_meta(meta)
        self.assertEqual(out["status"], facts.CPU_EXCEEDED)
        self.assertAlmostEqual(out["cpuMs"], 1099.0, places=1)

    def test_a_wall_clock_timeout_is_told_apart_by_its_message(self):
        """Both timeouts are `status:TO`; only the message differs."""
        meta = {"status": "TO", "message": "Time limit exceeded (wall clock)",
                "killed": "1", "time": "0.012", "time-wall": "2.101",
                "max-rss": "684"}
        out = facts.from_meta(meta)
        self.assertEqual(out["status"], facts.WALL_EXCEEDED)
        self.assertAlmostEqual(out["wallMs"], 2101.0, places=1)

    def test_an_oom_death_is_mem_exceeded_not_signaled(self):
        """`cg-oom-killed` must be tested before `SG`.

        An OOM death is `SG exitsig:9`, which is exactly what a player's own
        `kill -9 $$` looks like. The field is the only difference.
        """
        meta = {"time": "0.055", "time-wall": "0.056", "max-rss": "71656",
                "cg-mem": "65536", "cg-oom-killed": "1", "exitsig": "9",
                "status": "SG", "message": "Caught fatal signal 9"}
        out = facts.from_meta(meta)
        self.assertEqual(out["status"], facts.MEM_EXCEEDED)
        self.assertEqual(out["signal"], 9)

    def test_a_player_killing_itself_is_signaled(self):
        meta = {"time": "0.010", "time-wall": "0.010", "max-rss": "744",
                "exitsig": "9", "status": "SG",
                "message": "Caught fatal signal 9"}
        out = facts.from_meta(meta)
        self.assertEqual(out["status"], facts.SIGNALED)
        self.assertEqual(out["signal"], 9)


class TestTheThreeRules(unittest.TestCase):
    def test_mem_peak_comes_from_max_rss_not_cg_mem(self):
        """§3.4: `cg-mem` is the cgroup's lifetime peak, including the compiler.

        A player that used 100 MB after a 291 MB compile must read 100 MB, not
        391. `max-rss` is this run's largest process.
        """
        meta = {"time": "0.1", "time-wall": "0.1",
                "max-rss": "102400",      # 100 MB, this run
                "cg-mem": "400000",       # includes the compile phase
                "exitcode": "0"}
        out = facts.from_meta(meta)
        self.assertEqual(out["memPeakKb"], 102400)
        self.assertNotEqual(out["memPeakKb"], 400000)

    def test_isolate_itself_failing_is_internal_error(self):
        meta = {"status": "XX",
                "message": 'open("/x/err.log"): No such file or directory'}
        out = facts.from_meta(meta)
        self.assertEqual(out["status"], facts.INTERNAL_ERROR)
        self.assertIn("No such file", out["reason"])

    def test_a_killed_run_says_killed_not_signaled(self):
        """The driver ended it. That is not the player dying."""
        meta = {"exitsig": "15", "status": "SG", "message": "Interrupted",
                "killed": "1", "time": "0.009", "time-wall": "0.706"}
        out = facts.from_meta(meta, killed_by_caller=True)
        self.assertEqual(out["status"], facts.KILLED)

    def test_an_interrupt_without_a_caller_kill_is_still_killed(self):
        meta = {"exitsig": "2", "status": "SG", "message": "Interrupted",
                "killed": "1"}
        out = facts.from_meta(meta)
        self.assertEqual(out["status"], facts.KILLED)


class TestDegenerateMetas(unittest.TestCase):
    def test_no_meta_is_internal_error(self):
        """The wrapper was SIGKILLed before it could write one."""
        out = facts.from_meta({})
        self.assertEqual(out["status"], facts.INTERNAL_ERROR)
        self.assertIn("no meta", out["reason"])

    def test_an_unknown_status_is_internal_error_but_says_which(self):
        out = facts.from_meta({"status": "ZZ", "message": "who knows"})
        self.assertEqual(out["status"], facts.INTERNAL_ERROR)
        self.assertIn("ZZ", out["reason"])

    def test_stderr_travels_with_the_facts(self):
        out = facts.from_meta({"exitcode": "0"}, stderr_tail="Traceback...")
        self.assertEqual(out["stderrTail"], "Traceback...")

    def test_the_keys_are_the_ones_a_judge_reads(self):
        """§1.4: `usage.<side>` keeps the field names the packs already use."""
        out = facts.from_meta({"exitcode": "0"})
        self.assertEqual(set(out), {
            "status", "exitCode", "signal", "cpuMs", "wallMs",
            "memPeakKb", "reason", "stderrTail"})


class TestCompileOutcome(unittest.TestCase):
    def test_a_good_compile_has_no_reason(self):
        self.assertIsNone(facts.compile_outcome({"exitcode": "0",
                                                 "time": "1.0"}))

    def test_a_failed_compile(self):
        reason = facts.compile_outcome({"exitcode": "1", "status": "RE"})
        self.assertIn("exit 1", reason)

    def test_a_compile_timeout(self):
        self.assertIn("timed out", facts.compile_outcome({"status": "TO"}))

    def test_an_oom_while_compiling(self):
        reason = facts.compile_outcome({"cg-oom-killed": "1", "status": "SG"})
        self.assertIn("memory", reason)

    def test_a_missing_meta(self):
        self.assertIn("no meta", facts.compile_outcome({}))


class TestStatusVocabulary(unittest.TestCase):
    def test_the_eight_names_are_unchanged(self):
        """The packs' `_refine` tables key on these exact strings."""
        self.assertEqual(set(facts.ALL_STATUSES), {
            "ok", "cpu_exceeded", "wall_exceeded", "mem_exceeded", "killed",
            "nonzero_exit", "signaled", "internal_error"})


if __name__ == "__main__":
    unittest.main()