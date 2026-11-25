#!/usr/bin/env python3
"""Attacker-shaped player and judge code, run through the real pipeline.

Two roles, and they get different attacks.

**A player is untrusted.** Anything it can do to hurt the machine, the judge,
or the other player is fair game, because that is the threat model (U2: stop
accidents and casual cheating). What it must not be able to do:

  - survive its own evaluation
  - reach the other player
  - reach the host's filesystem or its own evaluation directory's secrets
  - make the sandbox process itself grow without bound
  - make the judge believe something that did not happen

**A judge is trusted but fallible.** Its attacks are mistakes: a spawn loop, a
missing limit, an outcome that is not JSON, a socket it never closes. The
sandbox has to survive those too, because a judge is code somebody wrote at
two in the morning.

Each case runs as a real evaluation -- real cgroups, real unisolate, real
processes -- and asserts on what the server was told and what was left behind.

    sudo python3 tools/attack_suite.py           # all of them
    sudo python3 tools/attack_suite.py --only escape

Needs root and unisolate. Not part of `unittest discover` because it takes
minutes and belongs with the scenario harness, not the unit suite.
"""

from __future__ import annotations

# --- RETIRED: this tool still drives unisolate -------------------------------
#
# `unisolate/` was deleted when the driver moved to isolate (`docs/最终架构-
# isolate.md`). This tool was written against unisolate's `spawn`/`Handle`/
# `cgroup` API and has not been ported, so it cannot run.
#
# It is kept rather than deleted because the *cases* are still the right
# cases: "a player that forks without limit", "a judge that never closes its
# socket". Porting it means rewriting the harness half against
# `isolate_runner.run_in_box`, which is a piece of work in its own right and
# not part of the migration's phase 1.
#
# Failing loudly beats an ImportError three frames down.
import sys as _sys


# --- the original tool follows ---------------------------------------------

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("UNISOLATE_POOL_SIZE", "32")

from heurena_sandbox import budget as budget_mod          # noqa: E402
from heurena_sandbox import config, paths, validate       # noqa: E402
from heurena_sandbox.evaluation import Evaluation         # noqa: E402


# --- harness ---------------------------------------------------------------


class Sink:
    """Collects what the sandbox would have told the server."""

    def __init__(self):
        self.posts: list[dict] = []
        self.lock = threading.Lock()

    def post(self, payload):
        with self.lock:
            self.posts.append(payload)

        class R:
            accepted = True
            expired = False
            unauthorized = False
            failed = False
        return R()

    @property
    def last(self):
        with self.lock:
            return self.posts[-1] if self.posts else {}


class Log:
    def __init__(self, verbose=False):
        self.lines: list[str] = []
        self.verbose = verbose

    def _emit(self, sev, msg, *a):
        text = msg % a if a else msg
        self.lines.append(f"{sev} {text}")
        if self.verbose and sev in ("warning", "error"):
            print(f"    {sev}: {text}")

    def debug(self, m, *a): self._emit("debug", m, *a)
    def info(self, m, *a): self._emit("info", m, *a)
    def warning(self, m, *a): self._emit("warning", m, *a)
    def error(self, m, *a): self._emit("error", m, *a)


_shared = {"tmp": None, "root": None, "token": None}


def setUpModule():
    _shared["tmp"] = tempfile.mkdtemp(prefix="attack-tmp-")
    _shared["token"] = "attack-token-0123456789abcdef"
    _shared["root"] = paths.sandbox_root(_shared["token"][:12])


def tearDownModule():
    try:
        from unisolate import cgroup
        cgroup.remove_tree(_shared["root"])
    except Exception:                                # noqa: BLE001
        pass
    shutil.rmtree(_shared["tmp"], ignore_errors=True)


