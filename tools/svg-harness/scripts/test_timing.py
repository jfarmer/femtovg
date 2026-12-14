import json
import math
import sys
import subprocess
import unittest
from unittest.mock import mock_open, patch

import numpy as np

import timing


class TimingTests(unittest.TestCase):
    def test_same_binary_keeps_distinct_arms_and_reverses_execution(self):
        calls = []

        def measure(build, arm, i):
            calls.append((build, arm, i))
            return len(calls)

        pairs = list(timing.paired_runs('base', 'base', 2, measure))
        self.assertEqual(pairs, [(1, 2), (4, 3)])
        self.assertEqual(calls, [('base', 'A', 0), ('base', 'B', 0), ('base', 'B', 1), ('base', 'A', 1)])

    def test_change_is_median_of_paired_ratios(self):
        pairs = [(10, 9), (100, 110), (1, 5)]
        result = timing.comparison(pairs)
        self.assertEqual(result.before, 10)
        self.assertEqual(result.after, 9)
        self.assertAlmostEqual(result.change_pct, 10)
        self.assertEqual(timing.comparison_cells(result), ('10.0000', '9.0000', '+10.0', '-10.0 .. +400.0'))

    def test_comparison_requires_one_row_per_pair(self):
        pairs = np.array([[1, 4], [2, 6], [3, 3]])
        self.assertEqual(timing.comparison(pairs), timing.Comparison(2, 4, 200, 0, 300))
        self.assertEqual(timing.comparison(pairs[:1]), timing.Comparison(1, 4, 300, 300, 300))
        for invalid in (pairs.T, pairs[:, 0], pairs[:, :1], pairs[:, :, None]):
            with self.subTest(shape=invalid.shape), self.assertRaises(ValueError):
                timing.comparison(invalid)

    def test_square_input_keeps_builds_in_columns(self):
        samples = np.array([[1, 4], [2, 8]])
        self.assertEqual(timing.comparison(samples), timing.Comparison(1.5, 6, 300, 300, 300))

    def test_ratio_respects_caller_underflow_policy(self):
        with np.errstate(under='ignore'):
            self.assertEqual(timing.comparison([(1e300, 1e-300)]).change_pct, -100)
            with self.assertRaises(FloatingPointError):
                timing.comparison([(1e-300, 1e300)])

    def test_unusable_measurement_invalidates_the_metric_in_either_arm(self):
        for bad in (None, 0, -1, math.inf, math.nan):
            for pair in ((bad, 1), (1, bad)):
                result = timing.comparison([(1, 2), pair])
                self.assertIsNone(result)
                self.assertEqual(timing.change_cells(result), ('-', '-'))
                self.assertEqual(timing.comparison_cells(result), ('-',) * 4)
        with self.assertRaises(ValueError):
            timing.comparison([])

    def test_soak_input(self):
        header = ('pass,file,zoom,wall_ms,cpu_ms,transient_bytes,maxrss,peak_footprint,peak_graphics,'
                  'footprint_after,graphics_after,passes,command_buffers\n')
        tail = ',0,1024,,,,,1,1'
        with patch('builtins.open', mock_open(read_data=header + '0,a,b,1,2,3' + tail)):
            row, = timing.read_soak('soak.csv')
            self.assertEqual((row['file'], row['wall_ms'], row['cpu_ms']), ('a,b', 2, 3))
        for line in ('', '0,a,1,2', '0,a,1,nan,3' + tail, '0,a,1,2,-1' + tail):
            with patch('builtins.open', mock_open(read_data=header + line)), self.assertRaises(ValueError):
                timing.read_soak('soak.csv')

    def test_soak_memory_uses_the_requested_frames(self):
        rows = [{'footprint_after': str(timing.MiB), 'peak_footprint': str(2 * timing.MiB)},
                {'footprint_after': '', 'peak_footprint': ''}]
        self.assertIsNone(timing.soak_memory(rows, 'footprint_after'))
        self.assertIsNone(timing.soak_memory(rows, 'peak_footprint'))
        self.assertEqual(timing.soak_memory(rows[::-1], 'footprint_after'), 1)
        rows[-1]['peak_footprint'] = str(timing.MiB)
        self.assertEqual(timing.soak_memory(rows, 'peak_footprint'), 2)

    def test_percentiles_match_rust_summary(self):
        odd = dict(timing.soak_percentiles([3, 1, 2], [7, 9, 8]))
        np.testing.assert_array_equal(odd['p50'], [2, 8])
        even = dict(timing.soak_percentiles(range(1, 101), range(200, 100, -1)))
        np.testing.assert_array_equal(even['p50'], [50.5, 150.5])
        np.testing.assert_array_equal(even['p95'], [95, 195])
        np.testing.assert_array_equal(even['p99'], [99, 199])

    @patch('timing.build_binary', return_value='svg-harness')
    @patch('timing.subprocess.run')
    def test_cpu_excludes_startup(self, run, binary):
        data = dict(frames=3, wall=dict(median_ms=1), encode=dict(median_ms=.5),
                    first_ms=1000, user_s=1.5, sys_s=.25, steady_cpu_ms=.125)
        result = subprocess.CompletedProcess([], 0, json.dumps(data), '')
        run.return_value = result
        self.assertEqual(timing.run_time('base', 'x', 'hd', 3).cpu_ms, .125)
        with self.assertRaises(ValueError):
            timing.run_time('base', 'x', 'hd', 4)

    def test_failed_command_preserves_diagnostic(self):
        cmd = [sys.executable, '-c', 'raise SystemExit("bad input")']
        with self.assertRaises(subprocess.CalledProcessError) as error:
            timing.checked_run(cmd)
        self.assertIn('bad input', error.exception.stderr)

    def test_invalid_counts_fail_before_running_either_build(self):
        for mode, option in [([], 'pairs'), (['instr'], 'repeats'), (['soak'], 'runs')]:
            with patch.object(sys, 'argv', ['timing.py', *mode, 'a', 'b', 'x', f'{option}=0']):
                with self.assertRaisesRegex(ValueError, option):
                    timing.main()

    @patch('timing.build_binary', return_value='svg-harness')
    @patch('timing.checked_run')
    def test_counters_preserve_missing_cycles(self, run, binary):
        for system, instructions, cycles in [
            ('Darwin', '123 instructions retired', '456 cycles elapsed'),
            ('Linux', '123,,instructions', '456,,cycles'),
        ]:
            with self.subTest(system=system), patch('timing.platform.system', return_value=system):
                run.return_value.stderr = instructions
                self.assertEqual(timing.counters('base', 'x', 'hd', 3), timing.Counters(123, None))
                run.return_value.stderr += '\n' + cycles
                self.assertEqual(timing.counters('base', 'x', 'hd', 3), timing.Counters(123, 456))
