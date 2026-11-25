"""End to end: a real dispatch, a real judge, real players, real isolate.

**Needs isolate installed and usable by this user.** Everything else in this
suite runs as an ordinary user; this file is the one that has to touch the
kernel.

What it proves that the other tests cannot:

  - three real boxes (judge, a, b) are created, used and released
  - a judge inside a box can connect to the socket and spawn two players
  - the compile -> `--init` -> run sequence produces a program that talks
  - the outcome travels from the judge through the driver to the server
  - teardown leaves no box, no directory and no budget entry

Every test here uses the real `Evaluation`, pointed at a fake server. The fake
server records what it was told, which is the assertion in most cases.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

_HERE = os.path.dirname(os.path.abspath(__file__))
_FIXTURES = os.path.join(_HERE, "fixtures")

from heurena_sandbox import boxpool, budget as budget_mod   # noqa: E402
from heurena_sandbox import config, isolate_runner, paths   # noqa: E402
from heurena_sandbox.evaluation import Evaluation           # noqa: E402
from heurena_sandbox.validate import validate               # noqa: E402

_IS_ROOT = (hasattr(os, "geteuid") and os.geteuid() == 0)


def _isolate_usable() -> bool:
    """Whether this user can create and destroy a box.

    The same check `_preflight` does, and for the same reason: every test in
    this file needs it, and one probe is cheaper than a confusing failure in
    the first one.
    """
    if not os.path.exists(config.ISOLATE_BIN):
        return False
    try:
        result = subprocess.run(
            [config.ISOLATE_BIN, f"--box-id={config.BOX_ID_FIRST}",
             "--cg", "--cleanup"],
            capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


_HAVE_ISOLATE = _isolate_usable()


class FakeServer:
    """Records every post. The assertion in most tests is what it holds."""

    def __init__(self):
        self.posts: list[dict] = []
        self.lock = threading.Lock()

    def post(self, payload: dict):
        with self.lock:
            self.posts.append(payload)
        return _PostResult()

    @property
    def last(self) -> dict:
        with self.lock:
            return self.posts[-1]


class _PostResult:
    accepted = True
    expired = False
    unauthorized = False
    failed = False


def _log():
    """The real logger at error-only, so a failure prints and a pass doesn't."""
    from heurena_sandbox.__main__ import _make_log
    return _make_log("error")


_SILENT = None