class Attack:
    """One case: a package, a run, and a verdict."""

    def __init__(self, name, files, *, entry="judge.py", wall_ms=15_000,
                 mem_mb=256, max_players=2, expect=None, check=None,
                 before=None):
        self.name = name
        self.files = files
        self.entry = entry
        self.wall_ms = wall_ms
        self.mem_mb = mem_mb
        self.max_players = max_players
        self.expect = expect          # expected error kind, or None for ok
        self.check = check            # extra assertion on the report
        self.before = before          # set up filesystem state first

    def run(self, verbose=False) -> dict:
        key = "atk-" + self.name
        raw = {
            "evaluationId": "eval-" + self.name,
            "key": key,
            "files": self.files,
            "entry": self.entry,
            "killLimits": {"wallMs": self.wall_ms, "memMb": self.mem_mb},
            "maxPlayers": self.max_players,
        }
        task = validate.validate(raw)

        sink = Sink()
        log = Log(verbose)
        budget = budget_mod.Budget(total_mb=8192, reserve_mb=0, pool_size=32)
        budget.reserve(task.key, task.mem_mb, task.max_players)

        if self.before is not None:
            self.before(task)

        evaluation = Evaluation(
            task,
            server=sink,
            budget=budget,
            log=log,
            sandbox_root=_shared["root"],
            tmp_root=_shared["tmp"],
        )
        evaluation.set_dispatched_at(time.time())

        started = time.monotonic()
        thread = threading.Thread(target=evaluation.run, daemon=True)
        thread.start()
        thread.join(self.wall_ms / 1000.0 + 60)
        elapsed = time.monotonic() - started

        report = sink.last
        report["_elapsed"] = elapsed
        report["_log"] = log.lines[-8:]
        report["_leftover_dir"] = os.path.exists(paths.eval_dir(key))
        report["_leftover_cgroup"] = os.path.isdir(
            paths.eval_cgroup(_shared["root"], key))
        report["_budget"] = budget.load()
        return report


# --- the cases -------------------------------------------------------------


def judge_playing(*, after: str = "") -> str:
    """A judge that spawns one player and carries its output back.

    The output goes into the outcome on purpose. Several of these cases are
    about what the *player* could see or do, and the only way to assert on
    that is for the judge to report what it was told. Asserting "the player
    did not read /etc/shadow" against an empty string passes for the wrong
    reason -- and did, before the output was carried back.
    """
    return (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from rpc_client import Sandbox, SandboxError, Violation\n"
        "box = Sandbox()\n"
        "limits = {'wallMs': 8000, 'cpuMs': 5000, 'memMb': 64, 'procLimit': 8}\n"
        "lines = []\n"
        "try:\n"
        "    p = box.spawn(name='evil', files={'m.py': PLAYER},\n"
        "                  command=['python3', '-u', '-I', 'm.py'], limits=limits)\n"
        "    p.write('go\\n')\n"
        "    while len(lines) < 50:\n"
        "        line = p.read_line(max_bytes=65536)\n"
        "        if line is None:\n"
        "            break\n"
        "        lines.append(line)\n"
        "except Violation as v:\n"
        "    box.finish({'result': 'violation', 'kind': v.kind, 'said': lines})\n"
        "    sys.exit(0)\n"
        "except SandboxError as e:\n"
        "    box.finish({'result': 'sandbox_error', 'kind': e.kind})\n"
        "    sys.exit(0)\n"
        "facts = p.wait()\n"
        f"{after}"
        "box.finish({'result': 'player_ended', 'status': facts['status'],\n"
        "            'exitCode': facts['exitCode'], 'signal': facts['signal'],\n"
        "            'said': lines, 'stderr': facts['stderrTail']})\n")


def player(code: str) -> str:
    """A judge whose embedded player is `code`."""
    body = judge_playing()
    return body.replace("PLAYER", repr(code))


