"""Output habits seen with the UD quantization: tool calls written as text, and numbers written
with thousands separators. Qwen is replaced by scripted replies; nothing here uses a model."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import agent, qwen_propose
from qwen_local_harness.workspace import Files, separated_int
from test_plan import PLAN, plan
from test_progress import read
from test_replies import ReplyHarness

TOOL_TEXT = {"finish_reason": "stop",
             "content": '<tool_call>\n<function=read_file>\n<parameter=path>\ndata/item02.json\n</parameter>\n'
                        '</function>\n</tool_call>'}


class ToolCallTextReplyTests(ReplyHarness):
    def test_tool_call_written_as_text_is_rejected_with_its_own_reason_and_notice(self):
        result = self.start([read(1), TOOL_TEXT, read(2)], steps=3)
        self.assertNotIn("halted", result)
        state = self.saved()
        self.assertEqual(state["steps"], 3)
        self.assertEqual(state["invalid_replies"], 0)
        row = self.events("model_reply_rejected")[0]["result"]
        self.assertEqual(row["reason"], "tool_call_text")
        self.assertIn("<tool_call>", row["content"])
        notices = [m["content"] for m in state["history"] if m["role"] == "user"]
        self.assertEqual(len(notices), 1)
        self.assertIn("wrote a tool call as text (<tool_call>)", notices[0])
        self.assertTrue(notices[0].endswith("Send exactly one complete tool call."))
        sent = self.script.sent
        for previous, current in zip(sent, sent[1:]):
            self.assertEqual(current[:len(previous)], previous)

    def test_every_request_asks_for_one_tool_call(self):
        self.start([read(1), read(2)], steps=2)
        self.assertEqual([payload.get("parallel_tool_calls") for payload in self.script.payloads], [False, False])

    def test_plain_talk_keeps_the_no_tool_call_reason(self):
        self.start([read(1), {"finish_reason": "stop", "content": "Done."}, read(2)], steps=3)
        self.assertEqual(self.events("model_reply_rejected")[0]["result"]["reason"], "no_tool_call")


def stream(content, finish="stop"):
    chunks = [{"choices": [{"delta": {"content": content}, "finish_reason": None}]},
              {"choices": [{"delta": {}, "finish_reason": finish}], "usage": {"completion_tokens": 9}}]
    lines = [b"data: " + json.dumps(chunk).encode() + b"\n" for chunk in chunks] + [b"data: [DONE]\n"]
    return contextlib.nullcontext(io.BytesIO(b"".join(lines)))


class ProposeToolCallTextTests(unittest.TestCase):
    GOOD = json.dumps({"summary": "Check the types.", "proposal": "Load the file and check each qty."})
    MIXED = json.dumps({"summary": "Check the types.",
                        "proposal": "Load the file.<tool_call>{\"name\": \"read\"}</tool_call>"})

    def run_infer(self, replies):
        replies = list(replies)
        sent = []

        def generate(path, payload, timeout):
            sent.append(payload["messages"])
            return stream(replies.pop(0))
        fake = lambda path, payload=None: {"prompt": "p"} if path == "/apply-template" else {"tokens": [1, 2]}
        with patch.object(qwen_propose, "request", side_effect=fake), \
                patch.object(qwen_propose, "open_request", side_effect=generate):
            result = qwen_propose.infer([{"role": "user", "content": "task"}], "m", 16384, "off", 256, 60)
        return result, sent

    def test_clean_reply_is_sent_once(self):
        result, sent = self.run_infer([self.GOOD])
        self.assertEqual(result["status"], "proposal")
        self.assertEqual(len(sent), 1)
        self.assertNotIn("tool_call_text", result)

    def test_tool_call_text_is_asked_for_once_more_and_recorded(self):
        result, sent = self.run_infer([self.MIXED, self.GOOD])
        self.assertEqual(result["status"], "proposal")
        self.assertEqual(result["result"], json.loads(self.GOOD))
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1][:1], sent[0])
        self.assertIn("<tool_call>", sent[1][-1]["content"])
        self.assertIn("<tool_call>", result["tool_call_text"]["content"])
        self.assertEqual(result["tool_call_text"]["finish"], "stop")
        self.assertNotIn("tool_call_text_removed", result)

    def test_text_left_after_the_retry_is_removed_from_the_fields(self):
        result, sent = self.run_infer([self.MIXED, self.MIXED])
        self.assertEqual(len(sent), 2)
        self.assertEqual(result["status"], "proposal")
        self.assertEqual(result["result"]["proposal"], "Load the file.")
        self.assertTrue(result["tool_call_text_removed"])

    def test_a_field_with_only_tool_call_text_is_invalid(self):
        only = json.dumps({"summary": "S.", "proposal": "<tool_call>{}</tool_call>"})
        result, _ = self.run_infer([only, only])
        self.assertEqual(result["status"], "invalid_output")


class SeparatedNumberTests(unittest.TestCase):
    def test_only_whole_values_in_groups_of_three_are_read(self):
        self.assertEqual(separated_int("2,057"), 2057)
        self.assertEqual(separated_int("-1,000,000"), -1000000)
        self.assertEqual(separated_int(" 12,345 "), 12345)
        for text in ("2057", "1,5", "12,34", "1,2345", "2,057.5", "a 2,057", "", None, 7):
            self.assertIsNone(separated_int(text), text)

    def test_integer_arguments_accept_both_writings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.txt").write_text("".join(f"line {n}\n" for n in range(1, 1201)), encoding="utf-8")
            files = Files(root)
            plain = agent.dispatch("read_file", {"path": "a.txt", "start": 1001, "count": 2}, files, None, {})
            separated = agent.dispatch("read_file", {"path": "a.txt", "start": "1,001", "count": 2},
                                       files, None, {})
            self.assertEqual(separated, plain)
            for wrong in ("1001", "1,0001", "one"):
                with self.assertRaisesRegex(ValueError, "Wrong argument type"):
                    agent.dispatch("read_file", {"path": "a.txt", "start": wrong}, files, None, {})

    def test_nested_step_numbers_accept_separators(self):
        state = {}
        agent.dispatch("update_plan", plan(), None, None, state)
        update = {"next": "edit item03", "step_status": [{"step": "2", "status": "done"}]}
        with self.assertRaisesRegex(ValueError, "Wrong argument type"):
            agent.dispatch("update_plan", update, None, None, state)
        update["step_status"][0]["step"] = 2
        self.assertTrue(agent.dispatch("update_plan", update, None, None, state)["accepted"])
        self.assertEqual(agent.coerce([{"step": "1,002", "status": "done"}], agent.PLAN_STEP_STATUS),
                         [{"step": 1002, "status": "done"}])
        self.assertEqual(PLAN["steps"][1]["status"], "doing")

    def test_expected_json_accepts_a_separated_integer(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "inv.json").write_text('{"count": 2057, "name": "2,057"}', encoding="utf-8")
            files = Files(root)
            self.assertTrue(files.assert_json_value("inv.json", "count", "2,057")["passed"])
            self.assertTrue(files.assert_json_value("inv.json", "count", "2057")["passed"])
            self.assertFalse(files.assert_json_value("inv.json", "name", "2,057")["passed"])
            self.assertTrue(files.assert_json_value("inv.json", "name", '"2,057"')["passed"])


if __name__ == "__main__":
    unittest.main()
