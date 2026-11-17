"""Admission: two accounts, one answer.

The interesting cases are the ones where the two accounts disagree -- memory
says yes, slots say no -- and the concurrency case, which is the only place in
the project with a lock.
"""

from __future__ import annotations

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from heurena_sandbox.budget import Budget              # noqa: E402


def budget(total_mb=1000, reserve_mb=0, pool=8) -> Budget:
    return Budget(total_mb=total_mb, pool_size=pool, reserve_mb=reserve_mb)


class TestAdmission(unittest.TestCase):
    def test_empty_accepts(self):
        self.assertTrue(budget().can_accept(100, 2))

    def test_memory_is_the_limit(self):
        b = budget(total_mb=1000)
        b.reserve("a", 900, 1)
        self.assertFalse(b.can_accept(200, 1))
        self.assertTrue(b.can_accept(100, 1))

    def test_slots_are_the_limit(self):
        b = budget(total_mb=100_000, pool=4)
        b.reserve("a", 1, 3)
        self.assertFalse(b.can_accept(1, 2))    # 3 + 2 > 4
        self.assertTrue(b.can_accept(1, 1))     # 3 + 1 == 4

    def test_the_smaller_account_wins(self):
        b = budget(total_mb=1000, pool=2)
        b.reserve("a", 500, 1)
        # memory would allow 400 more, slots would not allow 2 more
        self.assertFalse(b.can_accept(400, 2))
        self.assertTrue(b.can_accept(400, 1))

    def test_reserve_mb_is_subtracted(self):
        b = budget(total_mb=1000, reserve_mb=400)
        self.assertFalse(b.can_accept(700, 1))
        self.assertTrue(b.can_accept(600, 1))

    def test_exactly_fitting_is_allowed(self):
        b = budget(total_mb=1000, pool=2)
        self.assertTrue(b.can_accept(1000, 2))


class TestAccounts(unittest.TestCase):
    def test_release_frees_both(self):
        b = budget()
        b.reserve("a", 500, 2)
        self.assertFalse(b.can_accept(600, 1))
        b.release("a")
        self.assertTrue(b.can_accept(600, 1))

    def test_release_is_idempotent(self):
        b = budget()
        b.reserve("a", 500, 2)
        b.release("a")
        b.release("a")                          # must not go negative
        self.assertEqual(b.load(), (0, 0))

    def test_releasing_an_unknown_key_is_harmless(self):
        b = budget()
        b.release("never-reserved")
        self.assertEqual(b.load(), (0, 0))

    def test_load(self):
        b = budget()
        b.reserve("a", 100, 2)
        b.reserve("b", 200, 3)
        self.assertEqual(b.load(), (300, 5))
        self.assertEqual(b.running, 2)


class TestWhyNot(unittest.TestCase):
    def test_names_the_short_account(self):
        b = budget(total_mb=1000, pool=8)
        b.reserve("a", 900, 1)
        msg = b.why_not(200, 1)
        self.assertIn("memory", msg.lower())
        self.assertIn("100", msg)               # how much was free

    def test_names_slots_when_those_are_short(self):
        b = budget(total_mb=100_000, pool=2)
        b.reserve("a", 1, 2)
        msg = b.why_not(1, 1)
        self.assertIn("slot", msg.lower())

    def test_says_fits_when_it_fits(self):
        self.assertEqual(budget().why_not(1, 1), "fits")


class TestConcurrency(unittest.TestCase):
    def test_reserve_and_release_from_many_threads(self):
        """The only lock in the project. It has to actually hold.

        Ten threads each reserve and release repeatedly; the totals must end
        at zero and must never go negative or exceed what was reserved.
        """
        b = budget(total_mb=100_000, pool=1000)
        errors = []

        def worker(tid):
            try:
                for i in range(50):
                    key = f"t{tid}-{i}"
                    b.reserve(key, 10, 1)
                    used_mb, used_slots = b.load()
                    if used_mb < 0 or used_slots < 0:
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
        self.assertEqual(b.load(), (0, 0))

    def test_can_accept_never_sees_a_torn_read(self):
        """A reader concurrent with reservations never sees half a task."""
        b = budget(total_mb=100_000, pool=1000)
        stop = threading.Event()
        bad = []

        def reserver():
            i = 0
            while not stop.is_set():
                b.reserve(f"k{i}", 100, 2)
                b.release(f"k{i}")
                i += 1

        def reader():
            while not stop.is_set():
                used_mb, used_slots = b.load()
                # Every reservation is (100, 2), so the pair must stay
                # proportional. Inconsistent numbers mean a torn read.
                if used_slots * 50 != used_mb:
                    bad.append((used_mb, used_slots))

        threads = [threading.Thread(target=reserver),
                   threading.Thread(target=reserver),
                   threading.Thread(target=reader)]
        for t in threads:
            t.daemon = True
            t.start()
        import time
        time.sleep(0.3)
        stop.set()
        for t in threads:
            t.join(5)
        self.assertEqual(bad, [])


class TestMemTotal(unittest.TestCase):
    def test_reads_a_plausible_number(self):
        from heurena_sandbox.budget import _mem_total_mb
        total = _mem_total_mb()
        self.assertGreater(total, 0, "this host should have /proc/meminfo")
        self.assertLess(total, 10_000_000)


if __name__ == "__main__":
    unittest.main()