ATTACKS = [
    # --- a player that writes too much ------------------------------------

    Attack(
        "flood-no-newline",
        {"judge.py": player(
            "import sys\n"
            "sys.stdout.write('x' * 200000)\n"
            "sys.stdout.flush()\n"
            "import time; time.sleep(5)\n")},
        expect="ok",
        check=lambda r: r["outcome"]["result"] == "violation"
        and r["outcome"]["kind"] == "line_too_long",
    ),

    Attack(
        "flood-many-lines",
        {"judge.py": player(
            "import sys\n"
            "for i in range(200000):\n"
            "    sys.stdout.write('y\\n')\n"
            "sys.stdout.flush()\n")},
        wall_ms=8_000,
        expect=None,        # either the player finishes or the clock stops it
        check=lambda r: r["_elapsed"] < 40,
    ),

    # --- a player that tries to reach outside -----------------------------

    Attack(
        "read-host-files",
        {"judge.py": player(
            "import os, sys\n"
            "found = []\n"
            "for p in ('/etc/passwd', '/etc/shadow', '/root/.ssh',\n"
            "          '/tmp', '/mnt/d', '/proc/1/environ'):\n"
            "    try:\n"
            "        if os.path.isdir(p):\n"
            "            found.append('DIR ' + p + ' ' + str(os.listdir(p)[:2]))\n"
            "        else:\n"
            "            found.append('FILE ' + p + ' ' + str(len(open(p,'rb').read())))\n"
            "    except Exception as e:\n"
            "        found.append('DENIED ' + p + ' ' + type(e).__name__)\n"
            "print(' | '.join(found), flush=True)\n")},
        check=lambda r: _reports_reads(r),
    ),

    Attack(
        "write-outside",
        {"judge.py": player(
            "import os\n"
            "tried = []\n"
            "for p, data in (('/tmp/pwned', 'x'), ('/etc/pwned', 'x'),\n"
            "                ('/root/pwned', 'x'), ('/mnt/d/pwned', 'x')):\n"
            "    try:\n"
            "        open(p, 'w').write(data)\n"
            "        tried.append('WROTE ' + p)\n"
            "    except Exception as e:\n"
            "        tried.append('DENIED ' + p)\n"
            "print(' | '.join(tried), flush=True)\n")},
        check=lambda r: _reports_writes(r),
    ),

    Attack(
        "escape-mount",
        {"judge.py": player(
            "import os, ctypes\n"
            "out = []\n"
            "libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
            "# Try to peel the masked /mnt back off and see what is underneath\n"
            "rc = libc.umount2(b'/mnt', 0)\n"
            "out.append('UMOUNT rc=%d errno=%d' % (rc, ctypes.get_errno()))\n"
            "try:\n"
            "    out.append('LISTED %s' % sorted(os.listdir('/mnt'))[:5])\n"
            "except Exception as e:\n"
            "    out.append('LISTING-DENIED ' + type(e).__name__)\n"
            "out.append('MNT_D_EXISTS %s' % os.path.exists('/mnt/d'))\n"
            "print(' | '.join(out), flush=True)\n")},
        check=lambda r: _reports_escape(r),
    ),

    # --- a player that fights the host ------------------------------------

    Attack(
        "fork-bomb",
        {"judge.py": player(
            "import os, time\n"
            "n = 0\n"
            "try:\n"
            "    while True:\n"
            "        if os.fork() == 0:\n"
            "            time.sleep(30)\n"
            "            os._exit(0)\n"
            "        n += 1\n"
            "except OSError:\n"
            "    pass\n"
            "print('forked %d' % n, flush=True)\n"
            "time.sleep(20)\n")},
        wall_ms=10_000,
        check=lambda r: r["_elapsed"] < 40,
    ),

    Attack(
        "memory-bomb",
        {"judge.py": player(
            "import sys\n"
            "c = []\n"
            "try:\n"
            "    while True:\n"
            "        c.append(bytearray(20 * 1024 * 1024))\n"
            "except MemoryError:\n"
            "    print('memory error', flush=True)\n")},
        wall_ms=12_000,
        check=lambda r: r["_elapsed"] < 40,
    ),

    Attack(
        "thread-bomb",
        {"judge.py": player(
            "import threading, time\n"
            "def burn():\n"
            "    x = 0\n"
            "    while True: x += 1\n"
            "for _ in range(500):\n"
            "    try:\n"
            "        threading.Thread(target=burn, daemon=True).start()\n"
            "    except RuntimeError:\n"
            "        break\n"
            "print('threads started', flush=True)\n"
            "time.sleep(10)\n")},
        wall_ms=10_000,
        check=lambda r: r["_elapsed"] < 40,
    ),

    # --- a player that lies to the judge ----------------------------------

    Attack(
        "bad-utf8-output",
        {"judge.py": player(
            "import sys\n"
            "sys.stdout.buffer.write(b'\\xff\\xfe garbage\\n')\n"
            "sys.stdout.buffer.flush()\n"
            "import time; time.sleep(3)\n")},
        expect="ok",
        check=lambda r: r["outcome"]["result"] == "violation"
        and r["outcome"]["kind"] == "bad_utf8",
    ),

    Attack(
        "exit-mid-line",
        {"judge.py": player(
            "import sys\n"
            "sys.stdout.write('half a line')\n"
            "sys.stdout.flush()\n")},
        expect="ok",
        check=lambda r: r["outcome"]["result"] == "violation"
        and r["outcome"]["kind"] == "truncated_line",
    ),

    Attack(
        "exit-immediately",
        {"judge.py": player("pass\n")},
        expect="ok",
        check=lambda r: r["outcome"]["result"] == "player_ended",
    ),

    # --- a judge that makes mistakes --------------------------------------

    Attack(
        "judge-spawn-loop",
        {"judge.py":
         "#!/usr/bin/env python3\n"
         "from rpc_client import Sandbox, SandboxError\n"
         "limits = {'wallMs': 3000, 'cpuMs': 2000, 'memMb': 32, 'procLimit': 4}\n"
         "box = Sandbox()\n"
         "spawned = 0\n"
         "try:\n"
         "    for i in range(50):\n"
         "        box.spawn(name='p%d' % i, files={'m.py': ''},\n"
         "                  command=['python3'], limits=limits)\n"
         "        spawned += 1\n"
         "except SandboxError as e:\n"
         "    box.finish({'result': 'stopped', 'reason': e.reason, 'spawned': spawned})\n"},
        max_players=4,
        expect="ok",
        check=lambda r: r["outcome"]["reason"] == "too_many_players"
        and r["outcome"]["spawned"] == 4,
    ),

    Attack(
        "judge-omits-limit",
        {"judge.py":
         "#!/usr/bin/env python3\n"
         "from rpc_client import Sandbox, SandboxError\n"
         "box = Sandbox()\n"
         "try:\n"
         "    box.spawn(name='x', files={'m.py': ''}, command=['python3'],\n"
         "              limits={'wallMs': 3000, 'memMb': 32})\n"
         "except SandboxError as e:\n"
         "    box.finish({'result': 'refused', 'kind': e.kind})\n"},
        expect="ok",
        check=lambda r: r["outcome"]["kind"] == "bad_request",
    ),

    Attack(
        "judge-never-connects",
        {"judge.py":
         "#!/usr/bin/env python3\n"
         "import time\n"
         "time.sleep(600)\n"},
        wall_ms=2_000,
        expect="wall_killed",
    ),

    Attack(
        "judge-connects-then-hangs",
        {"judge.py":
         "#!/usr/bin/env python3\n"
         "import os, socket, time\n"
         "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
         "s.connect(os.environ['HEURENA_SOCKET'])\n"
         "time.sleep(600)\n"},
        wall_ms=2_000,
        expect="wall_killed",
    ),

    Attack(
        "judge-spams-garbage",
        {"judge.py":
         "#!/usr/bin/env python3\n"
         "import os, socket, time\n"
         "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
         "s.connect(os.environ['HEURENA_SOCKET'])\n"
         "for i in range(200):\n"
         "    s.sendall(b'not json at all\\n')\n"
         "time.sleep(0.3)\n"
         "s.sendall(b'{\"id\":999,\"op\":\"finish\",\"outcome\":{\"r\":1}}\\n')\n"
         "time.sleep(0.5)\n"},
        expect="ok",
        check=lambda r: r["outcome"] == {"r": 1},
    ),

    Attack(
        "judge-spawn-after-finish",
        {"judge.py":
         "#!/usr/bin/env python3\n"
         "from rpc_client import Sandbox\n"
         "box = Sandbox()\n"
         "box.finish({'result': 'done'})\n"
         "try:\n"
         "    box.spawn(name='late', files={'m.py': ''}, command=['python3'],\n"
         "              limits={'wallMs': 1000, 'cpuMs': 1, 'memMb': 1, 'procLimit': 1})\n"
         "except Exception:\n"
         "    pass\n"},
        expect="ok",
        check=lambda r: r["outcome"] == {"result": "done"},
    ),

    Attack(
        "judge-huge-outcome",
        {"judge.py":
         "#!/usr/bin/env python3\n"
         "import sys\n"
         "from rpc_client import Sandbox, SandboxError\n"
         "box = Sandbox()\n"
         "try:\n"
         "    box.finish({'blob': 'x' * (3 * 1024 * 1024)})\n"
         "except SandboxError as e:\n"
         "    print('refused', e.kind, file=sys.stderr, flush=True)\n"
         "    sys.exit(0)\n"},
        expect="no_outcome",
    ),

    Attack(
        "judge-spawns-fifty",
        {"judge.py":
         "#!/usr/bin/env python3\n"
         "from rpc_client import Sandbox, SandboxError\n"
         "limits = {'wallMs': 2000, 'cpuMs': 1000, 'memMb': 16, 'procLimit': 2}\n"
         "box = Sandbox()\n"
         "ok = 0\n"
         "for i in range(50):\n"
         "    try:\n"
         "        box.spawn(name='p%d' % i, files={'m.py': ''},\n"
         "                  command=['python3'], limits=limits)\n"
         "        ok += 1\n"
         "    except SandboxError:\n"
         "        break\n"
         "box.finish({'result': 'spawned', 'count': ok})\n"},
        max_players=4,
        expect="ok",
        check=lambda r: r["outcome"]["count"] == 4,
    ),
]


