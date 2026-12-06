"""run_tests (T1): Qwen runs the operator's fixed tests itself, for information only.

The tests run the real unittest command of the auto-gate fixture; nothing here uses a model."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import agent, autogate, project, tiers
from qwen_local_harness.workspace import Files
from test_autogate import CONFIG, AutoGateTests


class SelfTestBase(unittest.TestCase):
    setUp = AutoGateTests.setUp
    args = AutoGateTests.args
    create = AutoGateTests.create
    edit = AutoGateTests.edit
    gate = AutoGateTests.gate
    saved = AutoGateTests.saved

    def run_tests(self, state=None, **arguments):
        state = self.saved() if state is None else state
        result = agent.dispatch("run_tests", arguments, Files(self.workspace), None, state, self.state)
        return result, state


class SelfTestTests(SelfTestBase):
    def test_result_is_informational_and_does_not_touch_the_gate(self):
        result, state = self.run_tests()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failed"], 1)
        self.assertTrue(any("test_values" in item for item in result["failures"]))
        self.assertIn("does not count for the gate", result["note"])
        self.assertEqual(result["runs_left"], project.SELF_TEST_RUNS - 1)
        self.assertIn("AssertionError", result["output_tail"])
        self.assertEqual(state["behavior"]["results"], [])
        self.assertIsNone(state["behavior"]["pending"])
        self.assertEqual(state["self_test_count"], 1)
        entry = state["self_tests"][0]
        self.assertEqual((entry["run"], entry["selector"], entry["status"]), (1, None, "failed"))
        self.assertTrue(Path(entry["log_path"]).is_file())
        self.assertEqual(Path(entry["log_path"]).name, "self-test-1.log")
        self.assertNotIn("halted", state)

    def test_selector_narrows_to_one_protected_test(self):
        self.edit(7)
        result, state = self.run_tests(selector="test_inventory.Inventory.test_values")
        self.assertEqual((result["status"], result["passed"], result["failed"]), ("passed", 1, 0))
        self.assertEqual(state["self_tests"][0]["selector"], "test_inventory.Inventory.test_values")
        # Another test name in the same file is not run.
        self.assertEqual(self.run_tests(state, selector="test_inventory.Inventory.test_other")[0]["status"], "failed")

    def test_selectors_outside_the_protected_tests_or_malformed_are_refused(self):
        state = self.saved()
        for selector in ("os.path", "test_inventory; echo", "tests/test_inventory.py::test_values", "-v", "a" * 201):
            with self.subTest(selector=selector), self.assertRaises(ValueError):
                self.run_tests(state, selector=selector)
        self.assertNotIn("self_test_count", state)

    def test_runs_stop_at_the_limit_without_running(self):
        state = self.saved()
        state["project"]["limits"]["self_test_runs"] = 1
        self.assertEqual(self.run_tests(state)[0]["status"], "failed")
        self.edit(8)  # changed files: not the earlier result, so the limit applies
        with patch.object(autogate, "_execute", side_effect=AssertionError("ran")):
            result, _ = self.run_tests(state)
        self.assertEqual(result["status"], "self_test_budget_exhausted")
        self.assertEqual(result["limit"], 1)

    def test_protected_change_halts_like_the_gate(self):
        (self.workspace / "tests" / "test_inventory.py").write_text("import unittest\n", encoding="utf-8")
        result, state = self.run_tests()
        self.assertEqual(result["status"], "halted")
        self.assertEqual(state["halted"]["reason"], "protected_changed")
        self.assertEqual(state["pause_reason"], "halted")

    def test_stop_request_records_nothing(self):
        stopped = {"exit_code": 1, "timed_out": False, "stopped": True, "output": "", "duration_ms": 5}
        with patch.object(autogate, "_execute", return_value=stopped):
            result, state = self.run_tests()
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(state["pause_reason"], "stopped_by_request")
        self.assertNotIn("self_tests", state)

    def test_gate_still_runs_with_its_own_budget_afterwards(self):
        self.edit(7)
        result, state = self.run_tests()
        self.assertEqual(result["status"], "passed")
        self.state.write_text(json.dumps(state), encoding="utf-8")
        gate = self.gate()
        self.assertEqual(gate["status"], "passed")
        saved = self.saved()
        self.assertEqual(len(saved["behavior"]["results"]), 1)
        self.assertEqual(saved["self_test_count"], 1)


class SlowTestTests(SelfTestBase):
    TIMED_OUT = {"exit_code": None, "timed_out": True, "stopped": False, "output": "", "duration_ms": 120000}

    def test_timeout_is_not_a_failure_and_does_not_use_a_run(self):
        with patch.object(autogate, "_execute", return_value=self.TIMED_OUT) as execute:
            result, state = self.run_tests()
        self.assertEqual(execute.call_args.args[2], 60)  # the fixture's gate allows 60 s
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(result["runs_left"], project.SELF_TEST_RUNS)
        self.assertIn("pass a selector", result["note"])
        self.assertNotIn("self_test_count", state)
        self.assertEqual(state["self_tests"][-1]["status"], "timed_out")
        # No test_failed signal: tiers only reacts to status "failed".
        tiers.after_step(state, "run_tests", {}, result)
        self.assertNotIn("test_failed", json.dumps(state))
        failed = dict(result, status="failed")
        tiers.after_step(state, "run_tests", {}, failed)  # the same call with a failure does signal
        self.assertIn("test_failed", json.dumps(state))
        # A timed-out run is not reused as a cached result.
        with patch.object(autogate, "_execute", return_value=self.TIMED_OUT) as execute:
            self.run_tests(state)
        execute.assert_called_once()

    def test_default_limit_is_120_seconds_under_a_longer_gate(self):
        self.config.write_text(CONFIG.format(autonomy="auto-until-pr", max_runs=3, max_rejects=1)
                               .replace("timeout_seconds = 60", "timeout_seconds = 400"), encoding="utf-8")
        self.assertEqual(project.load(self.config, self.workspace)["limits"]["self_test_timeout_seconds"], 120)
        self.config.write_text(CONFIG.format(autonomy="auto-until-pr", max_runs=3, max_rejects=1)
                               .replace("timeout_seconds = 60", "timeout_seconds = 400")
                               + "[limits]\nself_test_timeout_seconds = 300\n", encoding="utf-8")
        self.assertEqual(project.load(self.config, self.workspace)["limits"]["self_test_timeout_seconds"], 300)
        # A checkpoint without the limit falls back to 120 too, capped by the gate (60 s here).
        self.config.write_text(CONFIG.format(autonomy="auto-until-pr", max_runs=3, max_rejects=1), encoding="utf-8")
        state = self.saved()
        del state["project"]["limits"]["self_test_timeout_seconds"]
        with patch.object(autogate, "_execute", return_value=self.TIMED_OUT) as execute:
            self.run_tests(state)
        self.assertEqual(execute.call_args.args[2], 60)

    def test_full_run_on_already_tested_files_returns_the_earlier_result(self):
        self.edit(7)
        first, state = self.run_tests()
        self.assertEqual(first["status"], "passed")
        with patch.object(autogate, "_execute", side_effect=AssertionError("ran")):
            again, state = self.run_tests(state)
        self.assertEqual((again["status"], again["cached"], again["run"]), ("passed", True, 1))
        self.assertIn("already tested", again["note"])
        self.assertEqual(state["self_test_count"], 1)
        # A selector, or changed files, run again.
        self.assertNotIn("cached", self.run_tests(state, selector="test_inventory.Inventory.test_values")[0])
        self.edit(8)
        changed, state = self.run_tests(state)
        self.assertNotIn("cached", changed)
        self.assertEqual(changed["status"], "failed")
        self.assertEqual(state["self_test_count"], 3)

    def test_description_points_full_runs_to_request_behavior(self):
        text = agent.TOOLS["run_tests"][0]
        self.assertIn("Without a selector it runs the same tests as the gate", text)
        self.assertIn("call request_behavior instead", text)


class SelfTestListingTests(SelfTestBase):
    def tools(self, state):
        return [tool["function"]["name"] for tool in agent.schema(False, False, True, agent.self_test_enabled(state))]

    def test_listed_in_automatic_mode_only_and_not_when_disabled(self):
        state = self.saved()
        self.assertIn("run_tests", self.tools(state))
        state["project"]["limits"]["self_test_runs"] = 0
        self.assertNotIn("run_tests", self.tools(state))
        with self.assertRaisesRegex(ValueError, "not enabled"):
            self.run_tests(state)
        state["project"]["limits"]["self_test_runs"] = 6
        state["project"]["autonomy"] = "manual"
        self.assertNotIn("run_tests", self.tools(state))

    def test_settings_default_and_timeout_cap(self):
        settings = project.load(self.config, self.workspace)
        self.assertEqual(settings["limits"]["self_test_runs"], 6)
        self.assertEqual(settings["limits"]["self_test_timeout_seconds"], 60)
        self.config.write_text(CONFIG.format(autonomy="auto-until-pr", max_runs=3, max_rejects=1)
                               + "[limits]\nself_test_runs = 0\nself_test_timeout_seconds = 900\n", encoding="utf-8")
        settings = project.load(self.config, self.workspace)
        self.assertEqual(settings["limits"]["self_test_runs"], 0)
        self.assertEqual(settings["limits"]["self_test_timeout_seconds"], 60)

    def test_checkpoint_without_the_new_limits_uses_the_default(self):
        state = self.saved()
        del state["project"]["limits"]["self_test_runs"]
        del state["project"]["limits"]["self_test_timeout_seconds"]
        self.assertTrue(agent.self_test_enabled(state))
        self.assertEqual(self.run_tests(state)[0]["runs_left"], project.SELF_TEST_RUNS - 1)


class SelectorTests(unittest.TestCase):
    PROTECTED = {"tests/test_inventory.py": "x", "tests/pkg/test_deep.py": "y"}

    def test_unittest_selector_keeps_discovery_and_adds_k(self):
        argv = ["py", "-I", "-m", "unittest", "discover", "-s", "tests"]
        command, env = autogate.self_test_command(argv, "unittest", "pkg.test_deep.Case", self.PROTECTED)
        self.assertEqual(command, argv + ["-k", "pkg.test_deep.Case"])
        self.assertEqual(env, {})
        self.assertEqual(autogate.self_test_command(argv, "unittest", None, self.PROTECTED), (argv, {}))

    def test_pytest_node_id_is_appended(self):
        argv = ["py", "-m", "pytest", "-q"]
        command, env = autogate.self_test_command(argv, "pytest", "tests/test_inventory.py::test_values",
                                                  self.PROTECTED)
        self.assertEqual(command, argv + ["tests/test_inventory.py::test_values"])
        with self.assertRaises(ValueError):
            autogate.self_test_command(argv, "pytest", "src/app.py::x", self.PROTECTED)

    def test_exit_code_commands_take_no_selector(self):
        with self.assertRaisesRegex(ValueError, "does not take a selector"):
            autogate.self_test_command(["py", "check.py"], "exit_code", "x", self.PROTECTED)


if __name__ == "__main__":
    unittest.main()
