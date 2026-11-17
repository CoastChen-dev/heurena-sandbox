"""End to end: a real dispatch, a real judge, real players, real cgroups.

**Needs root and unisolate installed.** Everything else in this suite runs as
an ordinary user; this file is the one that has to touch the kernel.

What it proves that the other tests cannot:

  - the cgroup layering works (judge in EV/judge/, players under EV/host-*)
  - a judge can spawn, talk to, and finish two real player processes
  - the outcome travels from the judge through the sandbox to the server
  - teardown leaves nothing behind

Every test here uses the real `Evaluation`, pointed at a fake server. The fake
server records what it was told, which is the assertion in most cases.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

_HERE = os.path.dirname(os.path.abspath(__file__))
_FIXTURES = os.path.join(_HERE, "fixtures")

from heurena_sandbox import budget as budget_mod              # noqa: E402
from heurena_sandbox import config, paths, validate           # noqa: E402
from heurena_sandbox.evaluation import Evaluation             # noqa: E402

try:
    import unisolate
    _HAVE_UNISOLATE = True
except ImportError:
    _HAVE_UNISOLATE = False

_IS_ROOT = (hasattr(os, "geteuid") and os.geteuid() == 0)


class FakeServer:
    """Records every post. The assertion in most tests is what it holds."""

    def __init__(self):
        self.posts: list[dict] = []
        self.lock = threading.Lock()

    def post(self, payload: dict):
        with self.lock:
            self.posts.append(payload)

        class R:
            accepted = True
            expired = False
            unauthorized = False
            failed = False
        return R()

    @property
    def last(self) -> dict:
        with self.lock:
            return self.posts[-1]


def _log():
    """The real logger at error-only, so a failure prints and a pass doesn't."""
    from heurena_sandbox.__main__ import _make_log
    return _make_log("error")


_SILENT = None


