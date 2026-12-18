"""Read-only consultations stay within the configured workspace."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from qwen_local_harness import mcp_workspace


class ConsultTests(unittest.TestCase):
    def test_reads_only_requested_file_and_refuses_escape_and_oversize(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace, sessions = root / "workspace", root / "sessions"
            workspace.mkdir()
            sessions.mkdir()
            (workspace / "a.py").write_text("value = 42\n", encoding="utf-8")
            (workspace / "large.txt").write_text("x" * 16001, encoding="utf-8")
            env = {"QWEN_AGENT_WORKSPACE": str(workspace), "QWEN_AGENT_SESSIONS": str(sessions)}
            model = AsyncMock(return_value={"status": "proposal"})
            with patch.dict(os.environ, env), patch.object(mcp_workspace, "propose", model):
                result = asyncio.run(mcp_workspace.consult("What is value?", ["a.py"]))
                self.assertEqual(result["status"], "proposal")
                self.assertEqual(result["files"][0]["path"], "a.py")
                self.assertIn("value = 42", model.call_args.args[0])
                self.assertEqual(asyncio.run(mcp_workspace.consult("?", ["../secret.txt"]))["status"],
                                 "invalid_workspace_or_file")
                self.assertEqual(asyncio.run(mcp_workspace.consult("?", ["large.txt"]))["status"],
                                 "context_too_large")
                self.assertEqual(model.await_count, 1)


if __name__ == "__main__":
    unittest.main()
