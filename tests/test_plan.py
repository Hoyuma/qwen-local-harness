"""The plan type update_plan, which replaces save_progress. Nothing here uses a model."""
import json
import unittest
from unittest.mock import patch

from qwen_local_harness import agent
from test_progress import read
from test_replies import ReplyHarness

PLAN = {"goal": "qty +1 in data/item01-04.json",
        "steps": [{"text": "edit data/item01.json", "status": "done"},
                  {"text": "edit data/item02.json", "status": "doing"},
                  {"text": "edit data/item03.json and item04", "status": "todo"}],
        "next": "read data/item02.json"}


def plan(**changes):
    return {**json.loads(json.dumps(PLAN)), **changes}


class PlanValidationTests(unittest.TestCase):
    def dispatch(self, arguments, state=None):
        state = {} if state is None else state
        return agent.dispatch("update_plan", arguments, None, None, state), state

    def test_a_full_plan_is_kept(self):
        full = plan(assumptions=[{"text": "files are JSON", "verified": True}], evidence=["read item01: qty 1"])
        result, state = self.dispatch(full)
        sha = result.pop("plan_sha256")
        self.assertEqual(result, {"accepted": True, "plan_updates": 1, "steps_left": 2,
                                  "status": "done 1; doing 2; todo 3",
                                  "steps": ["1 edit data/item01.json", "2 edit data/item02.json",
                                            "3 edit data/item03.json and item04"]})
        self.assertEqual(sha, agent.digest(json.dumps(full, sort_keys=True).encode()))
        self.assertEqual(state["plan"], full)
        # goal and steps together replace the whole plan, as before.
        self.assertEqual(self.dispatch(PLAN, state)[0]["plan_updates"], 2)
        self.assertNotIn("assumptions", state["plan"])

    def test_partial_updates_merge_into_the_plan(self):
        _, state = self.dispatch(plan(evidence=["read item01: qty 1"]))
        result, _ = self.dispatch({"next": "edit data/item03.json",
                                   "step_status": [{"step": 2, "status": "done"}, {"step": 3, "status": "doing"}]}, state)
        self.assertEqual(result["status"], "done 1-2; doing 3")
        self.assertEqual(result["steps_left"], 1)
        self.assertNotIn("steps", result)  # the numbered steps are shown only when steps are sent
        self.assertEqual([s["status"] for s in state["plan"]["steps"]], ["done", "done", "doing"])
        self.assertEqual(state["plan"]["next"], "edit data/item03.json")
        self.assertEqual(state["plan"]["evidence"], ["read item01: qty 1"])  # kept when not sent
        self.dispatch({"next": "check", "evidence": ["item02 qty 3"],
                       "assumptions": [{"text": "qty is an integer", "verified": True}]}, state)
        self.assertEqual(state["plan"]["evidence"], ["item02 qty 3"])
        self.assertEqual(state["plan"]["goal"], PLAN["goal"])
        self.dispatch({"next": "redo", "steps": [{"text": "redo all", "status": "doing"}]}, state)
        self.assertEqual(state["plan"]["steps"], [{"text": "redo all", "status": "doing"}])
        self.assertEqual(state["plan"]["goal"], PLAN["goal"])
        self.assertEqual(state["plan_updates"], 4)

    def test_first_plan_without_goal_takes_the_task_line(self):
        state = {"objective": "\n  Add 1 to qty in data/item01-04.json.\nKeep other keys.\n"}
        result, state = self.dispatch({"next": "read item01", "steps": PLAN["steps"]}, state)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["goal_from_task"], "Add 1 to qty in data/item01-04.json.")
        self.assertEqual(state["plan"]["goal"], "Add 1 to qty in data/item01-04.json.")
        # Later updates without goal keep it, and do not report goal_from_task.
        result, state = self.dispatch({"next": "edit item01", "step_status": [{"step": 2, "status": "done"}]}, state)
        self.assertNotIn("goal_from_task", result)
        self.assertEqual(state["plan"]["goal"], "Add 1 to qty in data/item01-04.json.")
        self.assertEqual(agent.goal_from("x" * 400), "x" * 297 + "...")
        self.assertIn("First send goal and steps", agent.TOOLS["update_plan"][0])

    def test_partial_update_errors(self):
        with self.assertRaisesRegex(ValueError, "The first plan needs steps"):
            self.dispatch({"next": "x", "step_status": [{"step": 1, "status": "done"}]})
        with self.assertRaisesRegex(ValueError, "The first plan needs steps"):  # no task to take goal from
            self.dispatch({"next": "x", "steps": PLAN["steps"]})
        _, state = self.dispatch(PLAN)
        with self.assertRaisesRegex(ValueError, "No step 4; the steps are: 1 edit data/item01.json / 2 "):
            self.dispatch({"next": "x", "step_status": [{"step": 4, "status": "done"}]}, state)
        with self.assertRaisesRegex(ValueError, "not both"):
            self.dispatch({"next": "x", "steps": PLAN["steps"], "step_status": [{"step": 1, "status": "done"}]}, state)
        with self.assertRaisesRegex(ValueError, "within 1600"):
            self.dispatch({"next": "x", "evidence": ["e" * 300] * 6}, state)
        with self.assertRaisesRegex(ValueError, "argument"):
            self.dispatch({"next": "x", "step_status": [{"step": "2", "status": "done"}]}, state)
        self.assertEqual(state["plan"], PLAN)  # refused updates change nothing

    def test_review_after_a_serious_signal_needs_more_than_next(self):
        _, state = self.dispatch(PLAN)
        state["plan_required"] = {"signals": ["test_failed"], "since_step": 3}
        with self.assertRaisesRegex(ValueError, r"plan review \(a test failed\): change more than next, e\.g\. step_status"):
            self.dispatch({"next": "try again"}, state)
        with self.assertRaisesRegex(ValueError, "change more than next"):
            self.dispatch(plan(next="try again"), state)  # the same plan sent whole is no review either
        self.dispatch({"next": "read the failure", "evidence": ["test_x failed: qty 2 != 3"]}, state)
        self.assertEqual(state["plan"]["evidence"], ["test_x failed: qty 2 != 3"])
        # Benign signals (compaction, the deliberate start) accept next alone.
        state["plan_required"] = {"signals": ["compaction"], "since_step": 9}
        self.dispatch({"next": "continue"}, state)
        self.assertEqual(state["plan"]["next"], "continue")

    def test_qwen_sees_no_plan_hash(self):
        result, _ = self.dispatch(PLAN)
        self.assertIn("plan_sha256", result)
        self.assertNotIn("plan_sha256", agent.qwen_result("update_plan", result))
        self.assertEqual(agent.qwen_result("update_plan", result)["status"], "done 1; doing 2; todo 3")

    def test_malformed_plans_are_refused(self):
        cases = {
            "missing next": {key: value for key, value in PLAN.items() if key != "next"},
            "bad status": plan(steps=[{"text": "x", "status": "started"}]),
            "no steps": plan(steps=[]),
            "13 steps": plan(steps=[{"text": "x", "status": "todo"}] * 13),
            "extra key": plan(steps=[{"text": "x", "status": "todo", "owner": "q"}]),
            "verified not bool": plan(assumptions=[{"text": "x", "verified": "yes"}]),
            "evidence not strings": plan(evidence=[{"text": "x"}]),
            "unknown field": plan(note="x"),
        }
        for label, arguments in cases.items():
            with self.subTest(label), self.assertRaisesRegex(ValueError, "argument"):
                self.dispatch(arguments)

    def test_limits_on_text(self):
        for arguments, message in ((plan(goal="g" * 301), "goal within 300"),
                                   (plan(next="   "), "must not be empty"),
                                   (plan(steps=[{"text": "s" * 150, "status": "todo"}] * 12), "within 1600")):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.dispatch(arguments)

    def test_save_progress_is_gone_and_the_schema_lists_update_plan(self):
        tools = {tool["function"]["name"]: tool["function"]["parameters"] for tool in agent.schema(False, False)}
        self.assertNotIn("save_progress", tools)
        self.assertEqual(tools["update_plan"]["required"], ["next"])
        self.assertEqual(sorted(tools["update_plan"]["properties"]),
                         ["assumptions", "evidence", "goal", "next", "step_status", "steps"])
        self.assertIn("send next plus only what changed", agent.TOOLS["update_plan"][0])
        self.assertEqual(tools["update_plan"]["properties"]["steps"]["items"]["properties"]["status"]["enum"],
                         ["todo", "doing", "done"])
        self.assertIn("update_plan", agent.INSTRUCTIONS)
        self.assertNotIn("save_progress", agent.INSTRUCTIONS)
        with self.assertRaisesRegex(ValueError, "Unknown tool"):
            agent.dispatch("save_progress", {"note": "x"}, None, None, {})


