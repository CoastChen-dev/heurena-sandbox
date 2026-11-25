"""Argument parsing, the token, the lock, and the paths.

None of this needs isolate or a kernel, so all of it runs as an ordinary user
-- which is the point of splitting the modules this way. What does need
isolate is tested in test_isolate_runner.py.
"""

from __future__ import annotations

import os
import stat
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import __main__ as entry          # noqa: E402
from heurena_sandbox import config, lock, paths, token  # noqa: E402


class TestPaths(unittest.TestCase):
    """Every path is built in one place, so a typo has one place to live."""

    def test_uses_key_not_evaluation_id(self):
        # S69. If this ever regresses, a re-dispatch of the same game would
        # collide with the run still in flight.
        self.assertEqual(paths.eval_dir("/tmp/heurena", "k-9d2c"),
                         "/tmp/heurena/k-9d2c")

    def test_the_three_directories_sit_under_the_evaluation(self):
        ev = "/tmp/heurena/k1"
        self.assertEqual(paths.judge_dir(ev), "/tmp/heurena/k1/judge")
        self.assertEqual(paths.player_dir(ev, "a"), "/tmp/heurena/k1/a")
        self.assertEqual(paths.player_dir(ev, "b"), "/tmp/heurena/k1/b")

    def test_the_socket_lives_in_the_judge_directory(self):
        # The judge's box mounts EV/judge at /box, so the socket has to be
        # inside it or the judge cannot reach it.
        self.assertEqual(paths.socket_path("/tmp/heurena/k1/judge"),
                         "/tmp/heurena/k1/judge/rpc.sock")

    def test_no_path_contains_the_game_id(self):
        # Same rule, stated the way it went wrong in the docs: a path built
        # from evaluationId would collide on re-dispatch.
        self.assertIn("dispatch-key", paths.eval_dir("/tmp", "dispatch-key"))


class TestToken(unittest.TestCase):
    def setUp(self):
        self.dir = _tmpdir()
        self.path = os.path.join(self.dir, "sandbox.token")

    def tearDown(self):
        _rmtree(self.dir)

    def test_creates_on_first_run(self):
        first = token.load_or_create(self.path)
        self.assertEqual(len(first), 64)
        self.assertTrue(os.path.exists(self.path))

    def test_same_token_on_the_next_run(self):
        # The whole reason it is a file. A new token every boot would mean
        # editing the server whitelist every boot.
        first = token.load_or_create(self.path)
        second = token.load_or_create(self.path)
        self.assertEqual(first, second)

    def test_file_is_root_only(self):
        token.load_or_create(self.path)
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_refuses_a_group_readable_token(self):
        token.load_or_create(self.path)
        os.chmod(self.path, 0o644)
        with self.assertRaises(token.TokenError) as cm:
            token.load_or_create(self.path)
        self.assertIn("chmod", str(cm.exception).lower())

    def test_refuses_an_empty_token(self):
        token.load_or_create(self.path)
        open(self.path, "w").close()
        with self.assertRaises(token.TokenError) as cm:
            token.load_or_create(self.path)
        self.assertIn("empty", str(cm.exception).lower())

    def test_refuses_a_truncated_token(self):
        with open(self.path, "w") as f:
            f.write("abcd")
        os.chmod(self.path, 0o600)
        with self.assertRaises(token.TokenError):
            token.load_or_create(self.path)

    def test_leaves_no_temp_file_behind(self):
        token.load_or_create(self.path)
        leftovers = [n for n in os.listdir(self.dir) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class TestLock(unittest.TestCase):
    def setUp(self):
        self.dir = _tmpdir()
        self.path = os.path.join(self.dir, "sandbox.lock")

    def tearDown(self):
        _rmtree(self.dir)

    def test_second_acquire_is_refused(self):
        """The whole point: two sandboxes would hand out the same uid twice."""
        first = lock.Lock(self.path)
        first.acquire()
        try:
            second = lock.Lock(self.path)
            with self.assertRaises(lock.AlreadyRunning):
                second.acquire()
        finally:
            first.release()

    def test_release_allows_the_next_one(self):
        first = lock.Lock(self.path)
        first.acquire()
        first.release()

        second = lock.Lock(self.path)
        second.acquire()
        second.release()

    def test_error_names_the_holder(self):
        first = lock.Lock(self.path)
        first.acquire()
        try:
            with self.assertRaises(lock.AlreadyRunning) as cm:
                lock.Lock(self.path).acquire()
            self.assertIn(str(os.getpid()), str(cm.exception))
        finally:
            first.release()

    def test_lock_is_released_when_the_process_dies(self):
        """Measured by re-exec: a crashed sandbox must not block its replacement.

        A pid file would fail this -- the file survives, the pid is gone.
        """
        import subprocess
        script = (
            "import sys; sys.path.insert(0, %r)\n"
            "from heurena_sandbox import lock\n"
            "l = lock.Lock(%r); l.acquire()\n"
            "print('locked', flush=True)\n"
        ) % (os.path.join(os.path.dirname(__file__), "..", "src"), self.path)

        child = subprocess.Popen([sys.executable, "-c", script],
                                 stdout=subprocess.PIPE, text=True)
        self.assertEqual(child.stdout.readline().strip(), "locked")

        # While it lives, we cannot take it.
        with self.assertRaises(lock.AlreadyRunning):
            lock.Lock(self.path).acquire()

        child.kill()
        child.wait()

        # After a SIGKILL the kernel drops the flock; we can take it at once.
        taken = lock.Lock(self.path)
        taken.acquire()
        taken.release()


class TestEntryPoint(unittest.TestCase):
    """The three acceptance commands for step 1."""

    def setUp(self):
        self.dir = _tmpdir()
        self.token_file = os.path.join(self.dir, "token")

    def tearDown(self):
        _rmtree(self.dir)

    def test_help_exits_zero(self):
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            entry.main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("--show-token", out.getvalue())

    def test_version(self):
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            entry.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("0.2.0", out.getvalue())

    def test_show_token_prints_and_persists(self):
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = entry.main(["--show-token", "--token-file", self.token_file])
        self.assertEqual(rc, 0)
        printed = out.getvalue().strip()
        self.assertEqual(len(printed), 64)

        # Second call prints the same thing: the token is stable.
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            entry.main(["--show-token", "--token-file", self.token_file])
        self.assertEqual(out2.getvalue().strip(), printed)

    def test_server_url_is_required_without_show_token(self):
        import contextlib
        import io

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = entry.main(["--token-file", self.token_file])
        self.assertEqual(rc, 2)
        self.assertIn("--server-url", err.getvalue())

    def test_print_paths(self):
        import contextlib
        import io

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = entry.main(["--print-paths", "--token-file", self.token_file])
        self.assertEqual(rc, 0)
        self.assertIn("box ids", out.getvalue())


# --- helpers ---------------------------------------------------------------

def _tmpdir() -> str:
    import tempfile
    return tempfile.mkdtemp(prefix="heurena-test-")


def _rmtree(path: str) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()