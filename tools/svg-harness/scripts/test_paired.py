import sys
import unittest

from paired import schedule, summarize, worker


class PairedTiming(unittest.TestCase):
    def test_position_bias(self):
        order = list(schedule(14, 42))
        self.assertEqual(order, list(schedule(14, 42)))
        for effect in (1, 0.9):
            ratios = [effect * (1.25 if first == 0 else 0.8) for first in order]
            stats = summarize(ratios, order)
            self.assertAlmostEqual(stats['change'], 100 * (effect - 1))
            self.assertGreater(stats['ab'], 0)
            self.assertLess(stats['ba'], 0)
            self.assertEqual(stats['mad'], 0)
            self.assertEqual(stats['blocks'], 7)

    def test_incomplete_blocks(self):
        with self.assertRaises(ValueError):
            list(schedule(3, 42))
        with self.assertRaises(ValueError):
            summarize([1, 2], [1, 1])

    def test_same_binary_has_independent_persistent_state(self):
        command = [sys.executable, '-uc', 'import sys\nfor i, x in enumerate(sys.stdin): print([i, int(x)])']
        with worker(command) as a, worker(command) as b:
            self.assertEqual(a(150), [0, 150])
            self.assertEqual(a(0), [1, 0])
            self.assertEqual(b(0), [0, 0])

    def test_eof_is_an_error(self):
        with worker([sys.executable, '-c', 'input()']) as run:
            with self.assertRaises(RuntimeError):
                run(0)
