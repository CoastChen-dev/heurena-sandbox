"""The dispatch gate, table-driven.

Every rejection rule gets a case. These run as an ordinary user because the
module is a set of pure functions -- which is the point of keeping the rules
away from the code that acts on them.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import config, validate            # noqa: E402
from heurena_sandbox.validate import InvalidTask, Task  # noqa: E402


def dispatch(**overrides) -> dict:
    """A dispatch that is valid as written, so overrides name what is wrong."""
    base = {
        "evaluationId": "eval-7f3a",
        "key": "k-9d2c",
        "files": {"judge.py": "#!/usr/bin/env python3\nprint('hi')\n",
                  "player_a.py": "print('a')\n"},
        "entry": "judge.py",
        "killLimits": {"wallMs": 30000, "memMb": 2048},
        "maxPlayers": 2,
    }
    base.update(overrides)
    return base


class TestAccepts(unittest.TestCase):
    def test_a_normal_dispatch(self):
        task = validate.validate(dispatch())
        self.assertIsInstance(task, Task)
        self.assertEqual(task.key, "k-9d2c")
        self.assertEqual(task.evaluation_id, "eval-7f3a")
        self.assertEqual(task.entry, "judge.py")
        self.assertEqual(task.wall_ms, 30000)
        self.assertEqual(task.mem_mb, 2048)
        self.assertEqual(task.max_players, 2)

    def test_key_may_be_independently_chosen(self):
        # S69: key is the identity; evaluationId is a label. They need not
        # look alike.
        task = validate.validate(dispatch(key="dispatch-001", evaluationId="eval-9"))
        self.assertEqual(task.key, "dispatch-001")
        self.assertEqual(task.evaluation_id, "eval-9")


class TestRejects(unittest.TestCase):
    cases = [
        # (label, overrides, expected substring)
        ("not an object", {"__raw__": ["not", "a", "dict"]}, "not an object"),

        ("key missing", {"key": None}, "key is missing"),
        ("key empty", {"key": ""}, "key is missing"),
        ("key with a slash", {"key": "a/b"}, "must match"),
        ("key with a dot", {"key": "a.b"}, "must match"),
        ("key with a newline", {"key": "a\nb"}, "must match"),
        ("key too long", {"key": "k" * 65}, "must match"),
        ("key with a space", {"key": "a b"}, "must match"),

        ("evaluationId with a newline", {"evaluationId": "e\nval"}, "must match"),

        ("files missing", {"files": None}, "files is missing"),
        ("files empty", {"files": {}}, "files is missing"),
        ("files not an object", {"files": []}, "files is missing"),
        ("file content not a string", {"files": {"j.py": 42}}, "not a string"),
        ("file name with a slash", {"files": {"a/b.py": "x"}}, "flat"),
        ("file name with a backslash", {"files": {"a\\b.py": "x"}}, "flat"),
        ("file name is dot-dot", {"files": {"..": "x"}}, "directory reference"),
        ("file name is dot", {"files": {".": "x"}}, "directory reference"),
        ("file name with NUL", {"files": {"a\0b": "x"}}, "flat"),
        ("file name with a newline", {"files": {"a\nb": "x"}}, "flat"),
        ("file name too long", {"files": {"n" * 300: "x"}}, "too long"),

        ("entry missing", {"entry": None}, "entry is missing"),
        ("entry not in files", {"entry": "other.py"}, "not among files"),
        ("entry is a path", {"entry": "../judge.py"}, "not among files"),

        ("killLimits missing", {"killLimits": None}, "killLimits is missing"),
        ("wallMs missing", {"killLimits": {"memMb": 1}}, "wallMs"),
        ("memMb missing", {"killLimits": {"wallMs": 1}}, "memMb"),
        ("wallMs zero", {"killLimits": {"wallMs": 0, "memMb": 1}}, "positive"),
        ("memMb negative", {"killLimits": {"wallMs": 1, "memMb": -5}}, "positive"),
        ("wallMs a bool", {"killLimits": {"wallMs": True, "memMb": 1}}, "not an integer"),

        ("maxPlayers missing", {"maxPlayers": None}, "maxPlayers"),
        ("maxPlayers zero", {"maxPlayers": 0}, "positive"),
        ("maxPlayers a string", {"maxPlayers": "2"}, "not an integer"),
    ]

    def test_each_rejection(self):
        for label, overrides, expected in self.cases:
            with self.subTest(label):
                if "__raw__" in overrides:
                    raw = overrides["__raw__"]
                else:
                    raw = dispatch(**overrides)
                with self.assertRaises(InvalidTask) as cm:
                    validate.validate(raw)
                self.assertIn(expected.lower(), str(cm.exception).lower(),
                              f"{label}: got {cm.exception!r}")


class TestFilesSize(unittest.TestCase):
    def test_total_size_is_capped(self):
        # The cap is on the whole package, not per file (S49): a thousand
        # small files exhaust the process just as well as one enormous one.
        chunk = "x" * (config.MAX_FILES_BYTES // 2 + 1)
        raw = dispatch(files={"judge.py": "#!/bin/sh\n",
                              "big1.txt": chunk, "big2.txt": chunk})
        with self.assertRaises(InvalidTask) as cm:
            validate.validate(raw)
        self.assertIn("bytes", str(cm.exception).lower())

    def test_a_normal_package_passes(self):
        raw = dispatch(files={"judge.py": "#\n" + "x" * 100_000})
        validate.validate(raw)


class TestPlayerName(unittest.TestCase):
    def test_accepts_short_identifiers(self):
        for name in ("black", "white", "p1", "player_a", "a" * 32):
            self.assertTrue(validate.player_name_ok(name), name)

    def test_rejects_bad_shapes(self):
        for name in ("", "a" * 33, "a b", "a/b", "a\nb", None, 42, "ümlaut"):
            self.assertFalse(validate.player_name_ok(name), repr(name))


class TestOrdering(unittest.TestCase):
    def test_reports_the_first_problem(self):
        """Two things wrong; the message should name the first one.

        Reporting one at a time is deliberate: a list of six things wrong is
        harder to act on than the first, and fixing it usually reveals whether
        the rest were real.
        """
        raw = dispatch(key="bad key", maxPlayers=0)
        with self.assertRaises(InvalidTask) as cm:
            validate.validate(raw)
        self.assertIn("key", str(cm.exception).lower())


if __name__ == "__main__":
    unittest.main()