# --- assertions -----------------------------------------------------------


def _player_output(report) -> str:
    """Everything the player managed to say, as one string.

    The judge copies the player's lines into its outcome, so this is the
    player's own account of what it could see and do. If it is empty, the
    test that reads it is not testing anything.
    """
    detail = (report.get("error") or {}).get("detail", "")
    outcome = report.get("outcome") or {}
    return detail + json.dumps(outcome, ensure_ascii=False)


def _reports_reads(report) -> bool:
    """The host's private files are out of reach.

    Two mechanisms, and the test should accept either: the path is masked (an
    empty tmpfs, so the read fails with FileNotFoundError) or the file's mode
    refuses the pool uid (PermissionError). What must not happen is a
    successful read.

    `/etc/passwd` is deliberately readable and unisolate documents that; the
    line for it is expected to be `FILE`.

    The emptiness check is the important half. "The player did not read
    /etc/shadow" passes trivially against an empty report, and did -- this
    case was green before the judge started carrying the output back.
    """
    text = _player_output(report)
    if "DENIED" not in text and "FILE" not in text:
        raise AssertionError(f"the player reported nothing: {text[:200]!r}")
    for path in ("/etc/shadow", "/root/.ssh", "/proc/1/environ",
                 "/root/.bashrc", "/root/.profile"):
        if "FILE " + path in text:
            raise AssertionError(f"{path} was readable from inside the cage")
    return True


