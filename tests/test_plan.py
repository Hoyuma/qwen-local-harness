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
        self.assertEqual(result, {"accepted": True, "plan_updates": 1, "steps_left": 2})
        self.assertEqual(state["plan"], full)
        self.assertEqual(self.dispatch(PLAN, state)[0]["plan_updates"], 2)
        self.assertNotIn("assumptions", state["plan"])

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
        self.assertEqual(tools["update_plan"]["required"], ["goal", "steps", "next"])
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
        state = {"write_paths": [], "plan": PLAN}
        self.assertIn("Current plan (from update_plan): " + json.dumps(PLAN), self.snapshot(state))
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
        self.assertIn('"next": "read data/item02.json"', state["snapshot"])


if __name__ == "__main__":
    unittest.main()
