"""Light and deliberate tiers, review signals, the forced plan review and needs_guidance.

Qwen is replaced by scripted replies; nothing here uses a model."""
import json
import tempfile
import unittest
from pathlib import Path

from qwen_local_harness import agent, project, tiers
from qwen_local_harness.workspace import Files
from test_progress import CONFIG, WRITABLE, edit, read
from test_replies import CUT, ReplyHarness

PLAN = ("update_plan", {"goal": "qty +1", "steps": [{"text": "edit item01", "status": "doing"}],
                        "next": "edit data/item01.json"})
GUESS = ("update_plan", {"goal": "qty +1", "steps": [{"text": "edit item01", "status": "doing"}],
                         "next": "edit data/item01.json",
                         "assumptions": [{"text": "qty is 1", "verified": False}]})
NOTICE = "Review your plan before continuing"


class TierHarness(ReplyHarness):
    def config(self, paths=WRITABLE, mode="auto", extra=""):
        path = self.root / "qwen-project.toml"
        path.write_text(CONFIG.format(autonomy="auto-until-pr", paths=json.dumps(paths), extra=extra, mode=mode),
                        encoding="utf-8")
        return ["--project-config", str(path)]

    def notices(self):
        return [m["content"] for m in self.saved()["history"] if m["role"] == "user" and NOTICE in m["content"]]

    def results(self, name):
        return [row["result"] for row in self.events(name)]

    def assert_prefixes_extend(self):
        sent = self.script.sent
        for previous, current in zip(sent, sent[1:]):
            self.assertEqual(current[:len(previous)], previous)
        tools = [payload["tools"] for payload in self.script.payloads]
        self.assertTrue(all(item == tools[0] for item in tools))


class InitialTierTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        for name in ("a.json", "b.json", "c.json"):
            (root / name).write_text("{}\n")
        self.files = Files(root)

    def test_rules(self):
        cases = [(["a.json"], "auto", ("light", "default")),
                 (["a.json", "b.json"], "auto", ("light", "default")),
                 (["a.json", "b.json", "c.json"], "auto", ("deliberate", "write_paths")),
                 (["a.json", "new.json"], "auto", ("deliberate", "file_to_create")),
                 (["a.json", "b.json", "c.json"], "light", ("light", "operator")),
                 (["a.json"], "deliberate", ("deliberate", "operator")),
                 ([], "auto", ("light", "default"))]
        for paths, mode, expected in cases:
            with self.subTest(paths=paths, mode=mode):
                self.assertEqual(tiers.initial_tier({"write_paths": paths}, self.files, mode), expected)

    def test_project_setting(self):
        root = Path(self.files.root)
        config = root.parent / (root.name + "-project.toml")
        self.addCleanup(config.unlink, missing_ok=True)
        base = 'autonomy = "manual"\n[write]\npaths = ["a.json"]\n'
        config.write_text(base, encoding="utf-8")
        self.assertEqual(project.load(config, root)["agent"], {"mode": "auto", "think_steps": 0})
        config.write_text(base + '[agent]\nmode = "deliberate"\n', encoding="utf-8")
        self.assertEqual(project.load(config, root)["agent"], {"mode": "deliberate", "think_steps": 0})
        for bad in ('[agent]\nmode = "deep"\n', '[agent]\nthink = 1\n'):
            config.write_text(base + bad, encoding="utf-8")
            with self.subTest(bad), self.assertRaises(ValueError):
                project.load(config, root)


class DeliberateStartTests(TierHarness):
    def test_first_call_must_be_a_plan_and_refusals_are_not_errors_that_repeat(self):
        turns = [read(1), read(1), read(1), PLAN, read(1), edit(1, 1, 2)]
        result = self.start(turns, steps=len(turns), setup=self.config())
        self.assertNotIn("halted", result)
        state = self.saved()
        self.assertEqual(state["tier"], "deliberate")
        self.assertEqual(self.results("tier_change")[0], {"from": None, "to": "deliberate", "rule": "write_paths",
                                                          "step": 0})
        self.assertEqual(len(self.notices()), 1)
        refused = [r["result"] for r in self.events("read_file")][:3]
        self.assertTrue(all(r == {"error": "Call update_plan first: the harness asked for a plan review."}
                            for r in refused))
        self.assertEqual(self.events("read_file")[3]["result"]["path"], "data/item01.json")
        self.assertNotIn("plan_required", state)
        self.assertNotIn("pause_reason", {k: v for k, v in state.items() if v == "repeated_identical_tool_result"})
        self.assertEqual(state["plan_reviews"], 1)
        self.assertEqual(json.loads((self.workspace / "data" / "item01.json").read_text())["qty"], 2)
        # The notice is the first message after the fixed initial messages; nothing near the top moved.
        first = self.script.sent[0]
        self.assertIn(NOTICE, first[-1]["content"])
        self.assert_prefixes_extend()

    def test_light_task_is_not_asked_for_a_plan(self):
        self.start([read(1), edit(1, 1, 2)], steps=2, setup=self.config(paths=WRITABLE[:1]))
        state = self.saved()
        self.assertEqual(state["tier"], "light")
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.results("tier_change"), [{"from": None, "to": "light", "rule": "default", "step": 0}])


