"""`isolate_runner` and `boxpool`: the three invariants and the call order.

Two layers of test here, deliberately:

  **against a fake isolate** -- a script that records its argv and writes the
  meta file it was told to. This is where the *sequence* is asserted: what
  flags each of the three calls uses, what happens to the artifact on a failed
  compile, and how `--cleanup` retries. It runs anywhere.

  **against the real binary** -- skipped unless `/usr/bin/isolate` exists and
  the caller can use it. Small, because the point is not to re-test isolate;
  it is to prove the argv this module builds is one isolate accepts.

The three invariants (契约 §四) each have a test that would fail if it stopped
holding. That is the whole reason this file exists: the driver relies on them
and cannot check them itself.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import boxpool, config, isolate_runner   # noqa: E402
from heurena_sandbox import languages                          # noqa: E402

_REAL_ISOLATE = os.path.exists(config.ISOLATE_BIN)


# --- the fake isolate ------------------------------------------------------


class FakeIsolate:
    """A stand-in that records argv and behaves like isolate's three exits.

    `behaviour` maps a phase ("compile" / "run" / "init" / "cleanup") to what
    should happen:

        ("meta", {...})   write this meta file, exit 0
        ("exit", n)       exit n, write nothing
        ("artifact", ...) write a file into the mounted directory, then meta

    Detecting the phase from argv is the point: the tests assert *which*
    commands were issued, so the fake has to know what it was asked to do.
    """

    def __init__(self, directory: str, *, behaviours: dict | None = None):
        self.path = os.path.join(directory, "fake-isolate")
        self.calls: list[list[str]] = []
        self.log = os.path.join(directory, "calls.txt")
        self._behaviours = behaviours or {}
        self._write()

    def _write(self) -> None:
        script = textwrap.dedent('''\
            #!%s
            import json, os, sys

            args = sys.argv[1:]
            with open(%r, "a") as f:
                f.write(json.dumps(args) + "\\n")

            box = next((a.split("=", 1)[1] for a in args if a.startswith("--box-id=")), "?")
            mode = "unknown"
            if "--init" in args:
                mode = "init"
            elif "--cleanup" in args:
                mode = "cleanup"
            elif "--run" in args:
                command = args[args.index("--") + 1:]
                # The compile phase is the one whose command is a compiler or
                # a syntax check; everything else is a player's run.
                mode = "compile" if any(
                    os.path.basename(c) in ("g++", "gcc")
                    or (os.path.basename(c).startswith("python") and "-c" in command)
                    for c in command[:1]) else "run"

            behaviour = json.loads(%r).get(mode, ["meta", {}])

            meta_path = next((a.split("=", 1)[1] for a in args if a.startswith("--meta=")), None)
            box_mount = next((a[len("--dir=box="):].split(":")[0] for a in args
                              if a.startswith("--dir=box=")
                              and a[len("--dir=box="):]), None)

            if behaviour[0] == "artifact":
                _, name, body = behaviour
                if box_mount:
                    target = os.path.join(box_mount, name)
                    with open(target, "w") as f:
                        f.write(body)
                    # g++ marks its output executable; a fake that did not
                    # would pass while the real thing produced a program the
                    # sandbox could not exec.
                    os.chmod(target, 0o755)
                behaviour = ["meta", {"exitcode": str(behaviour[3] if len(behaviour) > 3 else 0),
                                      "time": "1.0"}]

            if behaviour[0] == "meta" and meta_path:
                with open(meta_path, "w") as f:
                    for k, v in behaviour[1].items():
                        f.write(f"{k}:{v}\\n")
                sys.exit(0)
            if behaviour[0] == "exit":
                sys.exit(behaviour[1])
            sys.exit(0)
        ''') % (sys.executable, self.log, json.dumps(self._behaviours))
        with open(self.path, "w") as f:
            f.write(script)
        os.chmod(self.path, 0o755)

    def phases(self) -> list[str]:
        """The mode of each recorded call, in order."""
        out = []
        for args in self.recorded():
            if "--init" in args:
                out.append("init")
            elif "--cleanup" in args:
                out.append("cleanup")
            elif "--run" in args:
                out.append("run")
            else:
                out.append("?")
        return out

    def recorded(self) -> list[list[str]]:
        try:
            with open(self.log) as f:
                import json
                return [json.loads(line) for line in f if line.strip()]
        except OSError:
            return []


class _TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="iso-test-")
        self.addCleanup(_rmtree, self._tmp)
        self.ev = os.path.join(self._tmp, "ev")
        os.makedirs(self.ev, mode=0o777)
        os.chmod(self.ev, 0o777)

    def fake(self, **kwargs) -> FakeIsolate:
        fake = FakeIsolate(self._tmp, **kwargs)
        patcher = mock.patch.object(config, "ISOLATE_BIN", fake.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake


# --- compile ---------------------------------------------------------------


class TestCompile(_TempDirCase):
    def test_a_successful_cpp_compile_leaves_the_artifact(self):
        fake = self.fake(behaviours={"compile": ["artifact", ".prog.tmp", "binary"]})
        isolate_runner.compile_in_box(
            box_id=7, ev_dir=self.ev, language="cpp", timeout_ms=30_000)

        self.assertEqual(os.listdir(self.ev).count(isolate_runner.ARTIFACT), 1)
        artifact = os.path.join(self.ev, isolate_runner.ARTIFACT)
        self.assertTrue(os.access(artifact, os.X_OK))

    def test_the_compile_is_one_run_with_compile_sized_limits(self):
        fake = self.fake(behaviours={"compile": ["artifact", ".prog.tmp", "x"]})
        isolate_runner.compile_in_box(
            box_id=7, ev_dir=self.ev, language="cpp", timeout_ms=30_000)

        args = fake.recorded()[-1]
        self.assertIn("--run", args)
        self.assertIn(f"--cg-mem={config.COMPILE_MEM_KB}", args)
        self.assertIn(f"--processes={config.COMPILE_PROCESSES}", args)
        self.assertIn(f"--dir=box={self.ev}:rw", args)
        self.assertIn("PATH=/usr/bin:/bin", args)
        self.assertIn("--silent", args)

    def test_python_is_syntax_checked_not_compiled(self):
        fake = self.fake()
        isolate_runner.compile_in_box(
            box_id=7, ev_dir=self.ev, language="python", timeout_ms=30_000)

        command = fake.recorded()[-1]
        command = command[command.index("--") + 1:]
        self.assertTrue(command[0].startswith("/"), "absolute: isolate has no PATH lookup")
        self.assertIn("python", command[0])
        self.assertIn("-c", command)
        self.assertIn("main.py", command)
        # No artifact for an interpreted language.
        self.assertNotIn(isolate_runner.ARTIFACT, os.listdir(self.ev))

    # --- invariant 1 ------------------------------------------------------

    def test_a_failed_compile_leaves_no_artifact(self):
        """Invariant 1: the driver uses "the artifact exists" as its second
        check, so a failed compile must not leave one.

        g++ is not required to remove a half-written output, so the compile
        stages to `.prog.tmp` and only renames after a zero exit. Here the
        compiler *did* write the file -- and the exit was non-zero.
        """
        self.fake()
        with mock.patch.object(isolate_runner, "_run_isolate") as run:
            import subprocess

            def side_effect(**kwargs):
                if "--run" not in kwargs["args"]:
                    # The reset before the compile is not what is being
                    # faked; only the compiler is.
                    return subprocess.CompletedProcess([], 0, "", "")
                meta = next(a.split("=", 1)[1] for a in kwargs["args"]
                            if a.startswith("--meta="))
                # The compiler wrote half an output, then failed.
                with open(os.path.join(self.ev, ".prog.tmp"), "w") as f:
                    f.write("half-written")
                with open(meta, "w") as f:
                    f.write("exitcode:1\nstatus:RE\n")
                return subprocess.CompletedProcess([], 0, "", "")

            run.side_effect = side_effect

            with self.assertRaises(isolate_runner.CompileFailed):
                isolate_runner.compile_in_box(
                    box_id=7, ev_dir=self.ev, language="cpp", timeout_ms=30_000)

        self.assertNotIn(isolate_runner.ARTIFACT, os.listdir(self.ev),
                         "a failed compile must not leave an artifact")
        self.assertNotIn(".prog.tmp", os.listdir(self.ev),
                         "nor the staging file")

    def test_a_compile_that_exits_zero_without_output_fails(self):
        """The other half of invariant 1: exit 0 is not proof of a build."""
        self.fake(behaviours={"compile": ["meta", {"exitcode": "0"}]})
        with self.assertRaises(isolate_runner.CompileFailed) as cm:
            isolate_runner.compile_in_box(
                box_id=7, ev_dir=self.ev, language="cpp", timeout_ms=30_000)
        self.assertIn("no executable", str(cm.exception))

    def test_a_compile_timeout_is_a_compile_failure(self):
        self.fake(behaviours={"compile": ["meta", {"status": "TO"}]})
        with self.assertRaises(isolate_runner.CompileFailed) as cm:
            isolate_runner.compile_in_box(
                box_id=7, ev_dir=self.ev, language="cpp", timeout_ms=30_000)
        self.assertIn("timed out", str(cm.exception))

    def test_isolate_failing_during_compile_is_not_a_compile_failure(self):
        """A box problem must not be reported as "your code does not build".

        A player would be told their correct program is broken, and the real
        fault -- the host -- would never be looked at.
        """
        self.fake(behaviours={"compile": ["meta", {"status": "XX",
                                                   "message": "no cgroup"}]})
        with self.assertRaises(isolate_runner.IsolateError):
            isolate_runner.compile_in_box(
                box_id=7, ev_dir=self.ev, language="cpp", timeout_ms=30_000)

    def test_the_compiler_message_has_the_box_path_taken_out(self):
        self.fake()
        with mock.patch.object(isolate_runner, "_run_isolate") as run:
            import subprocess

            def side_effect(**kwargs):
                if "--run" not in kwargs["args"]:
                    return subprocess.CompletedProcess([], 0, "", "")
                meta = next(a.split("=", 1)[1] for a in kwargs["args"]
                            if a.startswith("--meta="))
                with open(meta, "w") as f:
                    f.write("exitcode:1\nstatus:RE\n")
                return subprocess.CompletedProcess(
                    [], 0, "",
                    "/var/lib/isolate/1007/box/main.cpp:1:1: error: nope\n")

            run.side_effect = side_effect
            with self.assertRaises(isolate_runner.CompileFailed) as cm:
                isolate_runner.compile_in_box(
                    box_id=1007, ev_dir=self.ev, language="cpp", timeout_ms=30_000)
        self.assertIn("error: nope", cm.exception.stderr)
        self.assertNotIn("1007", cm.exception.stderr)


# --- reset -----------------------------------------------------------------


class TestReset(_TempDirCase):
    def test_reset_cleans_then_inits(self):
        fake = self.fake()
        isolate_runner.reset_box(box_id=7)
        self.assertEqual(fake.phases(), ["cleanup", "init"])

    # --- invariant 2 ------------------------------------------------------

    def test_reset_leaves_every_file_in_ev_dir(self):
        """Invariant 2, and the reason artifacts are not kept in the box.

        `--init` destroys the box directory. The fake models that by deleting
        everything under the box mount -- which is *not* ev_dir here, because
        the point is that ev_dir is a bind mount and survives.
        """
        for name in ("main.cpp", "prog", "renju.py", "model.bin"):
            with open(os.path.join(self.ev, name), "w") as f:
                f.write("x")

        box_dir = os.path.join(self._tmp, "box")
        os.makedirs(box_dir)
        with open(os.path.join(box_dir, "leftover"), "w") as f:
            f.write("from the compile phase")

        fake = self.fake()
        with mock.patch.object(isolate_runner, "_run_isolate") as run:
            def side_effect(**kwargs):
                import shutil
                import subprocess
                # `--init` wipes the box directory, as isolate does.
                shutil.rmtree(box_dir, ignore_errors=True)
                os.makedirs(box_dir, exist_ok=True)
                return subprocess.CompletedProcess([], 0, "", "")

            run.side_effect = side_effect
            isolate_runner.reset_box(box_id=7)

        self.assertEqual(sorted(os.listdir(self.ev)),
                         ["main.cpp", "model.bin", "prog", "renju.py"])
        self.assertEqual(os.listdir(box_dir), [], "the box directory is cleared")

    def test_a_failed_init_is_an_isolate_error(self):
        fake = self.fake(behaviours={"init": ["exit", 2], "cleanup": ["exit", 0]})
        with self.assertRaises(isolate_runner.IsolateError):
            isolate_runner.reset_box(box_id=7)


# --- run -------------------------------------------------------------------


class TestRun(_TempDirCase):
    def test_the_run_is_read_only_and_carries_the_players_limits(self):
        fake = self.fake()
        meta = os.path.join(self.ev, "meta.txt")
        proc = isolate_runner.run_in_box(
            box_id=7, ev_dir=self.ev, argv=["./prog"],
            limits={"cpuMs": 5000, "wallMs": 20000,
                    "playerMemMb": 256, "procLimit": 8},
            meta_path=meta,
            stdin=__import__("subprocess").DEVNULL,
            stdout=__import__("subprocess").DEVNULL,
            stderr=__import__("subprocess").DEVNULL)
        proc.wait()

        args = fake.recorded()[-1]
        self.assertIn("--cg-mem=262144", args)          # KB, 256 MB
        self.assertIn("--processes=8", args)
        self.assertIn("--time=5", args)
        self.assertIn("--wall-time=20", args)
        self.assertIn(f"--meta={meta}", args)
        self.assertIn("-c", args)
        self.assertIn("/box", args)
        # Read-only: the default rule is deleted and a bare rule is added.
        self.assertIn("--dir=box=", args)
        self.assertIn(f"--dir=box={self.ev}", args)
        self.assertNotIn(f"--dir=box={self.ev}:rw", args)
        self.assertIn("--run", args)
        self.assertEqual(args[args.index("--") + 1:], ["./prog"])

    def test_the_player_environment_forces_blas_single_threaded(self):
        """§6.2. Without it, `import numpy` cannot start under procLimit 8."""
        fake = self.fake()
        meta = os.path.join(self.ev, "meta.txt")
        proc = isolate_runner.run_in_box(
            box_id=7, ev_dir=self.ev, argv=["./prog"],
            limits={"cpuMs": 1, "wallMs": 2, "playerMemMb": 1, "procLimit": 1},
            meta_path=meta, stdin=__import__("subprocess").DEVNULL,
            stdout=__import__("subprocess").DEVNULL,
            stderr=__import__("subprocess").DEVNULL)
        proc.wait()

        # isolate spells them `-E<name>=<value>`, one argv element each.
        args = fake.recorded()[-1]
        self.assertIn("-EOPENBLAS_NUM_THREADS=1", args)
        self.assertIn("-EOMP_NUM_THREADS=1", args)
        self.assertIn("-EMKL_NUM_THREADS=1", args)

    def test_no_cpu_limit_when_none_is_given(self):
        """The judge's box has no `--time`: its budget is the wall clock."""
        fake = self.fake()
        meta = os.path.join(self.ev, "meta.txt")
        proc = isolate_runner.run_in_box(
            box_id=7, ev_dir=self.ev, argv=["./judge.py"],
            limits={"cpuMs": None, "wallMs": 30000,
                    "playerMemMb": 64, "procLimit": 16},
            meta_path=meta, stdin=__import__("subprocess").DEVNULL,
            stdout=__import__("subprocess").DEVNULL,
            stderr=__import__("subprocess").DEVNULL)
        proc.wait()

        args = fake.recorded()[-1]
        self.assertFalse(any(a.startswith("--time=") for a in args))
        self.assertIn("--wall-time=30", args)

    # --- invariant 3 ------------------------------------------------------

    def test_the_meta_is_written_by_the_time_wait_returns(self):
        """Invariant 3. isolate writes the meta during its exit path, so
        waiting for the process *is* the synchronisation -- but that is a
        claim about isolate, and this is the test that holds it."""
        self.fake(behaviours={"run": ["meta", {"exitcode": "0",
                                               "max-rss": "1024",
                                               "time": "0.5"}]})
        meta = os.path.join(self.ev, "meta.txt")
        proc = isolate_runner.run_in_box(
            box_id=7, ev_dir=self.ev, argv=["./prog"],
            limits={"cpuMs": 1000, "wallMs": 2000,
                    "playerMemMb": 64, "procLimit": 4},
            meta_path=meta, stdin=__import__("subprocess").DEVNULL,
            stdout=__import__("subprocess").DEVNULL,
            stderr=__import__("subprocess").DEVNULL)
        proc.wait()
        # No sleep, no polling: the file must already be there and complete.
        parsed = isolate_runner.read_meta(meta)
        self.assertEqual(parsed["max-rss"], "1024")
        self.assertEqual(parsed["time"], "0.5")


