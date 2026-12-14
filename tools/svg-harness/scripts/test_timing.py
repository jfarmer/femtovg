import json
import subprocess
import unittest
from unittest.mock import patch

import timing


class TimingTests(unittest.TestCase):
    @patch('timing.build_binary', return_value='svg-harness')
    @patch('timing.subprocess.run')
    def test_cpu_excludes_startup_and_failed_runs_are_rejected(self, run, binary):
        data = dict(frames=3, wall=dict(median_ms=1), encode=dict(median_ms=.5),
                    first_ms=1000, user_s=1.5, sys_s=.25, steady_cpu_ms=.125)
        result = subprocess.CompletedProcess([], 0, json.dumps(data), '')
        run.return_value = result
        self.assertEqual(timing.run_time('base', 'x', 'hd', 3).cpu_ms, .125)
        with self.assertRaises(SystemExit):
            timing.run_time('base', 'x', 'hd', 4)
        result.returncode = 1
        with self.assertRaises(SystemExit):
            timing.run_time('base', 'x', 'hd', 3)
