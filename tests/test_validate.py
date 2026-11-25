"""The dispatch gate, table-driven.

Every rejection rule gets a case. These run as an ordinary user because the
module is a set of pure functions -- which is the point of keeping the rules
away from the code that acts on them.

The shape is `docs/契约-work载荷与judge接口.md` §1.1. Each case below is a
payload that is valid as written except for the named field, so the assertion
names the rule that should have fired.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox import config, validate            # noqa: E402
from heurena_sandbox.validate import InvalidTask, Task  # noqa: E402


def dispatch(**overrides) -> dict:
    """A dispatch that is valid as written, so overrides name what is wrong."""
    base = {
        "evaluationId": "42",
        "key": "e-9f3a",
        "judge": {
            "entry": "judge.py",
            "files": {
                "judge.py": "#!/usr/bin/env python3\nprint('hi')\n",
                "renju.py": "SIZE = 15\n",
            },
        },
        "players": {
            "a": {"source": "print('a')\n", "language": "python",
                  "modelRef": None, "resources": ["renju.py"]},
            "b": {"source": "print('b')\n", "language": "cpp",
                  "modelRef": None, "resources": []},
        },
        "limits": {"cpuMs": 10000, "wallMs": 60000,
                   "playerMemMb": 512, "procLimit": 8},
        "judgeMemMb": 64,
        # > 2 x wallMs. The contract's own example (§1.1) writes 90000 here
        # with a 60000 player wall clock, which violates §1.2's own rule --
        # see the note in `validate`.
        "evaluationWallMs": 130000,
        "maxPlayers": 2,
    }
    base.update(overrides)
    return base


def _players(**sides) -> dict:
    """A players block with one side changed."""
    players = dict(dispatch()["players"])
    players.update(sides)
    return players


class TestAccepts(unittest.TestCase):
    def test_a_normal_dispatch(self):
        task = validate.validate(dispatch())
        self.assertIsInstance(task, Task)
        self.assertEqual(task.key, "e-9f3a")
        self.assertEqual(task.evaluation_id, "42")
        self.assertEqual(task.judge.entry, "judge.py")
        self.assertEqual(task.wall_ms, 60000)
        self.assertEqual(task.cpu_ms, 10000)
        self.assertEqual(task.player_mem_mb, 512)
        self.assertEqual(task.proc_limit, 8)
        self.assertEqual(task.judge_mem_mb, 64)
        self.assertEqual(task.evaluation_wall_ms, 130000)
        self.assertEqual(task.max_players, 2)

    def test_judge_files_never_contain_player_code(self):
        """Z1: a submission called `judge.py` must not become the judge.

        The shape is the fix. A player's code has exactly one entry point,
        and `judge.files` holds only what the pack shipped.
        """
        raw = dispatch()
        raw["players"]["a"]["source"] = "EVIL"
        task = validate.validate(raw)
        self.assertNotIn("EVIL", task.judge.files.values())

    def test_player_source_is_where_the_player_lives(self):
        task = validate.validate(dispatch())
        self.assertEqual(task.players["a"].source, "print('a')\n")
        self.assertEqual(task.players["b"].language, "cpp")

    def test_the_sides_need_not_be_both_present(self):
        task = validate.validate(dispatch(
            maxPlayers=2,
            players={"a": dispatch()["players"]["a"]}))
        self.assertEqual(set(task.players), {"a"})

    def test_key_may_be_independently_chosen(self):
        task = validate.validate(dispatch(key="dispatch-001", evaluationId="eval-9"))
        self.assertEqual(task.key, "dispatch-001")
        self.assertEqual(task.evaluation_id, "eval-9")

    def test_resource_files_are_the_ones_players_declared(self):
        task = validate.validate(dispatch())
        self.assertEqual(task.resource_files(), {"renju.py": "SIZE = 15\n"})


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

        ("judge missing", {"judge": None}, "judge is missing"),
        ("judge.files missing", {"judge": {"entry": "j.py"}}, "judge.files is missing"),
        ("judge.files empty", {"judge": {"entry": "j.py", "files": {}}},
         "judge.files is missing"),
        ("judge file content empty", {"judge": {"entry": "j.py",
                                               "files": {"j.py": ""}}}, "empty"),
        ("judge file content not a string", {"judge": {"entry": "j.py",
                                                       "files": {"j.py": 42}}},
         "not a non-empty string"),
        ("judge file name with a slash", {"judge": {"entry": "j.py",
                                                    "files": {"a/b.py": "x"}}}, "flat"),
        ("judge file name is dot-dot", {"judge": {"entry": "j.py",
                                                  "files": {"..": "x"}}},
         "directory reference"),
        ("judge entry missing", {"judge": {"files": {"j.py": "x"}}},
         "judge.entry is missing"),
        ("judge entry not in files", {"judge": {"entry": "other.py",
                                                "files": {"j.py": "x"}}},
         "not among judge.files"),
        ("judge entry is a path", {"judge": {"entry": "../judge.py",
                                             "files": {"../judge.py": "x"}}},
         "flat"),

        ("players missing", {"players": None}, "players is missing"),
        ("players empty", {"players": {}}, "players is missing"),
        ("players third side", {"players": {**dispatch()["players"],
                                            "c": dispatch()["players"]["a"]}},
         "the sides are"),
        ("player source missing", {"players": _players(
            a={"source": None, "language": "python", "modelRef": None})},
         "source is missing"),
        ("player source empty", {"players": _players(
            a={"source": "", "language": "python", "modelRef": None})},
         "source is missing"),
        ("player language unknown", {"players": _players(
            a={"source": "x", "language": "rust", "modelRef": None})},
         "is not one of"),
        ("player language missing", {"players": _players(
            a={"source": "x", "modelRef": None})}, "is not one of"),
        ("player modelRef relative", {"players": _players(
            a={"source": "x", "language": "python", "modelRef": "m.bin"})},
         "absolute"),
        ("player modelRef not a string", {"players": _players(
            a={"source": "x", "language": "python", "modelRef": 42})},
         "not a string or null"),
        ("player resources not a list", {"players": _players(
            a={"source": "x", "language": "python", "modelRef": None,
               "resources": "renju.py"})}, "not an array"),
        ("player resource not shipped", {"players": _players(
            a={"source": "x", "language": "python", "modelRef": None,
               "resources": ["missing.py"]})}, "did not ship"),

        ("limits missing", {"limits": None}, "limits is missing"),
        ("wallMs missing", {"limits": {"cpuMs": 1, "playerMemMb": 1,
                                       "procLimit": 1}}, "wallMs"),
        ("cpuMs missing", {"limits": {"wallMs": 1, "playerMemMb": 1,
                                      "procLimit": 1}}, "cpuMs"),
        ("playerMemMb missing", {"limits": {"wallMs": 1, "cpuMs": 1,
                                            "procLimit": 1}}, "playerMemMb"),
        ("procLimit missing", {"limits": {"wallMs": 1, "cpuMs": 1,
                                          "playerMemMb": 1}}, "procLimit"),
        ("wallMs zero", {"limits": {"wallMs": 0, "cpuMs": 1,
                                    "playerMemMb": 1, "procLimit": 1}}, "positive"),
        ("procLimit a bool", {"limits": {"wallMs": 10, "cpuMs": 1,
                                         "playerMemMb": 1, "procLimit": True}},
         "not an integer"),

        ("judgeMemMb missing", {"judgeMemMb": None}, "judgeMemMb"),
        ("judgeMemMb zero", {"judgeMemMb": 0}, "positive"),

        ("evaluationWallMs missing", {"evaluationWallMs": None}, "evaluationWallMs"),
        ("evaluationWallMs not above 2 x wallMs", {"evaluationWallMs": 120000},
         "greater than"),

        ("maxPlayers missing", {"maxPlayers": None}, "maxPlayers"),
        ("maxPlayers zero", {"maxPlayers": 0}, "positive"),
        ("maxPlayers a string", {"maxPlayers": "2"}, "not an integer"),
        ("maxPlayers too many", {"maxPlayers": 3}, "at most 2"),
        ("more players than maxPlayers", {"maxPlayers": 1}, "maxPlayers is 1"),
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

    def test_cpu_cannot_exceed_wall(self):
        raw = dispatch(limits={"cpuMs": 70000, "wallMs": 60000,
                               "playerMemMb": 512, "procLimit": 8})
        with self.assertRaises(InvalidTask) as cm:
            validate.validate(raw)
        self.assertIn("cpu", str(cm.exception).lower())


class TestSizes(unittest.TestCase):
    def test_judge_files_total_is_capped(self):
        # The cap is on the whole package, not per file (S49's rule, new
        # budget): a thousand small files exhaust the process just as well as
        # one enormous one.
        chunk = "x" * (config.MAX_JUDGE_FILES_BYTES // 2 + 1)
        raw = dispatch(judge={"entry": "judge.py",
                              "files": {"judge.py": "#!/bin/sh\n",
                                        "big1.txt": chunk, "big2.txt": chunk}})
        with self.assertRaises(InvalidTask) as cm:
            validate.validate(raw)
        self.assertIn("bytes", str(cm.exception).lower())

    def test_player_source_is_capped(self):
        raw = dispatch(players=_players(
            a={"source": "x" * (config.MAX_SOURCE_BYTES + 1),
               "language": "python", "modelRef": None}))
        with self.assertRaises(InvalidTask) as cm:
            validate.validate(raw)
        self.assertIn("source", str(cm.exception).lower())
        self.assertIn("cap", str(cm.exception).lower())


class TestModelRef(unittest.TestCase):
    def test_an_existing_absolute_file_is_accepted(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            path = f.name
        self.addCleanup(os.unlink, path)
        task = validate.validate(dispatch(players=_players(
            a={"source": "x", "language": "python", "modelRef": path})))
        self.assertEqual(task.players["a"].model_ref, path)

    def test_a_missing_file_is_refused(self):
        raw = dispatch(players=_players(
            a={"source": "x", "language": "python",
               "modelRef": "/nonexistent/model.bin"}))
        with self.assertRaises(InvalidTask) as cm:
            validate.validate(raw)
        self.assertIn("does not exist", str(cm.exception))

    def test_a_directory_is_not_a_model(self):
        raw = dispatch(players=_players(
            a={"source": "x", "language": "python", "modelRef": "/tmp"}))
        with self.assertRaises(InvalidTask):
            validate.validate(raw)


class TestSpawnTimeChecks(unittest.TestCase):
    def test_player_name_shape(self):
        for good in ("a", "b", "black", "x_1"):
            self.assertTrue(validate.player_name_ok(good), good)
        for bad in ("", "a/b", "a b", "x" * 33, None, 7):
            self.assertFalse(validate.player_name_ok(bad), bad)

    def test_side_must_be_a_contract_side(self):
        self.assertTrue(validate.side_ok("a"))
        self.assertTrue(validate.side_ok("b"))
        for bad in ("black", "c", "", None):
            self.assertFalse(validate.side_ok(bad), bad)


if __name__ == "__main__":
    unittest.main()