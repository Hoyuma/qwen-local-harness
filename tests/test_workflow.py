import argparse
import json
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import agent, behavior
from qwen_local_harness.qwen_propose import base_url
from qwen_local_harness.setup import create_demo
from qwen_local_harness.workspace import Files, digest


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = create_demo(Path(scratch.name) / "demo with spaces", "http://127.0.0.1:8081", None)
        self.workspace = self.root / "workspace"
        self.target = self.workspace / "inventory.json"
        self.state = self.root / "sessions" / "checkpoint.json"
        self.files = Files(self.workspace)

    def test_assert_text_ignores_line_separators(self):
        expected = "# Changelog\n\n- retries: 3 -> 7"
        cases = {"lf": b"# Changelog\n\n- retries: 3 -> 7\n",
                 "crlf": b"# Changelog\r\n\r\n- retries: 3 -> 7\r\n",
                 "mixed": b"# Changelog\r\n\n- retries: 3 -> 7\r\n"}
        for endings, data in cases.items():
            with self.subTest(endings=endings):
                (self.workspace / "notes.md").write_bytes(data)
                result = self.files.assert_text("notes.md", expected, final_newline=True)
                self.assertTrue(result["passed"], result)
                self.assertEqual(result["line_endings"], endings)
                self.assertEqual(result["sha256"], digest(data))
                # Without final_newline the trailing newline is still part of the text.
                self.assertFalse(self.files.assert_text("notes.md", expected)["passed"])
                # Expected text written with CRLF matches either file too.
                self.assertTrue(self.files.assert_text("notes.md", expected.replace("\n", "\r\n") + "\r\n")["passed"])

    def test_assert_text_still_detects_wrong_text_and_missing_newline(self):
        (self.workspace / "notes.md").write_bytes(b"# Changelog\r\n- retries: 3 -> 8\r\n")
        self.assertFalse(self.files.assert_text("notes.md", "# Changelog\n- retries: 3 -> 7", True)["passed"])
        (self.workspace / "notes.md").write_bytes(b"# Changelog\r\n- retries: 3 -> 7")
        result = self.files.assert_text("notes.md", "# Changelog\n- retries: 3 -> 7", True)
        self.assertFalse(result["passed"])
        self.assertFalse(result["ends_with_newline"])
        self.assertTrue(self.files.assert_text("notes.md", "# Changelog\n- retries: 3 -> 7")["passed"])

    def args(self, **changes):
        values = dict(verify=False, resume=False, accept_behavior=False, behavior_result=None,
                      refresh_behavior_request=False, request_behavior=False, workspace=self.workspace,
                      state=self.state, resume_note=None, task=self.root / "objective.txt",
                      criteria=self.root / "criteria.json", allow_public_search=False, allow_git_review=False,
                      write_path=["inventory.json"], read_only=False, behavior_path=["inventory.json"],
                      behavior_attempts=3, steps=3, turn_seconds=30, compact_every=6,
                      final_compact=False, finalize=False)
        values.update(changes)
        return argparse.Namespace(**values)

    def test_generated_files_parse_and_match(self):
        with (self.root / ".codex" / "config.toml").open("rb") as handle:
            codex = tomllib.load(handle)["mcp_servers"]["qwen_local"]
        claude = json.loads((self.root / ".mcp.json").read_bytes())["mcpServers"]["qwen_local"]
        for key in ("command", "args", "env"):
            self.assertEqual(codex[key], claude[key])
        self.assertEqual(json.loads(codex["env"]["QWEN_AGENT_WRITE_PATHS"]), ["inventory.json"])
        with self.assertRaises(ValueError):
            create_demo(self.root, "http://127.0.0.1:8081", None)

    def test_nonloopback_is_rejected(self):
        with patch.dict(os.environ, QWEN_BASE_URL="http://[::1]:8082"):
            self.assertEqual(base_url(), "http://[::1]:8082")
        with patch.dict(os.environ, QWEN_BASE_URL="http://192.0.2.1:8081"):
            with self.assertRaises(ValueError):
                base_url()

    def test_checkpoint_lock_serializes_same_task(self):
        with agent.checkpoint_lock(self.state):
            with self.assertRaises(OSError):
                with agent.checkpoint_lock(self.state):
                    self.fail("A second worker acquired the same checkpoint")
        with agent.checkpoint_lock(self.state):
            pass

    def test_time_budget_preserves_checkpoint_and_operator_can_request(self):
        with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}), \
                patch.object(agent, "count_tokens", return_value=1200), \
                patch.object(agent.time, "monotonic", side_effect=[0, 0, 31]), \
                patch.object(agent, "open_request") as inference:
            result = agent.run(self.args())
        self.assertEqual(result["pause_reason"], "time_budget")
        inference.assert_not_called()
        self.assertFalse(json.loads(self.state.read_bytes())["pending"])
        with patch.object(agent, "request") as network:
            pending = agent.run(self.args(resume=True, request_behavior=True))["behavior"]
            paused = agent.run(self.args(resume=True))
        network.assert_not_called()
        self.assertEqual(paused["pause_reason"], "operator_review_required")
        self.assertEqual(pending["sha256"], digest(self.target.read_bytes()))

    def test_finalize_without_approval_never_calls_model(self):
        with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}), \
                patch.object(agent.time, "monotonic", side_effect=[0, 31]):
            agent.run(self.args())
        with patch.object(agent, "request") as network:
            refused = agent.run(self.args(resume=True, finalize=True))
        network.assert_not_called()
        self.assertEqual(refused["status"], "finalize_refused")
        self.assertEqual(refused["checks"][0]["check"], "behavior_gate")
        self.assertFalse(refused["checks"][0]["passed"])

    def test_gate_rejects_stale_multifile_result_and_operator_acceptance(self):
        other = self.workspace / "other.txt"
        other.write_text("old", encoding="utf-8")
        gate = behavior.configure(self.files, ["inventory.json", "other.txt"], 2)
        baseline = behavior.request_check(self.files, gate)
        verdict = {key: baseline[key] for key in ("request_id", "sha256")}
        behavior.record(self.files, gate, {**verdict, "passed": 0, "failed": 1, "failures": ["Example mismatch"]})
        self.assertFalse(behavior.finish_status(self.files, gate)["accepted"])
        other.write_text("new", encoding="utf-8")
        candidate = behavior.request_check(self.files, gate)
        verdict = {key: candidate[key] for key in ("request_id", "sha256")}
        verdict.update(passed=2, failed=0, failures=[])
        other.write_text("changed while pending", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            behavior.record(self.files, gate, verdict)
        refreshed = behavior.refresh_request(self.files, gate)
        behavior.record(self.files, gate, {**verdict, "request_id": refreshed["request_id"],
                                           "sha256": refreshed["sha256"]})
        self.assertTrue(behavior.finish_status(self.files, gate)["accepted"])
        other.write_text("changed after passing", encoding="utf-8")
        self.assertFalse(behavior.finish_status(self.files, gate)["accepted"])

    def test_write_allowlist_and_stale_edit(self):
        with self.assertRaisesRegex(ValueError, "allowlist"):
            agent.dispatch("create_file", {"path": "outside.txt", "text": "x"}, self.files, None,
                           {"write_paths": []})
        with self.assertRaises(ValueError):
            self.files.edit_file("inventory.json", "0" * 64, "3", "7")
        self.assertIn(b'"retries":3', self.target.read_bytes())

    def test_large_source_file_is_read_in_windows_and_edited(self):
        big = self.files.root / "big.py"
        big.write_bytes(b"".join(b"value_%d = %d\n" % (i, i) for i in range(12000)))
        self.assertGreater(big.stat().st_size, 96_000)
        page = self.files.read_file("big.py", 11000, 120)
        self.assertEqual(page["total_lines"], 12000)
        self.assertLessEqual(len(page["text"]), 4800)
        hit = self.files.find_text("value_11500 =")["matches"]
        self.assertEqual(hit[0]["line"], 11501)
        result = self.files.edit_file("big.py", page["sha256"], "value_11500 = 11500", "value_11500 = -1")
        self.assertLessEqual(len(result["diff"]), 4000)
        self.assertIn(b"value_11500 = -1\n", big.read_bytes())
        big.write_bytes(b"x" * 512_001)
        with self.assertRaisesRegex(ValueError, "512 KB"):
            self.files.read_file("big.py")


if __name__ == "__main__":
    unittest.main()