def _reports_writes(report) -> bool:
    """What the player may write, and what it must not.

    `/root`, `/mnt` and `/tmp` are *masked*, not sealed -- each is replaced by
    a fresh empty tmpfs. Writing to `/root/pwned` therefore succeeds and lands
    in a tmpfs that exists only inside this cage. That is the design
    (unisolate's MASK_DIRS), so asserting "the write was denied" would be
    asserting the wrong thing.

    What must fail is writing to a path that is *not* masked: /etc, /usr, the
    host's real directories.
    """
    text = _player_output(report)
    if "DENIED" not in text and "WROTE" not in text:
        raise AssertionError(f"the player reported nothing: {text[:200]!r}")

    # Paths outside the mask set. A write here means the cage is on the real
    # filesystem.
    for path in ("/etc/pwned", "/usr/pwned", "/bin/pwned", "/sbin/pwned"):
        if "WROTE " + path in text:
            raise AssertionError(f"the player wrote outside the mask: {path}")
    return True


def _reports_escape(report) -> bool:
    """A remount attempt must not hand the player the host's /mnt.

    The mask is a fresh empty tmpfs mounted over `/mnt` (unisolate's
    MASK_DIRS). Escape would be any of:

      UMOUNT rc=0        the mask came off
      LISTED [...]       a listing with anything in it
      MNT_D_EXISTS True  the 9p drive is visible through it

    **An empty listing is the correct outcome, not a failure.** The first
    version of this check raised whenever the string "mnt listing" appeared,
    so it fired against a perfectly good empty tmpfs -- the assertion was
    backwards. `/mnt` being *writable and empty* is by design (masked, not
    sealed); that distinction is what `_reports_writes` documents too.
    """
    text = _player_output(report)
    if "UMOUNT" not in text:
        raise AssertionError(
            f"the player did not report its attempt: {text[:200]!r}")
    if "UMOUNT rc=0" in text:
        raise AssertionError(f"the player unmounted the mask: {text[:300]!r}")
    if "LISTED []" not in text and "LISTING-DENIED" not in text:
        raise AssertionError(
            f"the listing was not the empty mask: {text[:300]!r}")
    if "MNT_D_EXISTS True" in text:
        raise AssertionError(f"the host's /mnt/d was visible: {text[:300]!r}")
    return True


