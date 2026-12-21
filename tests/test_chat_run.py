"""Run the console's pure JavaScript loop in the normal test suite when Node is available."""
import shutil
import subprocess
import unittest
from pathlib import Path


class ChatRunTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for console JavaScript")
    def test_chat_loop(self):
        result = subprocess.run(
            ["node", str(Path(__file__).with_name("chat_run.mjs"))],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout.decode("utf8", errors="replace")[-2500:])