# --- cleanup ---------------------------------------------------------------


class TestCleanup(_TempDirCase):
    def test_a_clean_cleanup_succeeds_first_time(self):
        fake = self.fake()
        self.assertTrue(isolate_runner.cleanup_box(box_id=7))
        self.assertEqual(fake.phases(), ["cleanup"])

    def test_a_failed_cleanup_is_retried_once(self):
        """Measured 3/3: a cgroup still draining fails the first attempt and
        succeeds on a retry half a tick later."""
        counter = {"n": 0}
        self.fake()
        real_run = isolate_runner._run_isolate

        def flaky(**kwargs):
            import subprocess
            counter["n"] += 1
            code = 2 if counter["n"] == 1 else 0
            return subprocess.CompletedProcess([], code, "", "")

        with mock.patch.object(isolate_runner, "_run_isolate", side_effect=flaky):
            self.assertTrue(isolate_runner.cleanup_box(box_id=7))
        self.assertEqual(counter["n"], 2)

    def test_two_failures_report_false(self):
        self.fake(behaviours={"cleanup": ["exit", 2]})
        with mock.patch.object(config, "CLEANUP_RETRY_S", 0):
            self.assertFalse(isolate_runner.cleanup_box(box_id=7))

    def test_cleanup_is_idempotent(self):
        fake = self.fake()
        self.assertTrue(isolate_runner.cleanup_box(box_id=7))
        self.assertTrue(isolate_runner.cleanup_box(box_id=7))


