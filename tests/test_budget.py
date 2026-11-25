"""Admission: memory, one answer, and the lock underneath it.

**The slot account is gone.** It counted `maxPlayers` against unisolate's
32-uid pool; a box id now comes from `boxpool`, which has a thousand of them
and its own accounting. What is left is the memory account, promising
`playerMemMb * players + judgeMemMb` per evaluation -- the sum of the limits
the boxes will actually enforce, not the old single `totalMemoryMb` that was
doing two jobs 7.8x apart (`最终架构` §3.3).
"""

from __future__ import annotations

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox.budget import Budget              # noqa: E402


def budget(total_mb=1000, reserve_mb=0) -> Budget:
    return Budget(total_mb=total_mb, reserve_mb=reserve_mb)


class TestAdmission(unittest.TestCase):
    def test_empty_accepts(self):
        self.assertTrue(budget().can_accept(100))

    def test_memory_is_the_limit(self):
        b = budget(total_mb=1000)
        b.reserve("a", 900)
        self.assertFalse(b.can_accept(200))
        self.assertTrue(b.can_accept(100))

    def test_reserve_mb_is_subtracted(self):
        b = budget(total_mb=1000, reserve_mb=400)
        self.assertFalse(b.can_accept(700))
        self.assertTrue(b.can_accept(600))

    def test_exactly_fitting_is_allowed(self):
        self.assertTrue(budget(total_mb=1000).can_accept(1000))


class TestAccounts(unittest.TestCase):
    def test_release_frees(self):
        b = budget()
        b.reserve("a", 500)
        self.assertFalse(b.can_accept(600))
        b.release("a")
        self.assertTrue(b.can_accept(600))

    def test_release_is_idempotent(self):
        b = budget()
        b.reserve("a", 500)
        b.release("a")
        b.release("a")                          # must not go negative
        self.assertEqual(b.load(), 0)

    def test_releasing_an_unknown_key_is_harmless(self):
        b = budget()
        b.release("never-reserved")
        self.assertEqual(b.load(), 0)

    def test_load(self):
        b = budget()
        b.reserve("a", 100)
        b.reserve("b", 200)
        self.assertEqual(b.load(), 300)
        self.assertEqual(b.running, 2)


class TestWhyNot(unittest.TestCase):
    def test_names_the_numbers(self):
        b = budget(total_mb=1000)
        b.reserve("a", 900)
        msg = b.why_not(200)
        self.assertIn("memory", msg.lower())
        self.assertIn("100", msg)               # how much was free

    def test_says_fits_when_it_fits(self):
        self.assertEqual(budget().why_not(1), "fits")


class TestConcurrency(unittest.TestCase):
    def test_reserve_and_release_from_many_threads(self):
        """The only lock in the project. It has to actually hold.

        Ten threads each reserve and release repeatedly; the totals must end
        at zero and must never go negative.
        """
        b = budget(total_mb=100_000)
        errors = []

        def worker(tid):
            try:
                for i in range(50):
                    key = f"t{tid}-{i}"
                    b.reserve(key, 10)
                    if b.load() < 0:
                        errors.append("negative")
                    b.release(key)
            except Exception as e:              # noqa: BLE001
                errors.append(repr(e))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)

        self.assertEqual(errors, [])
        self.assertEqual(b.load(), 0)


class TestMemTotal(unittest.TestCase):
    def test_reads_a_plausible_number(self):
        from heurena_sandbox.budget import _mem_total_mb
        total = _mem_total_mb()
        self.assertGreater(total, 0, "this host should have /proc/meminfo")
        self.assertLess(total, 10_000_000)


if __name__ == "__main__":
    unittest.main()