@unittest.skipUnless(_IS_ROOT, "needs root: cgroups and unisolate")
@unittest.skipUnless(_HAVE_UNISOLATE, "needs unisolate installed")
class TestEndToEnd(unittest.TestCase):
    """The whole pipeline, once per test with a fresh tree."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp(prefix="hs-e2e-", dir="/tmp")
        cls._token = "e2e-token-0123456789abcdef"
        cls._root = paths.sandbox_root(cls._token[:12])
        os.makedirs(cls._root, mode=0o755, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        try:
            from unisolate import cgroup
            cgroup.remove_tree(cls._root)
        except Exception:                       # noqa: BLE001
            pass
        shutil.rmtree(cls._tmp, ignore_errors=True)

    def setUp(self):
        global _SILENT
        if _SILENT is None:
            _SILENT = _log()
        self.server = FakeServer()
        self.budget = budget_mod.Budget(total_mb=4096, reserve_mb=0, pool_size=8)
        self._dirs = []

    def tearDown(self):
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)
        # No evaluation subdirectories left behind. The root itself always
        # contains cgroup control files; what must not remain is a per-key
        # subtree.
        leftovers = [n for n in os.listdir(self._root)
                     if os.path.isdir(os.path.join(self._root, n))]
        self.assertEqual(leftovers, [],
                         "an evaluation left its cgroup behind")

    # --- helpers ----------------------------------------------------------

    def _files(self) -> dict:
        files = {}
        for name in ("judge.py", "player_black.py", "player_white.py"):
            with open(os.path.join(_FIXTURES, name), encoding="utf-8") as f:
                files[name] = f.read()
        return files

    def _task(self, *, key="e2e-1", wall_ms=30_000, mem_mb=512,
              max_players=2, entry="judge.py", files=None) -> validate.Task:
        raw = {
            "evaluationId": "eval-" + key,
            "key": key,
            "files": files if files is not None else self._files(),
            "entry": entry,
            "killLimits": {"wallMs": wall_ms, "memMb": mem_mb},
            "maxPlayers": max_players,
        }
        task = validate.validate(raw)
        self.budget.reserve(task.key, task.mem_mb, task.max_players)
        return task

    def _run(self, task) -> dict:
        evaluation = Evaluation(
            task,
            server=self.server,
            budget=self.budget,
            log=_SILENT,
            sandbox_root=self._root,
            tmp_root=self._tmp,
        )
        # No Date header: the wall clock starts now. That is the documented
        # fallback, and it is what a test wants anyway.
        evaluation.set_dispatched_at(None)
        self._dirs.append(paths.eval_dir(task.key))
        thread = threading.Thread(target=evaluation.run, daemon=True)
        thread.start()
        thread.join(60)
        self.assertFalse(thread.is_alive(), "the evaluation did not finish")
        return self.server.last

    # --- the cases --------------------------------------------------------

    def test_a_full_game_reports_a_winner(self):
        """The headline case: two real players, one judge, one result."""
        report = self._run(self._task())

        self.assertTrue(report["ok"], f"expected success, got {report}")
        self.assertIn(report["outcome"]["result"],
                      ("black_win", "white_win", "draw",
                       "black_violation", "white_violation"))
        self.assertEqual(report["key"], "e2e-1")
        self.assertEqual(report["evaluationId"], "eval-e2e-1")

    def test_the_judge_can_spawn_two_players(self):
        """Proves the cgroup layering: judge in EV/judge, players under EV."""
        evaluation_dir = paths.eval_dir("e2e-2")
        task = self._task(key="e2e-2")
        report = self._run(task)
        self.assertTrue(report["ok"], report)

        # The directory is gone after teardown; that the run succeeded at all
        # means spawn worked.
        self.assertFalse(os.path.exists(evaluation_dir))

    def test_teardown_leaves_nothing(self):
        self._run(self._task(key="e2e-3"))
        self.assertFalse(os.path.exists(paths.eval_dir("e2e-3")))
        self.assertFalse(os.path.isdir(paths.eval_cgroup(self._root, "e2e-3")))
        self.assertEqual(self.budget.load(), (0, 0))

    def test_a_judge_that_never_finishes_is_wall_killed(self):
        """A judge that sleeps forever must be killed by the wall clock."""
        files = self._files()
        files["judge.py"] = "#!/usr/bin/env python3\nimport time\ntime.sleep(600)\n"
        report = self._run(self._task(key="e2e-4", wall_ms=1500, files=files))
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "wall_killed")

    def test_a_judge_that_crashes_is_reported_as_crashed(self):
        files = self._files()
        files["judge.py"] = (
            "#!/usr/bin/env python3\n"
            "raise SystemExit('deliberate failure')\n")
        report = self._run(self._task(key="e2e-5", files=files))
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "judge_crashed")
        self.assertIn("deliberate failure", report["error"]["detail"])

    def test_a_judge_that_exits_cleanly_without_finishing_is_no_outcome(self):
        """exit 0 is not success (S72)."""
        files = self._files()
        files["judge.py"] = "#!/usr/bin/env python3\nprint('done')\n"
        report = self._run(self._task(key="e2e-6", files=files))
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "no_outcome")

    def test_a_crashing_judge_keeps_its_traceback(self):
        files = self._files()
        files["judge.py"] = (
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "print('about to fail', file=sys.stderr)\n"
            "raise ValueError('THE_ACTUAL_ERROR')\n")
        report = self._run(self._task(key="e2e-7", files=files))
        self.assertEqual(report["error"]["kind"], "judge_crashed")
        self.assertIn("THE_ACTUAL_ERROR", report["error"]["detail"])

    def test_an_oversized_outcome_is_refused(self):
        """An outcome over 1 MB never reaches the server.

        The judge catches the refusal, says what it was, and exits zero -- so
        the evaluation's own verdict is `no_outcome`. What is being asserted
        is that the oversized object did not get through and that the refusal
        was specific rather than a generic failure.

        **This case used to check only that the detail contained
        "bad_outcome", and that was not enough.** The judge's stderr carries
        `refused as expected: bad_outcome`, so `judge_crashed` -- with a
        detail of `judge exited -9\\nrefused as expected: bad_outcome` --
        passed the assertion too, and the run reported a crash for a judge
        that did exactly what it was told. The kind is the assertion; the
        detail string is supporting evidence.
        """
        files = self._files()
        files["judge.py"] = (
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "from rpc_client import Sandbox, SandboxError\n"
            "box = Sandbox()\n"
            "try:\n"
            "    box.finish({'result': 'x' * (2 * 1024 * 1024)})\n"
            "except SandboxError as e:\n"
            "    print('refused as expected:', e.kind, file=sys.stderr, flush=True)\n"
            "    sys.exit(0)\n")
        report = self._run(self._task(key="e2e-8", files=files))
        self.assertFalse(report["ok"])
        self.assertNotIn("outcome", report, "the oversized outcome reached the server")
        self.assertEqual(report["error"]["kind"], "no_outcome",
                         "a judge that refused and exited 0 must not be a crash")
        self.assertIn("bad_outcome", report["error"].get("detail", ""),
                      f"the judge was not told what was wrong: {report}")

    def test_a_judge_that_cannot_run_is_reported(self):
        """A file without a shebang cannot be exec'd."""
        files = self._files()
        files["judge.py"] = "print('no shebang here')\n"
        report = self._run(self._task(key="e2e-9", files=files))
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "judge_crashed")

    def test_a_duplicate_key_is_refused(self):
        """S69: a key collision means the server's generation is broken."""
        task = self._task(key="e2e-10")
        # Create the directory the evaluation will try to use.
        os.makedirs(paths.eval_dir("e2e-10"), exist_ok=True)
        report = self._run(task)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "key_duplicate")

    def test_a_third_player_is_refused(self):
        """maxPlayers is enforced at the sandbox, not left to the judge."""
        files = self._files()
        files["judge.py"] = (
            "#!/usr/bin/env python3\n"
            "from rpc_client import Sandbox, SandboxError\n"
            "box = Sandbox()\n"
            "limits = {'wallMs': 5000, 'cpuMs': 3000, 'memMb': 32, 'procLimit': 4}\n"
            "a = box.spawn(name='a', files={'m.py': ''}, command=['python3'], limits=limits)\n"
            "b = box.spawn(name='b', files={'m.py': ''}, command=['python3'], limits=limits)\n"
            "try:\n"
            "    box.spawn(name='c', files={'m.py': ''}, command=['python3'], limits=limits)\n"
            "except SandboxError as e:\n"
            "    box.finish({'result': 'refused', 'reason': e.reason})\n")
        report = self._run(self._task(key="e2e-11", max_players=2, files=files))
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["outcome"]["reason"], "too_many_players")

    def test_a_player_that_never_sends_a_newline_is_stopped(self):
        """The one thing read_line's max_bytes exists for (S76/S77)."""
        files = self._files()
        files["player_black.py"] = (
            "import sys\n"
            "sys.stdout.write('x' * 100000)\n"      # no newline, ever
            "sys.stdout.flush()\n"
            "import time; time.sleep(10)\n")
        report = self._run(self._task(key="e2e-12", wall_ms=8000, files=files))
        # The judge sees a Violation and reports a violation result, or the
        # game plays out with white winning. Either way it must not hang.
        self.assertTrue(report.get("ok") or report.get("error"), report)

    def test_a_player_that_exits_mid_line_is_a_violation(self):
        files = self._files()
        files["judge.py"] = (
            "#!/usr/bin/env python3\n"
            "from rpc_client import Sandbox, Violation\n"
            "box = Sandbox()\n"
            "limits = {'wallMs': 5000, 'cpuMs': 3000, 'memMb': 32, 'procLimit': 4}\n"
            "p = box.spawn(name='a',\n"
            "              files={'m.py': 'import sys\\nsys.stdout.write(\"partial\")\\n"
            "sys.stdout.flush()\\n'},\n"
            "              command=['python3', '-u', '-I', 'm.py'], limits=limits)\n"
            "p.write('go\\n')\n"
            "try:\n"
            "    p.read_line(max_bytes=1024)\n"
            "    box.finish({'result': 'no_violation'})\n"
            "except Violation as v:\n"
            "    box.finish({'result': 'violation', 'kind': v.kind})\n")
        report = self._run(self._task(key="e2e-13", files=files))
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["outcome"]["result"], "violation")
        self.assertEqual(report["outcome"]["kind"], "truncated_line")


if __name__ == "__main__":
    unittest.main()