import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import agent, autogate, project, patch_export
from qwen_local_harness.setup import create_demo
from qwen_local_harness.workspace import digest

TEST_SOURCE = '''import json, unittest
class Inventory(unittest.TestCase):
    def test_values(self):
        with open("inventory.json", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data, {"warehouse": "North", "retries": 7, "timeout": 12})
'''

CONFIG = '''autonomy = "{autonomy}"
[write]
paths = ["inventory.json"]
[gate]
command = ["{{python}}", "-I", "-m", "unittest", "discover", "-s", "tests"]
result = "unittest"
timeout_seconds = 60
max_runs = {max_runs}
protected = ["tests/**"]
[review]
max_rejects = {max_rejects}
'''


class AutoGateTests(unittest.TestCase):
    def setUp(self, autonomy="auto-until-pr", max_runs=3, max_rejects=1):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = create_demo(Path(scratch.name) / "demo", "http://127.0.0.1:8081", None)
        self.workspace = self.root / "workspace"
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests" / "test_inventory.py").write_text(TEST_SOURCE, encoding="utf-8")
        self.target = self.workspace / "inventory.json"
        self.config = self.root / "qwen-project.toml"
        self.config.write_text(CONFIG.format(autonomy=autonomy, max_runs=max_runs, max_rejects=max_rejects),
                               encoding="utf-8")
        (self.root / "sessions" / "t").mkdir()
        self.state = self.root / "sessions" / "t" / "checkpoint.json"
        self.create()

    def args(self, **changes):
        values = dict(verify=False, resume=True, accept_behavior=False, behavior_result=None,
                      refresh_behavior_request=False, request_behavior=False, workspace=self.workspace,
                      state=self.state, resume_note=None, task=self.root / "objective.txt",
                      criteria=self.root / "criteria.json", allow_public_search=False, allow_git_review=False,
                      write_path=None, read_only=False, behavior_path=None, behavior_attempts=3, steps=3,
                      turn_seconds=30, compact_every=6, final_compact=False, finalize=False,
                      project_config=None, run_gate=False, review=None)
        values.update(changes)
        return argparse.Namespace(**values)

    def create(self):
        with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}), \
                patch.object(agent.time, "monotonic", side_effect=[0, 31]):
            agent.run(self.args(resume=False, project_config=self.config))

    def edit(self, retries):
        self.target.write_text(json.dumps({"warehouse": "North", "retries": retries, "timeout": 12}) + "\n",
                               encoding="utf-8")

    def gate(self):
        return agent.run(self.args(run_gate=True))["gate"]

    def review(self, verdict, sha=None, **extra):
        path = self.root / "review.json"
        sha = sha or digest(self.target.read_bytes())
        path.write_text(json.dumps({"sha256": sha, "verdict": verdict, "reasons": "checked diff", **extra}),
                        encoding="utf-8")
        return agent.run(self.args(review=path))["review"]

    def saved(self):
        return json.loads(self.state.read_bytes())

    def test_requested_paths_cannot_expand_project_scope(self):
        (self.workspace / "example.py").write_text("pass\n", encoding="utf-8")
        (self.workspace / "other.json").write_text("{}\n", encoding="utf-8")
        self.config.write_text(self.config.read_text(encoding="utf-8").replace(
            'paths = ["inventory.json"]', 'paths = ["inventory.json"]\npatterns = ["*.py"]'), encoding="utf-8")
        for paths, accepted in [(["example.py"], True), (["other.json"], False), (["tests/test_inventory.py"], False)]:
            with self.subTest(paths=paths):
                state = self.root / "sessions" / f"requested-{len(list((self.root / 'sessions').iterdir()))}.json"
                args = self.args(resume=False, state=state, project_config=self.config, requested_write_path=paths)
                with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}), \
                        patch.object(agent.time, "monotonic", side_effect=[0, 31]):
                    if accepted:
                        agent.run(args)
                        saved = json.loads(state.read_bytes())
                        self.assertEqual(saved["write_paths"], paths)
                        self.assertFalse(saved.get("write_patterns"))
                    else:
                        with self.assertRaises(ValueError):
                            agent.run(args)

    def test_project_instructions_are_fixed_and_changes_stop_task(self):
        rules = self.root / "rules.md"
        rules.write_text("Use Japanese comments.\n", encoding="utf-8")
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write('\n[agent]\ninstructions_file = "rules.md"\n')
        new_state = self.root / "sessions" / "guidance.json"
        with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}), \
                patch.object(agent.time, "monotonic", side_effect=[0, 31]):
            agent.run(self.args(resume=False, state=new_state, project_config=self.config))
        state = json.loads(new_state.read_bytes())
        self.assertTrue(any("Use Japanese comments" in row["content"] for row in agent.messages(state)))
        rules.write_text("Changed.\n", encoding="utf-8")
        self.assertEqual(autogate.guard(agent.Files(self.workspace), state)["reason"], "instructions_changed")

    def test_named_check_does_not_record_a_gate_result(self):
        if self.saved()["project"]["autonomy"] == "manual":
            self.skipTest("Named checks require an automatic project")
        with self.config.open("a", encoding="utf-8") as stream:
            stream.write('\n[gate.checks.quick]\ncommand = ["{python}", "-c", "print(123)"]\n')
        new_state = self.root / "sessions" / "checks.json"
        with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}), \
                patch.object(agent.time, "monotonic", side_effect=[0, 31]):
            agent.run(self.args(resume=False, state=new_state, project_config=self.config))
        result = agent.run(self.args(state=new_state, named_check="quick"))["check"]
        self.assertEqual(result["status"], "passed")
        self.assertIn("123", result["output_tail"])
        state = json.loads(new_state.read_bytes())
        self.assertEqual(state["behavior"]["results"], [])
        self.assertEqual(state["named_checks"][0]["sha256"], result["sha256"])
        unknown = agent.run(self.args(state=new_state, named_check="missing"))["check"]
        self.assertEqual(unknown["status"], "unknown_check")

    def test_export_patch_preserves_exact_bytes_and_applies_to_baseline(self):
        old = b'\xef\xbb\xbf{"value": 1}\r\n'
        new = b'\xef\xbb\xbf{"value": 2}'
        self.target.write_bytes(old)
        state_file = self.root / "sessions" / "patch.json"
        with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}), \
                patch.object(agent.time, "monotonic", side_effect=[0, 31]):
            agent.run(self.args(resume=False, state=state_file, project_config=self.config))
        self.target.write_bytes(new)
        result = patch_export.export(self.workspace, state_file)
        self.assertEqual(result["status"], "exported")
        other = self.root / "apply"
        other.mkdir()
        (other / "inventory.json").write_bytes(old)
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        subprocess.run(["git", "apply", "--check", result["path"]], cwd=other, check=True, capture_output=True, env=env)
        subprocess.run(["git", "apply", result["path"]], cwd=other, check=True, capture_output=True, env=env)
        self.assertEqual((other / "inventory.json").read_bytes(), new)

    def test_staged_review(self):
        state = self.saved()
        state["flow"] = {"parent":"codex", "events":[]}
        state["plan"] = {"goal":"test retries"}
        self.state.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.gate()["stage"], "plan")
        sha = autogate.plan_hash(state)
        state["plan"]["next"]="A progress update"
        self.assertEqual(sha, autogate.plan_hash(state))
        state["plan"]["steps"]=[{"text":"new test"}]
        self.assertNotEqual(sha, autogate.plan_hash(state))
        self.assertEqual(self.review("reject", sha, stage="plan")["status"], "rejected")
        self.assertEqual(self.review("approve", sha, stage="plan")["status"], "approved")
        self.edit(6)
        self.assertEqual(self.gate()["stage"], "implementation")
        self.review("approve", stage="implementation")
        self.assertEqual(self.gate()["status"], "failed")
        self.edit(7)
        self.assertEqual(self.gate()["stage"], "implementation")
        self.review("approve", stage="implementation")
        self.assertEqual(self.gate()["status"], "passed")
        self.assertEqual(self.review("approve")["status"], "approved")
        self.assertTrue(agent.run(self.args(verify=True))["auto_gate_passed"])
        self.edit(8)
        self.assertFalse(agent.run(self.args(verify=True))["auto_gate_passed"])

    def test_pass_requires_harness_and_review(self):
        self.edit(7)
        result = self.gate()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(result["result"]["source"], "harness")
        self.assertEqual(result["result"]["passed"], 1)
        self.assertIn('"retries": 7', result["diff"])
        self.assertEqual(result["scope"]["out_of_scope"], [])
        verify = agent.run(self.args(verify=True))
        self.assertFalse(verify["auto_gate_passed"])
        self.assertEqual(self.review("approve", sha="0" * 64)["status"], "stale_review")
        self.assertEqual(self.review("approve")["status"], "approved")
        verify = agent.run(self.args(verify=True))
        self.assertTrue(verify["passed"])
        self.assertTrue(verify["auto_gate_passed"])
        self.assertFalse(verify["operator_accepted"])
        self.assertEqual(self.gate()["status"], "already_tested")
        self.edit(8)
        self.assertFalse(agent.run(self.args(verify=True))["auto_gate_passed"])

    def test_failing_gate_blocks_review(self):
        self.edit(6)
        result = self.gate()
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["result"]["failures"])
        self.assertEqual(self.review("approve")["status"], "gate_not_passed")

    def test_review_cannot_supply_results(self):
        self.edit(7)
        with self.assertRaisesRegex(ValueError, "Invalid review fields"):
            self.review("approve", passed=5)

    def test_reject_feeds_back_then_halts(self):
        self.edit(7)
        self.gate()
        rejected = self.review("reject")
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(self.saved()["reviewer_note"], "checked diff")
        state = self.saved()
        self.assertNotIn("Reviewer feedback", json.dumps(agent.messages(state)))
        agent.sync_gate_notes(state)  # the next run appends the feedback to the history
        self.assertEqual(agent.messages(state)[-1]["content"], agent.reviewer_feedback("checked diff"))
        self.assertEqual(self.review("reject")["status"], "halted")
        self.assertIn("halted", agent.run(self.args(run_gate=True)))

    def test_protected_change_halts(self):
        (self.workspace / "tests" / "test_inventory.py").write_text("import unittest\n", encoding="utf-8")
        self.edit(7)
        halted = agent.run(self.args(run_gate=True))["halted"]
        self.assertEqual(halted["reason"], "protected_changed")
        self.assertTrue(halted["notify_operator"])
        self.assertEqual(agent.run(self.args())["halted"]["reason"], "protected_changed")

    def test_new_protected_file_halts(self):
        (self.workspace / "tests" / "test_extra.py").write_text("x=1\n", encoding="utf-8")
        self.assertEqual(agent.run(self.args(run_gate=True))["halted"]["reason"], "protected_changed")

    def test_config_change_halts(self):
        self.config.write_text(self.config.read_text(encoding="utf-8").replace("max_runs = 3", "max_runs = 8"),
                               encoding="utf-8")
        self.assertEqual(agent.run(self.args(run_gate=True))["halted"]["reason"], "config_changed")

    def test_out_of_scope_change_halts(self):
        (self.workspace / "notes.txt").write_text("x", encoding="utf-8")
        self.assertEqual(agent.run(self.args(run_gate=True))["halted"]["reason"], "out_of_scope_change")

    def test_gate_budget(self):
        for retries in (4, 5, 6):
            self.edit(retries)
            self.assertEqual(self.gate()["status"], "failed")
        self.edit(7)
        self.assertEqual(self.gate()["reason"], "gate_budget_exhausted")

    def finalize_events(self):
        audit = self.state.with_suffix(".audit.jsonl")
        return [row for row in map(json.loads, audit.read_text(encoding="utf-8").splitlines())
                if row["name"] == "finalize_refused"]

    def test_finalize_needs_review(self):
        self.edit(7)
        self.gate()
        with patch.object(agent, "request") as network, patch.object(agent, "open_request") as inference:
            refused = agent.run(self.args(finalize=True))
        network.assert_not_called()
        inference.assert_not_called()
        self.assertEqual(refused["status"], "finalize_refused")
        gate, *criteria = refused["checks"]
        self.assertEqual((gate["check"], gate["passed"]), ("behavior_gate", False))
        self.assertIn("approving review", gate["error"])
        self.assertEqual([(row["check"], row["passed"]) for row in criteria], [("assert_json_value", True)] * 3)
        self.assertEqual(self.finalize_events()[0]["result"], refused)
        self.assertIsNone(self.saved()["final"])

    def test_finalize_refused_lists_failed_acceptance_then_succeeds(self):
        self.edit(7)
        self.gate()
        self.review("approve")
        state = self.saved()
        original = state["criteria"]
        state["criteria"] = original + [{"check": "assert_json_value", "arguments": {
            "path": "inventory.json", "key": "timeout", "expected_json": "13"}}]
        self.state.write_text(json.dumps(state), encoding="utf-8")
        with patch.object(agent, "request") as network:
            refused = agent.run(self.args(finalize=True))
        network.assert_not_called()
        self.assertEqual(refused["status"], "finalize_refused")
        self.assertEqual([row["passed"] for row in refused["checks"]], [True, True, True, True, False])
        # Once every precondition holds, the same finalize runs and Qwen can finish.
        state = self.saved()
        state["criteria"] = original
        self.state.write_text(json.dumps(state), encoding="utf-8")
        finish = {"id": "f1", "type": "function", "function": {"name": "finish_task",
                                                                 "arguments": json.dumps({"summary": "retries 7"})}}
        body = {"choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None, "tool_calls": [finish]}}]}
        props = {"default_generation_settings": {"n_ctx": 16384}, "model_alias": "fake"}
        with patch.object(agent, "request", return_value=props), \
                patch.object(agent, "count_tokens", return_value=1200), \
                patch.object(agent, "open_request",
                             return_value=contextlib.nullcontext(io.BytesIO(json.dumps(body).encode()))):
            done = agent.run(self.args(finalize=True, steps=2))
        self.assertEqual(done["final"], "retries 7")
        self.assertNotIn("status", done)
        self.assertEqual(len(self.finalize_events()), 1)


class McpToolTests(unittest.TestCase):
    """Drive run_gate and submit_review through stdio MCP without a model (the engine URL is closed)."""

    def test_stdio_gate_and_review(self):
        import sys
        import anyio
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        with tempfile.TemporaryDirectory() as scratch:
            root = create_demo(Path(scratch) / "demo", "http://127.0.0.1:9", None)
            workspace = root / "workspace"
            (workspace / "tests").mkdir()
            (workspace / "tests" / "test_inventory.py").write_text(TEST_SOURCE, encoding="utf-8")
            (root / "qwen-project.toml").write_text(
                CONFIG.format(autonomy="auto-until-pr", max_runs=3, max_rejects=1), encoding="utf-8")
            env = json.loads((root / ".mcp.json").read_bytes())["mcpServers"]["qwen_local"]["env"]
            env.pop("QWEN_AGENT_WRITE_PATHS")
            env.pop("QWEN_AGENT_BEHAVIOR_PATHS")
            env["QWEN_PROJECT_CONFIG"] = str(root / "qwen-project.toml")
            server = StdioServerParameters(command=sys.executable,
                                           args=["-X", "utf8", "-m", "qwen_local_harness.mcp_workspace"], env=env)

            async def exercise():
                async with stdio_client(server) as (read, write):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        names = {tool.name for tool in (await client.list_tools()).tools}
                        self.assertTrue({"run_gate", "submit_review"} <= names)

                        async def call(name, arguments):
                            return (await client.call_tool(name, arguments)).structuredContent
                        started = await call("run_workspace_task", {"task": "edit", "steps": 1})
                        self.assertEqual(started["status"], "worker_error")
                        task_id = started["task_id"]
                        (workspace / "inventory.json").write_text(
                            '{"warehouse": "North", "retries": 7, "timeout": 12}\n', encoding="utf-8")
                        gate = (await call("run_gate", {"task_id": task_id}))["gate"]
                        self.assertEqual(gate["status"], "passed", gate)
                        # Before the review, finalize is refused as an answer, not as a failed job.
                        refused = await call("resume_workspace_task", {"task_id": task_id, "finalize": True,
                                                                       "steps": 2, "wait_seconds": 60})
                        self.assertEqual(refused["status"], "finalize_refused", refused)
                        self.assertEqual(refused["job_status"], "finished")
                        self.assertEqual(refused["task_status"], "paused")
                        self.assertFalse(refused["checks"][0]["passed"])
                        self.assertTrue(all(row["passed"] for row in refused["checks"][1:]))
                        review = (await call("submit_review", {
                            "task_id": task_id, "sha256": gate["result"]["sha256"], "verdict": "approve",
                            "reasons": "diff matches", "scope_checked": ["inventory.json"]}))["review"]
                        self.assertEqual(review["status"], "approved")
                        status = await call("workspace_task_status", {"task_id": task_id})
                        self.assertEqual(status["autonomy"], "auto-until-pr")
                        self.assertEqual(status["reviews"][-1]["verdict"], "approve")
            anyio.run(exercise)


class ManualCompatibilityTests(AutoGateTests):
    def setUp(self):
        super().setUp(autonomy="manual")

    def test_manual_disables_automatic_tools(self):
        self.edit(7)
        self.assertEqual(self.gate()["status"], "disabled_in_manual_mode")
        self.assertEqual(self.review("approve")["status"], "disabled_in_manual_mode")
        self.assertEqual(self.saved()["write_paths"], ["inventory.json"])

    # The automatic-mode scenarios do not apply to manual mode.
    test_staged_review = None
    test_pass_requires_harness_and_review = test_failing_gate_blocks_review = None
    test_reject_feeds_back_then_halts = test_gate_budget = test_finalize_needs_review = None
    test_finalize_refused_lists_failed_acceptance_then_succeeds = None
    test_review_cannot_supply_results = None


class ParserAndConfigTests(unittest.TestCase):
    def test_unittest_parser(self):
        output = "FAIL: test_a (t.T.test_a)\nERROR: test_b (t.T.test_b)\nRan 5 tests in 0.1s\n\nFAILED (failures=1, errors=1)\n"
        self.assertEqual(autogate.parse("unittest", output, 1, False),
                         (3, 2, ["FAIL: test_a (t.T.test_a)", "ERROR: test_b (t.T.test_b)"]))
        self.assertEqual(autogate.parse("unittest", "Ran 2 tests in 0s\n\nOK\n", 0, False), (2, 0, []))

    def test_pytest_parser(self):
        output = "FAILED tests/test_x.py::test_a - assert\n==== 1 failed, 4 passed in 0.2s ====\n"
        self.assertEqual(autogate.parse("pytest", output, 1, False), (4, 1, ["tests/test_x.py::test_a"]))

    def test_exit_code_and_timeout(self):
        self.assertEqual(autogate.parse("exit_code", "", 0, False), (1, 0, []))
        self.assertEqual(autogate.parse("exit_code", "", 3, False), (0, 1, ["exit code 3"]))
        self.assertEqual(autogate.parse("unittest", "Ran 1 tests in 0s\n\nOK\n", 0, True)[1], 1)
        self.assertEqual(autogate.parse("unittest", "", 5, False)[1], 1)

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "ws").mkdir()
            config = root / "p.toml"
            config.write_text('autonomy="auto-until-pr"\n[write]\npaths=["tests/a.py"]\n'
                              '[gate]\ncommand=["x"]\nprotected=["tests/**"]\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cannot be protected"):
                project.load(config, root / "ws")
            inside = root / "ws" / "p.toml"
            inside.write_text('[write]\npaths=["a.py"]\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "outside"):
                project.load(inside, root / "ws")
            config.write_text('autonomy="auto-until-pr"\n[write]\npaths=["a.py"]\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "gate.command"):
                project.load(config, root / "ws")


if __name__ == "__main__":
    unittest.main()