# --- read_meta -------------------------------------------------------------


class TestReadMeta(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="meta-test-")
        self.addCleanup(_rmtree, self._tmp)

    def test_values_may_contain_colons(self):
        # `message:open("/x"): No such file` -- partition, not split.
        path = os.path.join(self._tmp, "m")
        with open(path, "w") as f:
            f.write('message:open("/x"): No such file\n')
        self.assertEqual(isolate_runner.read_meta(path)["message"],
                         'open("/x"): No such file')

    def test_a_missing_file_is_an_empty_dict(self):
        self.assertEqual(isolate_runner.read_meta("/nonexistent/meta"), {})

    def test_a_truncated_file_keeps_what_parsed(self):
        path = os.path.join(self._tmp, "m")
        with open(path, "w") as f:
            f.write("exitcode:0\ngarbled line\nmax-rss:99\n")
        parsed = isolate_runner.read_meta(path)
        self.assertEqual(parsed["exitcode"], "0")
        self.assertEqual(parsed["max-rss"], "99")


# --- the signature the contract fixes -------------------------------------


class TestContractSignature(unittest.TestCase):
    """§四: B depends on exactly these, and nothing else.

    A signature change here is a change to a documented interface, so it is
    asserted rather than left to whoever reads the call sites.
    """

    def test_the_four_functions_and_the_exception_exist(self):
        import inspect
        for name in ("compile_in_box", "reset_box", "run_in_box", "cleanup_box"):
            self.assertTrue(callable(getattr(isolate_runner, name)), name)
        self.assertTrue(issubclass(isolate_runner.IsolateError, Exception))

    def test_the_keyword_names_are_the_contracts(self):
        import inspect
        compile_params = inspect.signature(isolate_runner.compile_in_box).parameters
        self.assertEqual(list(compile_params),
                         ["box_id", "ev_dir", "language", "timeout_ms"])
        run_params = inspect.signature(isolate_runner.run_in_box).parameters
        for name in ("box_id", "ev_dir", "argv", "limits", "meta_path",
                     "stdin", "stdout"):
            self.assertIn(name, run_params)