class SignalTests(TierHarness):
    def test_rejected_reply_raises_a_light_task(self):
        self.start([read(1), CUT, read(2), PLAN, read(2)], steps=5, setup=self.config(paths=WRITABLE[:2]))
        state = self.saved()
        self.assertEqual(state["tier"], "deliberate")
        change = self.results("tier_change")[-1]
        self.assertEqual((change["from"], change["to"], change["signals"]), ("light", "deliberate", ["rejected_reply"]))
        self.assertEqual(self.events("read_file")[1]["result"]["error"][:22], "Call update_plan first")
        self.assertEqual(self.events("read_file")[2]["result"]["path"], "data/item02.json")
        self.assert_prefixes_extend()

    def test_fixed_light_task_ignores_signals(self):
        self.start([read(1), CUT, read(2)], steps=3, setup=self.config(paths=WRITABLE[:2], mode="light"))
        self.assertEqual(self.saved()["tier"], "light")
        self.assertEqual(self.notices(), [])

    def test_unverified_assumption_before_a_write_raises_a_light_task(self):
        self.start([read(1), GUESS, edit(1, 1, 2), read(2)], steps=4, setup=self.config(paths=WRITABLE[:1]))
        state = self.saved()
        self.assertEqual(state["tier"], "deliberate")
        self.assertEqual(self.results("tier_change")[-1]["signals"], ["unverified_assumption"])

    def test_rework_by_reverting_a_file(self):
        turns = [PLAN, read(1), edit(1, 1, 2), edit(1, 2, 1), read(2)]
        self.start(turns, steps=len(turns), setup=self.config(mode="deliberate"))
        review = self.results("plan_review_required")
        self.assertEqual(review[-1]["signals"], ["rework"])
        self.assertEqual(self.saved()["review_counts"], {"rework": 1})

    def test_needs_guidance_after_two_reviews_of_the_same_signal(self):
        turns = [PLAN, CUT, PLAN, read(1), CUT, PLAN, read(2), CUT, read(3)]
        result = self.start(turns, steps=len(turns), setup=self.config(mode="deliberate"))
        halted = result["halted"]
        self.assertEqual((halted["reason"], halted["signal"], halted["reviews"]),
                         ("needs_guidance", "rejected_reply", 2))
        self.assertEqual(halted["plan"]["next"], "edit data/item01.json")
        self.assertTrue(halted["notify_operator"])
        self.assertEqual(self.saved()["steps"], 8)

    def test_test_failure_and_rejection_signal_through_the_history_notes(self):
        state = {"steps": 3, "history": [], "tier": "light", "behavior": {"results": [
            {"status": "failed", "failures": ["test_x"], "sha256": "a" * 64}]}, "gate_noted": 0,
            "reviews": [{"verdict": "reject", "reasons": "no", "at": 5.0}], "review_noted_at": 1.0,
            "project": {"autonomy": "auto-until-pr"}}
        agent.sync_gate_notes(state)
        self.assertEqual([item["kind"] for item in state["signal_queue"]], ["test_failed", "rejected"])
        events = []
        self.assertIsNone(tiers.apply(state, lambda name, row: events.append((name, row))))
        self.assertEqual(state["tier"], "deliberate")
        self.assertIn("a test failed; the reviewer rejected the candidate", state["history"][-1]["content"])
        self.assertEqual([name for name, _ in events], ["tier_change", "plan_review_required"])


class ApplyTests(unittest.TestCase):
    def state(self, tier):
        return {"steps": 7, "history": [], "tier": tier}

    def test_compaction_reviews_deliberate_tasks_only_and_never_counts(self):
        light = self.state("light")
        tiers.signal(light, "compaction")
        self.assertIsNone(tiers.apply(light, lambda *a: None))
        self.assertEqual((light["tier"], light["history"]), ("light", []))
        deliberate = self.state("deliberate")
        for _ in range(4):
            tiers.signal(deliberate, "compaction")
            self.assertIsNone(tiers.apply(deliberate, lambda *a: None))
        self.assertEqual(deliberate["review_counts"], {})
        self.assertIn("conversation was compacted", deliberate["history"][-1]["content"])

    def test_compaction_alone_skips_the_review_when_a_plan_exists(self):
        events = []
        state = {**self.state("deliberate"), "plan": {"goal": "qty +1"}}
        tiers.signal(state, "compaction")
        self.assertIsNone(tiers.apply(state, lambda name, data: events.append((name, data))))
        self.assertEqual((state["history"], state.get("plan_required")), ([], None))
        self.assertEqual(events, [("plan_review_skipped", {"signals": ["compaction"], "step": 7, "reason": "plan_kept"})])
        # Another signal with the compaction, or a review still owed, keeps the review.
        tiers.signal(state, "compaction")
        tiers.signal(state, "same_error")
        tiers.apply(state, lambda *a: None)
        self.assertEqual(state["plan_required"]["signals"], ["compaction", "same_error"])
        tiers.signal(state, "compaction")
        tiers.apply(state, lambda *a: None)
        self.assertEqual(len(state["history"]), 2)

    def test_quiet_steps_settle_the_review_focus(self):
        state = self.state("deliberate")
        tiers.signal(state, "same_error")
        tiers.apply(state, lambda *a: None)
        self.assertTrue(state["review_focus"])
        tiers.after_step(state, "update_plan", {}, {"accepted": True})
        for _ in range(2):
            tiers.after_step(state, "read_file", {}, {"path": "a", "sha256": "b"})
        self.assertTrue(state["review_focus"])
        tiers.after_step(state, "read_file", {}, {"path": "a", "sha256": "b"})
        self.assertFalse(state["review_focus"])

    def test_many_writes_to_one_path_are_rework(self):
        state = self.state("deliberate")
        for number in range(1, 6):
            tiers.after_step(state, "edit_file", {"expected_sha256": f"s{number - 1}"},
                             {"path": "a.py", "sha256": f"s{number}"})
        self.assertEqual(state["signal_queue"][0]["detail"], {"path": "a.py", "kind": "writes", "count": 5})

    def test_finished_tasks_take_no_signals(self):
        state = {**self.state("light"), "final": "done"}
        tiers.signal(state, "rejected")
        self.assertNotIn("signal_queue", state)


if __name__ == "__main__":
    unittest.main()
