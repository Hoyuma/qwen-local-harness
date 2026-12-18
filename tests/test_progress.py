"""Compaction on token volume, the progress record kept across compaction, and the no_progress stop.

Qwen is replaced by a scripted sequence of tool calls; nothing here uses a model."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import agent
from qwen_local_harness.setup import create_demo
from qwen_local_harness.workspace import digest

ITEMS = 20
WRITABLE = [f"data/item{index:02}.json" for index in range(1, 5)]
CONFIG = '''autonomy = "{autonomy}"
[write]
paths = {paths}
[gate]
command = ["{{python}}", "-c", "pass"]
result = "exit_code"
timeout_seconds = 60
max_runs = 3
[limits]
max_steps = 300
{extra}
[agent]
mode = "{mode}"
'''


def item(index, qty=None):
    return json.dumps({"name": f"item{index:02}", "qty": index if qty is None else qty}) + "\n"


def read(index, start=1):
    return ("read_file", {"path": f"data/item{index:02}.json", "start": start})


def edit(index, old_qty, new_qty):
    return ("edit_file", {"path": f"data/item{index:02}.json",
                          "expected_sha256": digest(item(index, old_qty).encode()),
                          "old": f'"qty": {old_qty}', "new": f'"qty": {new_qty}'})


class Script:
    """Stands in for open_request: answers each completion with the next scripted turn."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.sent = []

    def __call__(self, path, payload, timeout):
        self.sent.append(json.loads(json.dumps(payload["messages"])))
        calls = self.turns.pop(0)
        if isinstance(calls, tuple):
            calls = [calls]
        tool_calls = [{"id": f"c{len(self.sent)}_{index}", "type": "function",
                       "function": {"name": name, "arguments": json.dumps(arguments)}}
                      for index, (name, arguments) in enumerate(calls)]
        body = {"choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None, "tool_calls": tool_calls}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
        return contextlib.nullcontext(io.BytesIO(json.dumps(body).encode()))


def size(conversation, tools=None):
    """Deterministic token estimate for count_tokens: about four characters per token."""
    return 400 + sum(len(json.dumps(message, ensure_ascii=False)) for message in conversation) // 4


class Harness(unittest.TestCase):
    n_ctx = 16384

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = create_demo(Path(scratch.name) / "demo", "http://127.0.0.1:9", None)
        self.workspace = self.root / "workspace"
        (self.workspace / "data").mkdir()
        for index in range(1, ITEMS + 1):
            (self.workspace / "data" / f"item{index:02}.json").write_bytes(item(index).encode())
        (self.root / "task.txt").write_text("Increase qty by 1 in data/item01.json to data/item04.json.\n",
                                            encoding="utf-8")
        (self.root / "sessions" / "t").mkdir()
        self.state = self.root / "sessions" / "t" / "checkpoint.json"
        self.audit = self.state.with_suffix(".audit.jsonl")

    def request(self, path, payload=None):
        if path == "/props":
            return {"default_generation_settings": {"n_ctx": self.n_ctx}, "model_alias": "fake",
                    "build_info": "test"}
        if path == "/tokenize":
            return {"tokens": [0] * (len(payload["content"]) // 4)}
        raise AssertionError(path)

    def base(self):
        return ["--workspace", str(self.workspace), "--state", str(self.state), "--turn-seconds", "600"]

    def project(self, autonomy="auto-until-pr", extra="", mode="light"):
        # Light by default: these tests script other mechanics; tiers have their own tests.
        config = self.root / "qwen-project.toml"
        config.write_text(CONFIG.format(autonomy=autonomy, paths=json.dumps(WRITABLE), extra=extra, mode=mode),
                          encoding="utf-8")
        return ["--project-config", str(config)]

    def start(self, turns, steps=40, setup=None, extra=()):
        setup = self.project() if setup is None else setup
        return self.drive(turns, ["--task", str(self.root / "task.txt"), *setup, "--steps", str(steps), *extra])

    def resume(self, turns, steps=40, extra=()):
        return self.drive(turns, ["--resume", "--steps", str(steps), *extra])

    def drive(self, turns, argv):
        script = Script(turns)
        with patch.object(agent, "request", side_effect=self.request), \
                patch.object(agent, "count_tokens", side_effect=size), \
                patch.object(agent, "open_request", side_effect=script):
            result = agent.cli(self.base() + argv)
        self.script = script
        return result

    def saved(self):
        return json.loads(self.state.read_bytes())

    def events(self, name):
        if not self.audit.exists():
            return []
        rows = [json.loads(line) for line in self.audit.read_text(encoding="utf-8").splitlines()]
        return [row for row in rows if row["name"] == name]


class ProbeTests(Harness):
    def test_version_retry_cannot_execute_even_across_resume(self):
        probe = ("run_reviewed_command", {"profile": "python_version"})
        with patch.object(agent.Files, "run_reviewed_command", return_value={"ok": True}) as run:
            self.start([probe], steps=1)
            self.resume([probe, read(1), edit(1, 1, 2)], steps=3)
        self.assertEqual(run.call_count, 1)
        self.assertTrue(self.events("tool_redirect"))
        self.assertEqual(self.saved()["changes"][0]["path"], WRITABLE[0])


class CompactionTests(Harness):
    def test_no_message_count_compaction_by_default(self):
        self.assertEqual(agent.build_parser().parse_args(["--workspace", "w", "--state", "s"]).compact_every, 0)
        self.start([read(index) for index in range(1, 15)], steps=14)
        state = self.saved()
        self.assertEqual(state["steps"], 14)
        self.assertEqual(state["savings"], [])
        self.assertEqual(len(state["history"]), 28)

    def test_compact_every_still_works_when_given(self):
        self.start([read(index) for index in range(1, 9)], steps=8, extra=["--compact-every", "3"])
        self.assertGreaterEqual(len(self.saved()["savings"]), 1)

    def test_token_threshold_compacts_and_later_prompts_share_their_prefix(self):
        self.n_ctx = 3072  # compaction once the estimate reaches 0.78 * 3072 - 768 = 1628
        turns = [read(1), edit(1, 1, 2), read(2), edit(2, 2, 3)] + [read(index) for index in range(5, 19)]
        self.start(turns, steps=len(turns))
        state = self.saved()
        self.assertGreaterEqual(len(state["savings"]), 1)
        self.assertNotIn("halted", state)
        compacted_at = [row["step"] for row in state["savings"]]
        sent = self.script.sent
        # Between compactions each prompt is the previous prompt plus new messages (prompt cache reuse).
        checked = 0
        for step in range(1, len(sent)):
            if step in compacted_at:
                continue
            previous, current = sent[step - 1], sent[step]
            self.assertEqual(current[:len(previous)], previous, f"prefix changed at step {step}")
            checked += 1
        self.assertGreaterEqual(checked, 10)
        first = compacted_at[0]
        snapshot = [message for message in sent[first] if message["content"] and
                    message["content"].startswith("Retained task state")]
        self.assertEqual(len(snapshot), 1)
        text = snapshot[0]["content"]
        self.assertIn('data/item01.json: {"name": "item01", "qty": 1} → {"name": "item01", "qty": 2}', text)
        self.assertIn('data/item02.json: {"name": "item02", "qty": 2} → {"name": "item02", "qty": 3}', text)
        self.assertIn("not yet changed (change only those the objective requires): data/item03.json, "
                      "data/item04.json", text)
        last = [message["content"] for message in sent[compacted_at[-1]]]
        self.assertIn(state["snapshot"], last)

    def test_snapshot_and_progress_survive_stop_and_resume(self):
        self.n_ctx = 3072
        turns = [read(1), edit(1, 1, 2)] + [read(index) for index in range(5, 17)]
        self.start(turns, steps=len(turns))
        before = self.saved()
        self.assertTrue(before["snapshot"])
        (self.state.parent / "STOP").write_text(json.dumps({"reason": "test", "actor": "claude"}), encoding="utf-8")
        self.resume([read(15)], steps=1)
        (self.state.parent / "STOP").unlink()
        self.assertEqual(self.saved()["pause_reason"], "stopped_by_request")
        self.resume([read(17)], steps=1)
        after = self.saved()
        self.assertEqual(after["progress"]["edits"]["data/item01.json"]["count"], 1)
        prompt = self.script.sent[0]
        self.assertIn(after["snapshot"], [message["content"] for message in prompt])
        self.assertIn('data/item01.json: {"name": "item01", "qty": 1} → {"name": "item01", "qty": 2}',
                      after["snapshot"])


class ProgressRecordTests(unittest.TestCase):
    def test_edits_on_one_path_merge_and_are_clipped(self):
        state = {"write_paths": WRITABLE}
        diff = lambda old, new: f"--- a\n+++ b\n@@ -1 +1 @@\n-{old}\n+{new}\n"
        self.assertTrue(agent.record_progress(state, "edit_file", {"path": "data/item01.json"},
                                              {"path": "data/item01.json", "sha256": "a", "diff": diff("qty 1", "qty 2")}))
        agent.record_progress(state, "edit_file", {"path": "data/item01.json"},
                              {"path": "data/item01.json", "sha256": "b", "diff": diff("qty 2", "qty 3")})
        agent.record_progress(state, "edit_file", {"path": "data/item02.json"},
                              {"path": "data/item02.json", "sha256": "c", "diff": diff("x" * 300, "y")})
        entry = state["progress"]["edits"]["data/item01.json"]
        self.assertEqual((entry["first"], entry["latest"], entry["count"], entry["sha256"]),
                         ("qty 1 → qty 2", "qty 2 → qty 3", 2, "b"))
        self.assertEqual(len(state["progress"]["edits"]["data/item02.json"]["first"]), agent.SUMMARY_CHARS)
        lines = agent.progress_lines(state)
        self.assertIn("- data/item01.json: qty 1 → qty 2 … latest: qty 2 → qty 3 (2 edits)", lines)
        self.assertEqual(lines[-1], "Writable files not yet changed (change only those the objective requires): "
                                    "data/item03.json, data/item04.json")
        self.assertEqual(agent.progress_lines(state, 0)[1], "- data/item01.json")

    def test_failed_calls_and_repeat_reads_are_not_progress(self):
        state = {}
        self.assertFalse(agent.record_progress(state, "edit_file", {"path": "a"}, {"error": "File changed"}))
        self.assertTrue(agent.record_progress(state, "read_file", {"path": "a"}, {"path": "a", "sha256": "x"}))
        self.assertFalse(agent.record_progress(state, "read_file", {"path": "a", "start": 5}, {"path": "a"}))
        self.assertTrue(agent.record_progress(state, "list_files", {}, {"entries": []}))
        self.assertFalse(agent.record_progress(state, "list_files", {}, {"entries": []}))
        self.assertFalse(agent.record_progress(state, "ensure_final_newline", {"path": "a"},
                                               {"path": "a", "changed": False}))
        self.assertFalse(agent.record_progress(state, "check_file", {"path": "a"}, {"passed": True}))
        self.assertTrue(agent.record_progress(state, "request_behavior", {}, {"status": "operator_review_required"}))

    def test_limits_on_entries_remaining_paths_and_snapshot_size(self):
        paths = [f"f{index:03}.txt" for index in range(200)]
        state = {"write_paths": paths, "note": "next: f070", "facts": ["x" * 250] * 8}
        for path in paths[:70]:
            agent.record_progress(state, "create_file", {"path": path, "text": "a\nb"}, {"path": path, "sha256": "s"})
        self.assertEqual(len(state["progress"]["edits"]), agent.MAX_EDITS)
        self.assertEqual(state["progress"]["older"], paths[:6])
        lines = agent.progress_lines(state)
        self.assertIn("- also changed earlier: " + ", ".join(paths[:6]), lines)
        self.assertTrue(lines[-1].endswith(", and 66 more"))
        self.assertNotIn("f000.txt", lines[-1].split(":", 1)[1])
        with patch.object(agent, "text_tokens", side_effect=len):
            full = agent.build_snapshot(state)  # characters stand in for tokens here
            self.assertLessEqual(len(full), agent.SNAPSHOT_TOKENS * 2)
            self.assertNotIn("Recent tool facts", full)  # dropped first when over the limit
            self.assertIn("Saved progress note: next: f070", full)
        with patch.object(agent, "text_tokens", return_value=10):
            self.assertIn("Recent tool facts", agent.build_snapshot(state))


class NoProgressTests(Harness):
    def rereads(self, count, first=2):
        """Rereads of files already read, with changing start lines so no call repeats exactly."""
        return [read(1 + index % 2, start=first + index) for index in range(count)]

    def test_stops_after_twelve_steps_with_one_warning_at_eight(self):
        result = self.start([read(1), read(2)] + self.rereads(12))
        self.assertEqual(result["halted"]["reason"], "no_progress")
        state = self.saved()
        self.assertEqual(state["halted"]["kind"], "steps")
        self.assertEqual(state["steps"], 14)
        warnings = self.events("no_progress_warning")
        self.assertEqual([row["result"]["step"] for row in warnings], [10])
        notices = [message for message in state["history"] if message["role"] == "user"]
        self.assertEqual(len(notices), 1)
        self.assertIn("8 steps without writing a file or reading a new file", notices[0]["content"])
        self.assertIn("data/item01.json, data/item02.json, data/item03.json", notices[0]["content"])
        self.assertTrue(state["halted"]["notify_operator"])
        sent = self.script.sent  # the warning is appended, so every prompt still extends the previous one
        for previous, current in zip(sent, sent[1:]):
            self.assertEqual(current[:len(previous)], previous)
        self.assertEqual(self.resume([])["halted"]["reason"], "no_progress")

    def test_new_reads_and_writes_reset_the_count(self):
        self.start([read(1), read(2)] + self.rereads(9) + [read(3)] + self.rereads(9) + [edit(1, 1, 2)]
                   + self.rereads(9), steps=31)
        state = self.saved()
        self.assertNotIn("halted", state)
        self.assertEqual(state["no_progress"]["steps"], 9)
        self.assertEqual(len(self.events("no_progress_warning")), 3)

    def test_same_error_three_times_stops_with_a_warning_after_the_second(self):
        bad = [("edit_file", {"path": "data/item01.json", "expected_sha256": "0" * 64,
                              "old": '"qty": 1', "new": f'"qty": {value}'}) for value in (2, 3, 4)]
        result = self.start([read(1)] + bad)
        self.assertEqual(result["halted"]["kind"], "same_error")
        self.assertEqual(result["halted"]["tool"], "edit_file")
        warnings = self.events("no_progress_warning")
        self.assertEqual(len(warnings), 1)
        self.assertIn("returned the same error twice", warnings[0]["result"]["text"])

    def test_a_different_error_or_a_success_restarts_the_error_count(self):
        bad = ("edit_file", {"path": "data/item01.json", "expected_sha256": "0" * 64, "old": "a", "new": "b"})
        other = ("read_file", {"path": "missing.json"})
        self.start([read(1), bad, bad, other, bad, bad, read(2), bad, bad], steps=9)
        self.assertNotIn("halted", self.saved())

    def test_calls_rejected_in_a_multi_call_turn_do_not_count(self):
        turns = [[read(1), read(2), read(3)], [read(2), read(3), read(4)], [read(3), read(4), read(5)]]
        self.start(turns, steps=3)
        state = self.saved()
        self.assertNotIn("halted", state)
        self.assertIsNone(state["no_progress"]["error"])
        self.assertEqual(state["no_progress"]["steps"], 0)

    def test_count_is_kept_across_pause_and_resume(self):
        self.start([read(1), read(2)] + self.rereads(6), steps=8)
        self.assertEqual(self.saved()["no_progress"]["steps"], 6)
        result = self.resume(self.rereads(6, first=20), steps=6)
        self.assertEqual(result["halted"]["reason"], "no_progress")
        self.assertEqual(len(self.events("no_progress_warning")), 1)

    def test_limit_comes_from_the_project_settings(self):
        result = self.start([read(1), read(2)] + self.rereads(5), setup=self.project(extra="no_progress_steps = 5"))
        self.assertEqual(result["halted"]["limit"], 5)
        self.assertEqual([row["result"]["step"] for row in self.events("no_progress_warning")], [3])

    def test_manual_mode_and_legacy_options_stop_the_same_way(self):
        result = self.start([read(1), read(2)] + self.rereads(12), setup=self.project(autonomy="manual"))
        self.assertEqual(result["halted"]["kind"], "steps")

    def test_legacy_write_path_tasks_stop_too(self):
        legacy = ["--write-path", "data/item01.json", "--behavior-path", "data/item01.json"]
        result = self.start([read(1), read(2)] + self.rereads(12), setup=legacy)
        self.assertEqual(result["halted"]["reason"], "no_progress")

    def test_gate_run_restarts_the_count(self):
        self.start([read(1), read(2)] + self.rereads(9), steps=11)
        self.assertEqual(self.saved()["no_progress"]["steps"], 9)
        with patch.object(agent, "request", side_effect=self.request):
            agent.cli(self.base() + ["--resume", "--run-gate"])
        self.assertEqual(self.saved()["no_progress"], agent.fresh_watch())


if __name__ == "__main__":
    unittest.main()
