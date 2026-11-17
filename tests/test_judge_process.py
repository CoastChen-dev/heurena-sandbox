"""The judge's process: start it, kill it, reap it, keep its last words.

No cgroups and no unisolate here -- this class is deliberately just a
subprocess and a pipe, so most of it can be tested as an ordinary user. The
one thing that needs care is the exit-code race in `kill_then_reap`, which is
why the first test below exists.
"""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import config                       # noqa: E402
from heurena_sandbox.judge_process import (              # noqa: E402
    JudgeProcess, JudgeStartError, build_env, exec_path)


class _Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="jp-test-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def _script(self, body: str) -> str:
        path = os.path.join(self.dir, "judge.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env python3\n" + textwrap.dedent(body))
        os.chmod(path, 0o755)
        return path

    def _process(self, body: str, **kwargs) -> JudgeProcess:
        proc = JudgeProcess(
            cwd=self.dir,
            env=build_env(os.path.join(self.dir, "sock"),
                          self.dir, {"PYTHONUNBUFFERED": "1"}),
            **kwargs,
        )
        proc.start(self._script(body))
        self.addCleanup(proc.close)
        return proc


class TestKillThenReap(_Base):
    def test_a_clean_exit_keeps_its_own_status(self):
        """The race that made a correct judge look crashed.

        A judge that calls `sys.exit(0)` and a judge that is killed are
        indistinguishable from `poll()` for as long as the interpreter is
        tearing down. The old code checked `poll()` once and fired SIGKILL on
        `None` -- so a judge which had already decided got its exit 0 rewritten
        to -9, and the verdict reported `judge_crashed` for a judge that did
        exactly what it was told.

        The fix is the short exit window before signalling; this asserts the
        observable consequence, not the mechanism.
        """
        proc = self._process("""
            raise SystemExit(0)
        """)
        status = proc.kill_then_reap(config.JUDGE_EXIT_GRACE_S)
        self.assertEqual(status, 0)
        self.assertEqual(proc.exit_status, 0)
        self.assertTrue(proc.reaped)

    def test_a_running_judge_is_killed(self):
        # The other half: a judge that genuinely hangs must not survive.
        proc = self._process("""
            import time
            time.sleep(600)
        """)
        started = time.monotonic()
        status = proc.kill_then_reap(config.JUDGE_KILL_WAIT_S)
        elapsed = time.monotonic() - started

        self.assertEqual(status, -9)
        # The exit window is a pause before signalling, not a stall; a hung
        # judge should be gone in well under the reap timeout.
        self.assertLess(elapsed, config.JUDGE_KILL_WAIT_S)

    def test_a_nonzero_exit_is_preserved(self):
        # `judge_crashed` needs the real code in the detail, so an ordinary
        # traceback must not be laundered into -9.
        proc = self._process("""
            raise RuntimeError("nope")
        """)
        status = proc.kill_then_reap(config.JUDGE_EXIT_GRACE_S)
        self.assertEqual(status, 1)


class TestLogTail(_Base):
    def test_keeps_the_newest_output(self):
        # The ring buffer's whole purpose: a traceback is at the end, not the
        # beginning, so a judge that prints a lot must not lose its last words.
        # A deliberately tiny cap, so the truncation actually happens instead
        # of the test passing because 5000 lines happened to fit.
        proc = self._process("""
            for i in range(5000):
                print("line %04d" % i, flush=True)
        """, log_bytes=1024)
        proc.kill_then_reap(config.JUDGE_EXIT_GRACE_S)

        tail = proc.log_tail(4096).decode("utf-8", "replace")
        self.assertIn("line 4999", tail)
        self.assertNotIn("line 0000", tail)
        self.assertLessEqual(len(tail), 1024)

    def test_empty_when_nothing_was_printed(self):
        proc = self._process("""
            pass
        """)
        proc.kill_then_reap(config.JUDGE_EXIT_GRACE_S)
        self.assertEqual(proc.log_tail(4096), b"")

    def test_tail_does_not_consume(self):
        # `log_tail` is called more than once per evaluation -- once for the
        # verdict detail, once for the log line. A consuming read would make
        # the second caller see an empty string.
        proc = self._process("""
            print("hello", flush=True)
        """)
        proc.kill_then_reap(config.JUDGE_EXIT_GRACE_S)
        self.assertEqual(proc.log_tail(4096), proc.log_tail(4096))
        self.assertIn(b"hello", proc.log_tail(4096))


class TestStart(_Base):
    def test_missing_entry_raises(self):
        proc = JudgeProcess(cwd=self.dir, env={})
        with self.assertRaises(JudgeStartError):
            proc.start(os.path.join(self.dir, "does-not-exist"))
        proc.close()

    def test_reap_before_start_is_not_an_error(self):
        # The teardown path runs even when setup failed; asking an unstarted
        # process to die must be a no-op rather than a None dereference.
        proc = JudgeProcess(cwd=self.dir, env={})
        self.assertIsNone(proc.kill_then_reap(1.0))
        proc.close()


class TestBuildEnv(unittest.TestCase):
    def test_is_a_whitelist(self):
        # Inheriting would leak the sandbox's environment into the judge, and
        # the judge decides whether player code gets isolated.
        env = build_env("/run/x.sock", "/home/j")
        self.assertNotIn("LD_PRELOAD", env)
        self.assertEqual(env["HEURENA_SOCKET"], "/run/x.sock")
        self.assertEqual(env["HOME"], "/home/j")
        self.assertTrue(env["TMPDIR"].startswith("/home/j"))

    def test_extra_overrides(self):
        env = build_env("/run/x.sock", "/home/j", {"HOME": "/elsewhere"})
        self.assertEqual(env["HOME"], "/elsewhere")

    def test_exec_path_is_absolute(self):
        self.assertEqual(exec_path("/a/b", "judge.py"), "/a/b/judge.py")


if __name__ == "__main__":
    unittest.main()
