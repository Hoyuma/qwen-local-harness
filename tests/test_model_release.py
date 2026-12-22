"""A score cannot release a replaced GPU lock on retry."""
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import jobs


class ReleaseTests(unittest.TestCase):
    def test_retry_only_while_same_lock_is_present(self):
        owner = dict(pid=1, start=2, job_id="score")
        error = PermissionError()
        error.winerror = 32
        for current, count in [(owner, 2), (dict(owner, at=3), 1), (None, 1)]:
            with patch.object(jobs, "_read", side_effect=[owner, current]), patch.object(
                Path, "unlink", side_effect=[error, None]
            ) as unlink:
                jobs.release(Path("synthetic.lock"), owner)
                self.assertEqual(unlink.call_count, count)

    def test_persistent_error_is_not_silenced(self):
        owner = dict(pid=1, start=2)
        for code, attempts in [(5, 1), (32, 8)]:
            error = PermissionError()
            error.winerror = code
            with patch.object(jobs, "_read", return_value=owner), patch.object(
                Path, "unlink", side_effect=error
            ) as unlink, self.assertRaises(PermissionError):
                jobs.release(Path("synthetic.lock"), owner)
            self.assertEqual(unlink.call_count, attempts)