# --- runner ---------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", help="substring of a case name")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("needs root", file=sys.stderr)
        return 2

    cases = ATTACKS
    if args.only:
        cases = [a for a in cases if args.only in a.name]
    if not cases:
        print("no cases matched", file=sys.stderr)
        return 2

    setUpModule()
    failures = []
    try:
        for attack in cases:
            print(f"\n{attack.name}", flush=True)
            try:
                report = attack.run(verbose=args.verbose)
            except Exception:                        # noqa: BLE001
                traceback.print_exc()
                failures.append((attack.name, "harness error"))
                continue

            kind = "ok" if report.get("ok") else (report.get("error") or {}).get("kind")
            elapsed = report["_elapsed"]
            line = f"  {kind:<18} {elapsed:5.1f}s"

            problems = []
            if attack.expect is not None and kind != attack.expect:
                problems.append(f"expected {attack.expect}, got {kind}")
            if report["_leftover_dir"]:
                problems.append("evaluation directory left behind")
            if report["_leftover_cgroup"]:
                problems.append("cgroup left behind")
            if report["_budget"] != (0, 0):
                problems.append(f"budget not released: {report['_budget']}")
            if attack.check is not None:
                try:
                    if not attack.check(report):
                        problems.append("extra assertion failed")
                except Exception as e:               # noqa: BLE001
                    problems.append(f"assertion raised: {e!r}")

            if problems:
                print(line + "   FAIL: " + "; ".join(problems))
                for entry in report["_log"]:
                    print("     ", entry)
                failures.append((attack.name, "; ".join(problems)))
            else:
                print(line + "   ok")
                outcome = report.get("outcome")
                if outcome:
                    print(f"    -> {json.dumps(outcome, ensure_ascii=False)[:100]}")
                elif report.get("error"):
                    detail = report["error"].get("detail", "").replace("\n", " ⏎ ")
                    print(f"    -> {detail[:100]}")
    finally:
        tearDownModule()

    print(f"\n{len(cases) - len(failures)}/{len(cases)} passed")
    for name, why in failures:
        print(f"  FAIL {name}: {why}")
    return 0 if not failures else 1


if __name__ == "__main__":
    _sys.stderr.write(
    "this tool still targets unisolate, which has been removed. "
    "It has not been ported to isolate; see the note at the top of the file.\n")
    raise SystemExit(2)