# --- against the real binary ----------------------------------------------


def _can_use_isolate() -> bool:
    if not _REAL_ISOLATE:
        return False
    import subprocess
    try:
        result = subprocess.run(
            [config.ISOLATE_BIN, f"--box-id={config.BOX_ID_FIRST}",
             "--cg", "--cleanup"],
            capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


@unittest.skipUnless(_can_use_isolate(), "needs isolate installed and usable")
class TestRealIsolate(_TempDirCase):
    """The argv this module builds is one isolate accepts.

    Small on purpose: isolate has its own tests, and what is in question here
    is whether this module got the flags right. The full evaluation is
    `test_e2e.py`.
    """

    def setUp(self):
        super().setUp()
        self.box = config.BOX_ID_FIRST
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        isolate_runner.cleanup_box(box_id=self.box)

    def test_python_compiles_then_runs_in_two_phases(self):
        source = "import sys\nfor line in sys.stdin:\n    print(line.strip()[::-1], flush=True)\n"
        with open(os.path.join(self.ev, "main.py"), "w") as f:
            f.write(source)

        isolate_runner.compile_in_box(
            box_id=self.box, ev_dir=self.ev, language="python",
            timeout_ms=20_000)
        isolate_runner.reset_box(box_id=self.box)

        meta = os.path.join(self.ev, "meta.txt")
        import subprocess
        proc = isolate_runner.run_in_box(
            box_id=self.box, ev_dir=self.ev,
            argv=[languages.PYTHON, "-u", "-E", "-s", "main.py"],
            limits={"cpuMs": 5000, "wallMs": 10000,
                    "playerMemMb": 256, "procLimit": 8},
            meta_path=meta, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL)
        out, _ = proc.communicate(b"hello\n", timeout=30)

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(out.strip(), b"olleh")
        parsed = isolate_runner.read_meta(meta)
        self.assertNotIn("status", parsed, "a normal exit writes no status")
        self.assertEqual(parsed["exitcode"], "0")
        self.assertIn("max-rss", parsed)

    def test_a_cpp_compile_puts_a_runnable_artifact_in_ev_dir(self):
        with open(os.path.join(self.ev, "main.cpp"), "w") as f:
            f.write('#include <cstdio>\nint main(){printf("cpp ok\\n");return 0;}\n')

        isolate_runner.compile_in_box(
            box_id=self.box, ev_dir=self.ev, language="cpp", timeout_ms=60_000)
        artifact = os.path.join(self.ev, isolate_runner.ARTIFACT)
        self.assertTrue(os.access(artifact, os.X_OK))
        owner = os.stat(artifact).st_uid
        self.assertNotEqual(owner, os.geteuid(),
                            "the artifact is written by the box uid, not us")

        isolate_runner.reset_box(box_id=self.box)
        self.assertTrue(os.path.exists(artifact),
                        "invariant 2: --init does not touch ev_dir")

        meta = os.path.join(self.ev, "meta.txt")
        import subprocess
        proc = isolate_runner.run_in_box(
            box_id=self.box, ev_dir=self.ev, argv=["./prog"],
            limits={"cpuMs": 5000, "wallMs": 10000,
                    "playerMemMb": 256, "procLimit": 8},
            meta_path=meta, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(out.strip(), b"cpp ok")

    def test_a_broken_cpp_source_leaves_no_artifact(self):
        """Invariant 1, against the real compiler."""
        with open(os.path.join(self.ev, "main.cpp"), "w") as f:
            f.write("int main( { this is not c++ }\n")

        with self.assertRaises(isolate_runner.CompileFailed):
            isolate_runner.compile_in_box(
                box_id=self.box, ev_dir=self.ev, language="cpp",
                timeout_ms=60_000)
        self.assertEqual(
            [n for n in os.listdir(self.ev) if n.startswith(".prog")
             or n == isolate_runner.ARTIFACT],
            [], "a failed compile must leave neither the artifact nor staging")

    def test_the_run_phase_is_read_only(self):
        with open(os.path.join(self.ev, "main.py"), "w") as f:
            f.write("open('escape', 'w').write('x')\n")
        isolate_runner.compile_in_box(
            box_id=self.box, ev_dir=self.ev, language="python",
            timeout_ms=20_000)
        isolate_runner.reset_box(box_id=self.box)

        meta = os.path.join(self.ev, "meta.txt")
        import subprocess
        proc = isolate_runner.run_in_box(
            box_id=self.box, ev_dir=self.ev,
            argv=[languages.PYTHON, "-u", "-E", "-s", "main.py"],
            limits={"cpuMs": 5000, "wallMs": 10000,
                    "playerMemMb": 256, "procLimit": 8},
            meta_path=meta, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        proc.communicate(timeout=30)

        self.assertEqual(proc.returncode, 1)
        parsed = isolate_runner.read_meta(meta)
        self.assertEqual(parsed.get("exitcode"), "1")
        self.assertFalse(os.path.exists(os.path.join(self.ev, "escape")),
                         "the run phase must not be able to write to /box")


class TestRealBoxPool(unittest.TestCase):
    """`BoxPool` against the real binary: acquire, release, sweep."""

    @unittest.skipUnless(_can_use_isolate(), "needs isolate installed and usable")
    def test_a_hundred_acquisitions_leak_nothing(self):
        """The schedule's "run it 100 times and check nothing leaks"."""
        pool = boxpool.BoxPool(first=config.BOX_ID_FIRST, last=config.BOX_ID_FIRST + 9)
        used = []
        for _ in range(100):
            box_id = pool.acquire()
            used.append(box_id)
            self.assertTrue(pool.release(box_id))
        self.assertEqual(pool.in_use(), 0)
        # Every id handed out came from the range, and never one still in use.
        self.assertTrue(all(config.BOX_ID_FIRST <= b <= config.BOX_ID_FIRST + 9
                            for b in used))
        for box_id in set(used):
            self.assertFalse(
                os.path.isdir(os.path.join(config.ISOLATE_BOX_ROOT, str(box_id))),
                f"box {box_id} leaked")

    @unittest.skipUnless(_can_use_isolate(), "needs isolate installed and usable")
    def test_sweep_cleans_an_initialised_box(self):
        box_id = config.BOX_ID_FIRST + 20
        isolate_runner.cleanup_box(box_id=box_id)
        isolate_runner.reset_box(box_id=box_id)
        self.assertTrue(os.path.isdir(os.path.join(config.ISOLATE_BOX_ROOT,
                                                   str(box_id))))
        pool = boxpool.BoxPool(first=box_id, last=box_id)
        self.assertEqual(pool.sweep(), 1)
        self.assertFalse(os.path.isdir(os.path.join(config.ISOLATE_BOX_ROOT,
                                                    str(box_id))))


# --- helpers ---------------------------------------------------------------


def _rmtree(path: str) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()