class PlanSnapshotTests(unittest.TestCase):
    def snapshot(self, state):
        with patch.object(agent, "text_tokens", return_value=10):
            return agent.build_snapshot(state)

    def test_snapshot_carries_the_plan_and_an_old_note(self):
        state = {"write_paths": [], "plan": plan(assumptions=[{"text": "qty is 1", "verified": False}],
                                                   evidence=["item01 qty 1"])}
        self.assertIn("Current plan (from update_plan):\nGoal: qty +1 in data/item01-04.json\n"
                      "Steps: 1 [done] edit data/item01.json / 2 [doing] edit data/item02.json / "
                      "3 [todo] edit data/item03.json and item04\nNext: read data/item02.json\n"
                      "Assumptions: [unverified] qty is 1\nEvidence: item01 qty 1", self.snapshot(state))
        state["note"] = "next: f070"
        text = self.snapshot(state)
        self.assertIn("Saved progress note: next: f070", text)
        self.assertLess(text.index("Saved progress note"), text.index("Current plan"))


class PlanLoopTests(ReplyHarness):
    def test_plan_survives_compaction_and_is_not_progress(self):
        turns = [read(1), ("update_plan", PLAN)] + [read(1, start) for start in range(2, 5)]
        self.start(turns, steps=len(turns))
        state = self.saved()
        self.assertEqual(state["plan"], PLAN)
        self.assertEqual(state["no_progress"]["steps"], 4)  # the plan and three rereads made no progress
        with patch.object(agent, "count_tokens", side_effect=[5000, 100]), patch.object(agent, "text_tokens", return_value=10):
            agent.compact(state, [])
        self.assertIn("Next: read data/item02.json", state["snapshot"])

    def test_partial_update_in_the_loop_keeps_the_prefix_and_the_snapshot_numbers(self):
        partial = ("update_plan", {"next": "edit data/item03.json",
                                   "step_status": [{"step": 2, "status": "done"}, {"step": 3, "status": "doing"}]})
        self.start([read(1), ("update_plan", PLAN), read(2), partial, read(3)], steps=5)
        sent = self.script.sent
        for previous, current in zip(sent, sent[1:]):
            self.assertEqual(current[:len(previous)], previous)
        state = self.saved()
        self.assertEqual([s["status"] for s in state["plan"]["steps"]], ["done", "done", "doing"])
        shown = json.loads(state["history"][-3]["content"])
        self.assertEqual(shown, {"accepted": True, "plan_updates": 2, "steps_left": 1, "status": "done 1-2; doing 3"})
        audited = self.events("update_plan")[-1]
        self.assertEqual(audited["arguments"], partial[1])
        self.assertEqual(audited["result"]["plan_sha256"],
                         agent.digest(json.dumps(state["plan"], sort_keys=True).encode()))
        with patch.object(agent, "count_tokens", side_effect=[5000, 100]), patch.object(agent, "text_tokens", return_value=10):
            agent.compact(state, [])
        self.assertIn("Steps: 1 [done] edit data/item01.json / 2 [done] edit data/item02.json / "
                      "3 [doing] edit data/item03.json and item04", state["snapshot"])


if __name__ == "__main__":
    unittest.main()