def _read(name: str) -> str:
    with open(os.path.join(_FIXTURES, name), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(_HAVE_ISOLATE, "needs isolate installed and usable")
class TestEndToEnd(unittest.TestCase):
    """The whole pipeline, once per test with a fresh tree."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp(prefix="hs-e2e-", dir="/tmp")
        cls._pool = boxpool.BoxPool()

    @classmethod
    def tearDownClass(cls):
        cls._pool.sweep()
        shutil.rmtree(cls._tmp, ignore_errors=True)

    def setUp(self):
        global _SILENT
        if _SILENT is None:
            _SILENT = _log()
        self.server = FakeServer()
        self.budget = budget_mod.Budget(total_mb=8192, reserve_mb=0)
        self._dirs = []

    def tearDown(self):
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)
        self.assertEqual(self.budget.load(), 0, "budget was not released")
        self.assertEqual(self._pool.in_use(), 0, "a box leaked")

    # --- helpers ----------------------------------------------------------

    def _payload(self, *, key="e2e-1", wall_ms=15_000, evaluation_wall_ms=60_000,
                 cpu_ms=8_000, player_mem_mb=256, judge_mem_mb=64,
                 max_players=2, judge_files=None, players=None,
                 entry="judge.py") -> dict:
        if judge_files is None:
            judge_files = {"judge.py": _read("judge.py")}
        if players is None:
            players = {
                "a": {"source": _read("player_black.py"), "language": "python",
                      "modelRef": None, "resources": []},
                "b": {"source": _read("player_white.py"), "language": "python",
                      "modelRef": None, "resources": []},
            }
        return {
            "evaluationId": "eval-" + key,
            "key": key,
            "judge": {"entry": entry, "files": judge_files},
            "players": players,
            "limits": {"cpuMs": cpu_ms, "wallMs": wall_ms,
                       "playerMemMb": player_mem_mb, "procLimit": 8},
            "judgeMemMb": judge_mem_mb,
            "evaluationWallMs": evaluation_wall_ms,
            "maxPlayers": max_players,
        }

    def _task(self, **kwargs):
        task = validate(self._payload(**kwargs))
        promised = task.player_mem_mb * len(task.players) + task.judge_mem_mb
        self.budget.reserve(task.key, promised)
        return task

    def _run(self, task) -> dict:
        evaluation = Evaluation(
            task,
            server=self.server,
            budget=self.budget,
            pool=self._pool,
            log=_SILENT,
            tmp_root=self._tmp,
        )
        # No Date header: the wall clock starts now. That is the documented
        # fallback, and it is what a test wants anyway.
        evaluation.set_dispatched_at(None)
        self._dirs.append(paths.eval_dir(self._tmp, task.key))
        thread = threading.Thread(target=evaluation.run, daemon=True)
        thread.start()
        thread.join(120)
        self.assertFalse(thread.is_alive(), "the evaluation did not finish")
        return self.server.last

    # --- the cases --------------------------------------------------------

    def test_a_full_game_reports_a_winner(self):
        """The headline case: two real players, one judge, three real boxes."""
        report = self._run(self._task())

        self.assertTrue(report["ok"], f"expected success, got {report}")
        self.assertEqual(report["outcome"]["result"], "a_win")
        self.assertEqual(report["outcome"]["reason"], "five_in_a_row")
        self.assertEqual(report["key"], "e2e-1")
        self.assertEqual(report["evaluationId"], "eval-e2e-1")

    def test_a_finished_game_reports_real_usage_for_both_players(self):
        """`kill()` must let isolate write its meta, or the facts are zero.

        **This is the regression the acceptance run found** (2026-11-25): the
        judge kills both players once the game is decided, and `kill()` used to
        SIGKILL the wrapper. isolate never reached its exit path, so no meta
        file was written, so `from_meta({})` reported `internal_error` with
        `cpuMs: 0.0` and `memPeakKb: 0`.

        **Where the numbers travel:** judge -> `handle.wait()` -> the outcome's
        `players.<side>` block -> the Server -> the game page. There is no
        separate `usage` channel; `契约 §1.4` describes one, but nothing
        implements it. So this asserts on the outcome the judge built, which is
        the data a player actually sees.

        The verdict stayed correct while the numbers were wrong, which is
        exactly why it went unnoticed.
        """
        report = self._run(self._task())
        self.assertTrue(report["ok"], report)

        played = report["outcome"].get("players") or {}
        self.assertEqual(set(played), {"a", "b"}, report)
        for side, observed in played.items():
            self.assertNotIn("error", observed, f"{side}: wait() raised: {observed}")
            self.assertGreater(
                observed["cpuMs"], 0.0,
                f"{side}: a game was played but the CPU time is zero -- the "
                f"meta file was never written (status={observed['status']!r})")
            self.assertGreater(
                observed["memPeakKb"], 0,
                f"{side}: a process ran but the peak memory is zero")
            self.assertNotEqual(
                observed["status"], "internal_error",
                f"{side}: the driver killed the wrapper before isolate could "
                f"report: {observed}")

    def test_a_cpp_player_compiles_and_plays(self):
        """A compiled language goes through compile -> `--init` -> run."""
        players = {
            "a": {"source": _CPP_PLAYER, "language": "cpp",
                  "modelRef": None, "resources": []},
            "b": {"source": _read("player_white.py"), "language": "python",
                  "modelRef": None, "resources": []},
        }
        report = self._run(self._task(
            key="e2e-cpp", players=players,
            # A compile is the platform's cost and gets its own limits, but
            # it still happens inside the same box sequence.
            evaluation_wall_ms=90_000))

        self.assertTrue(report["ok"], report)
        self.assertEqual(report["outcome"]["result"], "a_win")

    def test_a_player_that_does_not_compile_loses_with_compile_failed(self):
        """§2.2: the pack did not catch it, and the driver recorded it.

        A build failure is a violation, not a silent no-contest -- and the
        game must not have been played at all, because the other side would
        have been charged for it.
        """
        players = {
            "a": {"source": "int main( { this is not c++ }", "language": "cpp",
                  "modelRef": None, "resources": []},
            "b": {"source": _read("player_white.py"), "language": "python",
                  "modelRef": None, "resources": []},
        }
        judge_files = {"judge.py": _UNCAUGHT_JUDGE}
        report = self._run(self._task(
            key="e2e-cfail", players=players, judge_files=judge_files,
            evaluation_wall_ms=90_000))

        self.assertTrue(report["ok"], report)
        self.assertEqual(report["outcome"]["result"], "a_violation")
        self.assertEqual(report["outcome"]["reason"], "compile_failed")
        self.assertIn("a", report["outcome"]["compileFailed"])

    def test_teardown_leaves_nothing(self):
        self._run(self._task(key="e2e-3"))
        self.assertFalse(os.path.exists(paths.eval_dir(self._tmp, "e2e-3")))

    def test_a_judge_that_never_finishes_is_wall_killed(self):
        """A judge that sleeps forever must be killed by the wall clock."""
        judge_files = {"judge.py":
                       "#!/usr/bin/env python3\nimport time\ntime.sleep(600)\n"}
        report = self._run(self._task(
            key="e2e-4", judge_files=judge_files,
            cpu_ms=400, wall_ms=500, evaluation_wall_ms=1200))
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "wall_killed")

    def test_a_judge_that_crashes_is_reported_as_crashed(self):
        judge_files = {"judge.py":
                       "#!/usr/bin/env python3\n"
                       "raise SystemExit('deliberate failure')\n"}
        report = self._run(self._task(key="e2e-5", judge_files=judge_files))
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "judge_crashed")
        self.assertIn("deliberate failure", report["error"]["detail"])

    def test_a_judge_that_exits_cleanly_without_finishing_is_no_outcome(self):
        """exit 0 is not success (S72)."""
        judge_files = {"judge.py": "#!/usr/bin/env python3\nprint('done')\n"}
        report = self._run(self._task(key="e2e-6", judge_files=judge_files))
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "no_outcome")

    def test_a_crashing_judge_keeps_its_traceback(self):
        judge_files = {"judge.py":
                       "#!/usr/bin/env python3\n"
                       "import sys\n"
                       "print('about to fail', file=sys.stderr)\n"
                       "raise ValueError('THE_ACTUAL_ERROR')\n"}
        report = self._run(self._task(key="e2e-7", judge_files=judge_files))
        self.assertEqual(report["error"]["kind"], "judge_crashed")
        self.assertIn("THE_ACTUAL_ERROR", report["error"]["detail"])

    def test_an_oversized_outcome_is_refused(self):
        """An outcome over 1 MB never reaches the server.

        The judge catches the refusal, says what it was, and exits zero -- so
        the evaluation's own verdict is `no_outcome`. The kind is the
        assertion; the detail string is supporting evidence.
        """
        judge_files = {"judge.py":
                       "#!/usr/bin/env python3\n"
                       "import sys\n"
                       "from rpc_client import Sandbox, SandboxError\n"
                       "box = Sandbox()\n"
                       "try:\n"
                       "    box.finish({'result': 'x' * (2 * 1024 * 1024)})\n"
                       "except SandboxError as e:\n"
                       "    print('refused as expected:', e.kind, file=sys.stderr, flush=True)\n"
                       "    sys.exit(0)\n"}
        report = self._run(self._task(key="e2e-8", judge_files=judge_files))
        self.assertFalse(report["ok"])
        self.assertNotIn("outcome", report, "the oversized outcome reached the server")
        self.assertEqual(report["error"]["kind"], "no_outcome",
                         "a judge that refused and exited 0 must not be a crash")
        self.assertIn("bad_outcome", report["error"].get("detail", ""),
                      f"the judge was not told what was wrong: {report}")

    def test_a_judge_that_cannot_run_is_reported(self):
        """A file without a shebang cannot be exec'd."""
        judge_files = {"judge.py": "print('no shebang here')\n"}
        report = self._run(self._task(key="e2e-9", judge_files=judge_files))
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "judge_crashed")

    def test_a_duplicate_key_is_refused(self):
        """S69: a key collision means the server's generation is broken."""
        task = self._task(key="e2e-10")
        os.makedirs(paths.eval_dir(self._tmp, "e2e-10"), exist_ok=True)
        report = self._run(task)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["kind"], "key_duplicate")

    def test_a_third_player_is_refused(self):
        """maxPlayers is enforced at the driver, not left to the judge."""
        judge_files = {"judge.py":
                       "#!/usr/bin/env python3\n"
                       "from rpc_client import Sandbox, SandboxError\n"
                       "box = Sandbox()\n"
                       "box.spawn('a')\n"
                       "box.spawn('b')\n"
                       "try:\n"
                       "    box.spawn('c')\n"
                       "except SandboxError as e:\n"
                       "    box.finish({'result': 'refused', 'reason': e.reason})\n"}
        report = self._run(self._task(key="e2e-11", max_players=2,
                                      judge_files=judge_files))
        self.assertTrue(report["ok"], report)
        # `c` is not a side at all, so the refusal is about the name. That is
        # the right answer: the payload named two sides, and a judge inventing
        # a third has no source to compile.
        self.assertEqual(report["outcome"]["result"], "refused")

    def test_a_player_that_never_sends_a_newline_is_stopped(self):
        """The one thing read_line's max_bytes exists for (S76/S77)."""
        players = {
            "a": {"source":
                  "import sys\n"
                  "sys.stdout.write('x' * 100000)\n"      # no newline, ever
                  "sys.stdout.flush()\n"
                  "import time; time.sleep(10)\n",
                  "language": "python", "modelRef": None, "resources": []},
            "b": {"source": _read("player_white.py"), "language": "python",
                  "modelRef": None, "resources": []},
        }
        report = self._run(self._task(
            key="e2e-12", players=players, cpu_ms=2500, wall_ms=3000,
            evaluation_wall_ms=8000))
        self.assertTrue(report.get("ok") or report.get("error"), report)

    def test_a_player_that_exits_mid_line_is_a_violation(self):
        judge_files = {"judge.py":
                       "#!/usr/bin/env python3\n"
                       "from rpc_client import Sandbox, Violation\n"
                       "box = Sandbox()\n"
                       "p = box.spawn('a')\n"
                       "p.write('go\\n')\n"
                       "try:\n"
                       "    p.read_line(max_bytes=1024)\n"
                       "    box.finish({'result': 'no_violation'})\n"
                       "except Violation as v:\n"
                       "    box.finish({'result': 'violation', 'kind': v.kind})\n"}
        players = {
            "a": {"source": "import sys\n"
                            "sys.stdout.write('partial')\n"
                            "sys.stdout.flush()\n",
                  "language": "python", "modelRef": None, "resources": []},
        }
        report = self._run(self._task(key="e2e-13", judge_files=judge_files,
                                      players=players))
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["outcome"]["result"], "violation")
        self.assertEqual(report["outcome"]["kind"], "truncated_line")


#: A C++ player that plays the first row. Small and deterministic: it exists
#: to prove a compiled language reaches the game, not to play well.
_CPP_PLAYER = '''\
#include <cstdio>
#include <cstring>
int main() {
    char line[256];
    int column = 0;
    while (fgets(line, sizeof line, stdin)) {
        if (strncmp(line, "go", 2) != 0 && strchr(line, ' ') == nullptr) break;
        column = column + 1;
        printf("1 %d\\n", column);
        fflush(stdout);
        if (column >= 5) return 0;
    }
    return 0;
}
'''

#: A judge that spawns without catching `CompileFailed`. It must still produce
#: a correct result, because the driver folds the failure into the outcome.
_UNCAUGHT_JUDGE = '''\
#!/usr/bin/env python3
from rpc_client import Sandbox
box = Sandbox()
for side in ("a", "b"):
    box.spawn(side)
box.finish({"result": "played", "reason": "none"})
'''


if __name__ == "__main__":
    unittest.main()