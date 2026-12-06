"""Rejected model replies, the finalize request, and hidden console windows.

Qwen is replaced by scripted replies; nothing here uses a model."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import agent, jobs, procs
from test_progress import WRITABLE, Harness, read, size

SRC = Path(__file__).resolve().parents[1] / "src" / "qwen_local_harness"


def call(name, arguments, index=0):
    return {"id": f"x{index}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


class Replies:
    """Stands in for open_request. A tuple is one tool call; a dict is a raw reply
    ({"finish_reason", "content", "tool_calls"}) used for cut-off or call-less answers."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.payloads = []

    @property
    def sent(self):
        return [payload["messages"] for payload in self.payloads]

    def __call__(self, path, payload, timeout):
        self.payloads.append(json.loads(json.dumps(payload)))
        turn = self.turns.pop(0)
        if isinstance(turn, tuple):
            turn = {"finish_reason": "tool_calls", "tool_calls": [call(*turn, index=len(self.payloads))]}
        message = {"role": "assistant", "content": turn.get("content"), "tool_calls": turn.get("tool_calls")}
        if "reasoning_content" in turn:
            message["reasoning_content"] = turn["reasoning_content"]
        body = {"choices": [{"finish_reason": turn["finish_reason"], "message": message}],
            "usage": {"prompt_tokens": 900, "completion_tokens": 640}, "timings": {"predicted_n": 640}}
        return contextlib.nullcontext(io.BytesIO(json.dumps(body).encode()))


CUT = {"finish_reason": "length", "content": "I will now edit " + "x" * 900,
       "tool_calls": [call("edit_file", {"path": "data/item01.json"})]}
TALK = {"finish_reason": "stop", "content": "The task looks done to me."}


class ReplyHarness(Harness):
    def drive(self, turns, argv):
        script = Replies(turns)
        with patch.object(agent, "request", side_effect=self.request), \
                patch.object(agent, "count_tokens", side_effect=size), \
                patch.object(agent, "open_request", side_effect=script):
            result = agent.cli(self.base() + argv)
        self.script = script
        return result


class RejectedReplyTests(ReplyHarness):
    def test_cut_off_reply_is_audited_noticed_and_retried(self):
        result = self.start([read(1), CUT, read(2)], steps=3)
        self.assertNotIn("halted", result)
        state = self.saved()
        self.assertEqual(state["steps"], 3)
        self.assertEqual(state["invalid_replies"], 0)
        self.assertEqual(state["pause_reason"], "step_budget")
        rejected = self.events("model_reply_rejected")
        self.assertEqual(len(rejected), 1)
        row = rejected[0]["result"]
        self.assertEqual(row["finish_reason"], "length")
        self.assertEqual(row["max_tokens"], agent.MAX_OUTPUT)
        self.assertEqual(row["usage"], {"prompt_tokens": 900, "completion_tokens": 640})
        self.assertEqual(row["timings"], {"predicted_n": 640})
        self.assertEqual(row["step"], 2)
        self.assertTrue(row["content"].startswith("I will now edit"))
        self.assertLessEqual(len(row["content"]), 400)
        self.assertIn("edit_file", row["tool_calls"])
        self.assertLessEqual(len(row["tool_calls"]), 400)
        notices = [m["content"] for m in state["history"] if m["role"] == "user"]
        self.assertEqual(len(notices), 1)
        self.assertIn("was cut off at the output limit", notices[0])
        self.assertNotIn("600 characters", notices[0])
        # The rejected reply is not kept; the notice is appended, so each prompt extends the previous one.
        self.assertFalse(any(m.get("content", "") and "I will now edit" in m["content"]
                             for m in state["history"] if m["role"] == "assistant"))
        sent = self.script.sent
        for previous, current in zip(sent, sent[1:]):
            self.assertEqual(current[:len(previous)], previous)

    def test_reply_without_a_tool_call_is_a_step_not_a_worker_error(self):
        self.start([read(1), TALK, read(2)], steps=3)
        state = self.saved()
        self.assertEqual(state["steps"], 3)
        row = self.events("model_reply_rejected")[0]["result"]
        self.assertEqual(row["finish_reason"], "stop")
        self.assertIsNone(row["tool_calls"])
        self.assertIn("contained no tool call", state["history"][-3]["content"])

    def test_two_in_a_row_pause_with_model_reply_invalid(self):
        result = self.start([read(1), CUT, TALK, read(2)], steps=4)
        state = self.saved()
        self.assertEqual(state["pause_reason"], "model_reply_invalid")
        self.assertEqual(result["pause_reason"] if "pause_reason" in result else state["pause_reason"],
                         "model_reply_invalid")
        self.assertEqual(state["steps"], 3)
        self.assertEqual(len(self.events("model_reply_rejected")), 2)
        self.assertNotIn("halted", state)
        # Resuming starts the consecutive count again.
        self.resume([CUT, read(2)], steps=2)
        state = self.saved()
        self.assertEqual(state["pause_reason"], "step_budget")
        self.assertEqual(state["invalid_replies"], 0)

    def test_rejected_replies_count_toward_no_progress(self):
        reread = [read(1 + index % 2, start=2 + index) for index in range(12)]
        turns = [read(1), read(2)]
        for index in range(0, 12, 2):  # alternate rejected replies and rereads: never two rejections in a row
            turns += [CUT, reread[index]]
        result = self.start(turns, steps=len(turns))
        self.assertEqual(result["halted"]["reason"], "no_progress")
        self.assertEqual(result["halted"]["kind"], "steps")
        state = self.saved()
        self.assertEqual(state["steps"], 14)
        self.assertEqual(len(self.events("model_reply_rejected")), 6)

    def test_rejected_reply_can_reach_the_no_progress_limit(self):
        setup = self.project(extra="no_progress_steps = 4")
        turns = [read(1), read(1, 2), read(1, 3), read(1, 4), CUT]
        result = self.start(turns, steps=5, setup=setup)
        self.assertEqual(result["halted"]["kind"], "steps")
        self.assertEqual(self.saved()["halted"]["count"], 4)


class FinalizeRequestTests(ReplyHarness):
    def ready(self):
        """Edit all four writable files, then pass the gate and approve the review."""
        turns = [read(1), read(2), read(3), read(4)]
        for index in range(1, 5):
            turns.append(("edit_file", {"path": f"data/item{index:02}.json",
                                        "expected_sha256": agent.digest(
                                            (self.workspace / "data" / f"item{index:02}.json").read_bytes()),
                                        "old": f'"qty": {index}', "new": f'"qty": {index + 1}'}))
        self.start(turns, steps=len(turns))
        self.before = self.script.payloads[-1]
        with patch.object(agent, "request", side_effect=self.request):
            gate = agent.cli(self.base() + ["--resume", "--run-gate"])["gate"]
            self.assertEqual(gate["status"], "passed", gate)
            review = self.root / "review.json"
            review.write_text(json.dumps({"sha256": gate["result"]["sha256"], "verdict": "approve",
                                          "reasons": "checked diff"}), encoding="utf-8")
            self.assertEqual(agent.cli(self.base() + ["--resume", "--review", str(review)])["review"]["status"],
                             "approved")

    def test_finalize_keeps_tools_and_prefix_and_raises_the_output_limit(self):
        self.ready()
        finish = ("finish_task", {"summary": "qty +1 in four files"})
        with patch.object(agent, "count_tokens", side_effect=size) as counted:
            result = self.resume([finish], steps=2, extra=["--finalize"])
        self.assertEqual(result["final"], "qty +1 in four files")
        payload = self.script.payloads[0]
        self.assertEqual(payload["max_tokens"], agent.FINALIZE_OUTPUT)
        self.assertEqual(agent.FINALIZE_OUTPUT, 1024)
        self.assertEqual(payload["tools"], self.before["tools"])
        self.assertIn("finish_task", [tool["function"]["name"] for tool in payload["tools"]])
        self.assertGreater(len(payload["tools"]), 1)
        # The whole earlier prompt, byte for byte, is the start of the finalize prompt: the gate outcome
        # is appended to the history instead of changing a message near the top.
        before = self.before["messages"]
        self.assertEqual(json.dumps(payload["messages"][:len(before)]), json.dumps(before))
        self.assertIn(f"within {agent.SUMMARY_LIMIT} characters", payload["messages"][-1]["content"])

    def test_finalize_rejects_other_tools(self):
        self.ready()
        self.resume([read(1), ("finish_task", {"summary": "done"})], steps=2, extra=["--finalize"])
        state = self.saved()
        self.assertEqual(state["final"], "done")
        refused = [m for m in state["history"] if m["role"] == "tool" and "Finalize allows only finish_task" in m["content"]]
        self.assertEqual(len(refused), 1)

    def test_finalize_cut_off_summary_is_retried_with_the_limit_noticed(self):
        self.ready()
        long = {"finish_reason": "length", "content": None,
                "tool_calls": [call("finish_task", {"summary": "y" * 3000})]}
        self.resume([long, ("finish_task", {"summary": "short"})], steps=3, extra=["--finalize"])
        state = self.saved()
        self.assertEqual(state["final"], "short")
        row = self.events("model_reply_rejected")[0]["result"]
        self.assertEqual(row["max_tokens"], agent.FINALIZE_OUTPUT)
        notice = [m["content"] for m in state["history"] if m["role"] == "user"][-1]
        self.assertIn("was cut off", notice)
        self.assertIn(f"within {agent.SUMMARY_LIMIT} characters", notice)

    def test_context_margin_uses_the_finalize_output(self):
        self.ready()
        # A prompt that fits with 640 output tokens but not with 1024 must not be sent in finalize.
        fits = self.n_ctx - agent.MAX_OUTPUT - 128 - 1
        with patch.object(agent, "compact", return_value=None):
            with patch.object(agent, "request", side_effect=self.request), \
                    patch.object(agent, "count_tokens", return_value=fits), \
                    patch.object(agent, "open_request", side_effect=AssertionError("sent")):
                with self.assertRaisesRegex(ValueError, "exceeds the model window"):
                    agent.cli(self.base() + ["--resume", "--finalize", "--steps", "1"])


SWALLOWED = "</parameter>\n<parameter=final_newline>\ntrue"  # an empty value that took in the next argument
GARBAGE_LAST = "</parameter>\n</function>"  # an empty last argument the server did not parse as ""


def call_with(arguments):
    return {"id": "x", "type": "function", "function": {"name": "edit_file", "arguments": arguments}}


class MisparsedDetectionTests(unittest.TestCase):
    """llama.cpp issue #33752: the Qwen tool-call parser can swallow the argument after an empty one."""

    def test_markup_in_a_string_argument_is_reported_by_name(self):
        for value in (SWALLOWED, GARBAGE_LAST, "x\n</function>", "<function=edit_file>", "a<parameter=b>"):
            with self.subTest(value=value):
                self.assertEqual(agent.misparsed_arguments(call("edit_file", {"new": value, "old": "a"})), ["new"])
        both = call("edit_file", {"old": SWALLOWED, "new": GARBAGE_LAST, "path": "a"})
        self.assertEqual(agent.misparsed_arguments(both), ["new", "old"])

    def test_ordinary_values_are_not_reported(self):
        clean = {"path": "a.txt", "old": "<parameters> a < b </param>", "new": "<p>function</p>",
                 "count": 3, "final_newline": True, "empty": ""}
        self.assertEqual(agent.misparsed_arguments(call("edit_file", clean)), [])

    def test_arguments_that_are_not_a_json_object_are_left_to_dispatch(self):
        for raw in ("{not json", "[\"</parameter>\"]", "\"</parameter>\"", None):
            with self.subTest(raw=raw):
                self.assertEqual(agent.misparsed_arguments(call_with(raw)), [])
        self.assertEqual(agent.misparsed_arguments({"id": "x"}), [])


class MisparsedReplyTests(ReplyHarness):
    def garbled_edit(self, new=GARBAGE_LAST):
        return ("edit_file", {"path": "data/item01.json",
                              "expected_sha256": agent.digest((self.workspace / "data" / "item01.json").read_bytes()),
                              "old": '"qty": 1', "new": new})

    def test_misparsed_edit_is_not_run_and_qwen_is_told_how_to_delete(self):
        before = (self.workspace / "data" / "item01.json").read_bytes()
        result = self.start([read(1), self.garbled_edit(), read(2)], steps=3)
        self.assertNotIn("halted", result)
        self.assertEqual((self.workspace / "data" / "item01.json").read_bytes(), before)
        self.assertEqual(self.events("edit_file"), [])
        state = self.saved()
        self.assertEqual(state["steps"], 3)
        self.assertEqual(state["invalid_replies"], 0)
        self.assertEqual(state.get("changes", []), [])
        row = self.events("model_reply_rejected")[0]["result"]
        self.assertEqual(row["reason"], "tool_arguments_misparsed")
        self.assertEqual(row["misparsed"], ["new"])
        self.assertEqual(row["step"], 2)
        self.assertIn("</function>", row["arguments"])
        notices = [m["content"] for m in state["history"] if m["role"] == "user"]
        self.assertEqual(len(notices), 1)
        self.assertIn("parsed the arguments of your last tool call incorrectly (new took in", notices[0])
        self.assertIn("so that new is not empty", notices[0])
        self.assertTrue(notices[0].endswith("Send exactly one complete tool call."))
        # The garbled call is not kept, and each prompt still extends the previous one.
        self.assertFalse(any("</function>" in json.dumps(m) for m in state["history"] if m["role"] == "assistant"))
        sent = self.script.sent
        for previous, current in zip(sent, sent[1:]):
            self.assertEqual(current[:len(previous)], previous)

    def test_swallowed_optional_argument_does_not_run_with_a_garbage_value(self):
        # assert_text(expected="", final_newline=true): final_newline is optional, so dispatch alone would run it.
        garbled = ("assert_text", {"path": "data/item01.json", "expected": SWALLOWED})
        self.start([read(1), garbled, read(2)], steps=3)
        self.assertEqual(self.events("assert_text"), [])
        self.assertEqual(self.events("model_reply_rejected")[0]["result"]["misparsed"], ["expected"])

    def test_two_misparsed_replies_in_a_row_pause_with_model_reply_invalid(self):
        self.start([read(1), self.garbled_edit(), self.garbled_edit(SWALLOWED), read(2)], steps=4)
        state = self.saved()
        self.assertEqual(state["pause_reason"], "model_reply_invalid")
        self.assertEqual(state["steps"], 3)
        self.assertEqual([e["result"]["reason"] for e in self.events("model_reply_rejected")],
                         ["tool_arguments_misparsed"] * 2)

    def test_other_rejections_record_their_reason(self):
        self.start([read(1), CUT, read(2), TALK, read(2)], steps=5)
        self.assertEqual([e["result"]["reason"] for e in self.events("model_reply_rejected")],
                         ["cut_off", "no_tool_call"])

    def test_a_missing_required_argument_without_markup_keeps_the_dispatch_error(self):
        lost = ("edit_file", {"path": "data/item01.json", "old": '"qty": 1', "new": '"qty": 2'})
        self.start([read(1), lost], steps=2)
        self.assertEqual(self.events("model_reply_rejected"), [])
        self.assertEqual(self.events("edit_file")[0]["result"], {"error": "Unexpected or missing tool arguments"})


class ReviewedCommandPathTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.files = agent.Files(Path(scratch.name))

    def test_python_version_needs_no_path(self):
        for args in ({"profile": "python_version"}, {"profile": "python_version", "path": ""}):
            with self.subTest(args=args):
                result = agent.dispatch("run_reviewed_command", args, self.files, None, {})
                self.assertTrue(result["passed"], result)
        schema = {tool["function"]["name"]: tool["function"]["parameters"] for tool in agent.schema(False, False)}
        self.assertEqual(schema["run_reviewed_command"]["required"], ["profile"])

    def test_json_validate_still_requires_a_json_path(self):
        with self.assertRaises(ValueError):
            agent.dispatch("run_reviewed_command", {"profile": "json_validate"}, self.files, None, {})


class GateNoteTests(ReplyHarness):
    def edits(self):
        turns = [read(1)]
        turns.append(("edit_file", {"path": "data/item01.json",
                                    "expected_sha256": agent.digest((self.workspace / "data" / "item01.json").read_bytes()),
                                    "old": '"qty": 1', "new": '"qty": 2'}))
        return turns

    def gate(self):
        with patch.object(agent, "request", side_effect=self.request):
            return agent.cli(self.base() + ["--resume", "--run-gate"])["gate"]

    def test_prompt_prefix_is_byte_identical_across_a_gate_run(self):
        self.start(self.edits(), steps=2)
        before = json.dumps(self.script.payloads[-1]["messages"], ensure_ascii=False).encode()
        self.assertEqual(self.gate()["status"], "passed")
        self.resume([read(2)], steps=1)
        after = self.script.payloads[0]["messages"]
        count = len(json.loads(before))
        self.assertEqual(json.dumps(after[:count], ensure_ascii=False).encode(), before)
        note = after[-1]
        self.assertEqual(note["role"], "user")
        self.assertTrue(note["content"].startswith("Test outcome (harness record"))
        self.assertIn('"status": "passed"', note["content"])
        self.assertNotIn("Test outcome (", json.dumps(after[:count]))
        # The note is added once; a later resume does not repeat it.
        self.resume([read(3)], steps=1)
        notes = [m for m in self.saved()["history"] if m["role"] == "user" and m["content"].startswith("Test outcome")]
        self.assertEqual(len(notes), 1)

    def test_failed_outcome_is_reported_and_each_gate_run_adds_one_note(self):
        self.start(self.edits(), steps=2)
        state = self.saved()  # a recorded failing result, as run_gate stores it (changing the config would halt)
        state["behavior"]["results"].append({"status": "failed", "passed": 0, "failed": 1,
                                             "failures": ["test_x"], "sha256": "a" * 64, "extra": "hidden"})
        self.state.write_text(json.dumps(state), encoding="utf-8")
        self.resume([read(2)], steps=1)
        notes = [m["content"] for m in self.saved()["history"] if m["role"] == "user"]
        self.assertEqual(len(notes), 1)
        self.assertIn('"failures": ["test_x"]', notes[0])
        self.assertNotIn("hidden", notes[0])  # automatic mode shows the selected fields only

    def test_checkpoint_from_before_the_change_reports_the_latest_outcome_once(self):
        self.start(self.edits(), steps=2)
        self.gate()
        state = self.saved()
        state.pop("gate_noted", None)
        state["behavior"]["results"].insert(0, {"status": "failed", "sha256": "b" * 64})
        self.state.write_text(json.dumps(state), encoding="utf-8")
        self.resume([read(2)], steps=1)
        notes = [m["content"] for m in self.saved()["history"] if m["role"] == "user"]
        self.assertEqual(len(notes), 1)
        self.assertIn('"status": "passed"', notes[0])

    def test_compaction_snapshot_keeps_the_latest_outcome(self):
        self.start(self.edits(), steps=2)
        self.gate()
        state = self.saved()
        agent.sync_gate_notes(state)
        with patch.object(agent, "text_tokens", return_value=10):
            snapshot = agent.build_snapshot(state)
        self.assertIn('Latest test outcome: {"status": "passed"', snapshot)

    def test_gate_message_near_the_top_has_no_outcomes(self):
        self.start(self.edits(), steps=2)
        self.gate()
        top = agent.messages(self.saved())[2]["content"]
        self.assertTrue(top.startswith("Behavioral test gate"))
        self.assertNotIn("sha256", top)
        self.assertNotIn("passed\"", top)


class GateManifestTests(GateNoteTests):
    """Qwen's copy of request_behavior's result carries a file count instead of the gate manifest;
    the checkpoint, the audit log and the gate results (operator and MCP) keep the manifest."""

    def test_qwen_sees_a_count_and_every_record_keeps_the_manifest(self):
        result = self.start(self.edits() + [("request_behavior", {})], steps=3)
        self.assertEqual(result["pause_reason"], "gate_requested")
        state = self.saved()
        pending = state["behavior"]["pending"]
        self.assertEqual(sorted(pending["manifest"]), sorted(WRITABLE))
        shown = json.loads(state["history"][-1]["content"])
        self.assertEqual(shown, {"status": "operator_review_required", "request_id": pending["request_id"],
                                 "files": len(WRITABLE), "sha256": pending["sha256"]})
        audited = self.events("request_behavior")[-1]["result"]
        self.assertEqual(audited["manifest"], pending["manifest"])
        gate = self.gate()
        self.assertEqual(gate["status"], "passed", gate)
        self.assertEqual(gate["result"]["manifest"], pending["manifest"])
        self.assertNotIn('"manifest"', json.dumps(agent.messages(self.saved())))

    def test_after_a_reject_qwen_still_has_the_paths_to_fix(self):
        # The manifest never told Qwen what to fix: its own edit results name the files it changed,
        # and the reviewer's reasons name what to change next.
        self.start(self.edits() + [("request_behavior", {})], steps=3)
        gate = self.gate()
        path = self.root / "review.json"
        path.write_text(json.dumps({"sha256": gate["result"]["sha256"], "verdict": "reject",
                                    "reasons": "data/item02.json still has qty 2"}), encoding="utf-8")
        with patch.object(agent, "request", side_effect=self.request):
            self.assertEqual(agent.cli(self.base() + ["--resume", "--review", str(path)])["review"]["status"],
                             "rejected")
        self.resume([read(2)], steps=1)
        sent = json.dumps(self.script.payloads[0]["messages"])
        self.assertIn("data/item02.json still has qty 2", sent)
        self.assertIn('\\"path\\": \\"data/item01.json\\"', sent)  # the edit result in the history


class ReviewNoteTests(GateNoteTests):
    """Reviewer feedback is appended to the history once, like test outcomes, and stays there."""

    def review(self, verdict, sha, reasons="CHANGELOG line missing"):
        path = self.root / "review.json"
        path.write_text(json.dumps({"sha256": sha, "verdict": verdict, "reasons": reasons}), encoding="utf-8")
        with patch.object(agent, "request", side_effect=self.request):
            return agent.cli(self.base() + ["--resume", "--review", str(path)])["review"]

    def edit2(self):
        return ("edit_file", {"path": "data/item02.json",
                              "expected_sha256": agent.digest((self.workspace / "data" / "item02.json").read_bytes()),
                              "old": '"qty": 2', "new": '"qty": 3'})

    def notes(self, prefix):
        return [m["content"] for m in self.saved()["history"] if m["role"] == "user" and m["content"].startswith(prefix)]

    def test_prefix_survives_reject_and_approve_through_finalize(self):
        self.start(self.edits(), steps=2)
        gate = self.gate()
        self.assertEqual(self.review("reject", gate["result"]["sha256"])["status"], "rejected")
        self.resume([read(2), self.edit2()], steps=2)
        after_reject = self.script.payloads
        feedback = after_reject[0]["messages"][-1]
        self.assertEqual(feedback["role"], "user")
        self.assertEqual(feedback["content"], agent.reviewer_feedback("CHANGELOG line missing"))
        self.assertTrue(after_reject[0]["messages"][-2]["content"].startswith("Test outcome (harness record"))
        self.assertNotIn("Reviewer feedback", json.dumps(agent.messages(self.saved())[:4]))
        before = json.dumps(after_reject[-1]["messages"])
        gate = self.gate()
        self.assertEqual(gate["status"], "passed", gate)
        self.assertEqual(self.review("approve", gate["result"]["sha256"])["status"], "approved")
        self.resume([("finish_task", {"summary": "qty +1 in two files"})], steps=1, extra=["--finalize"])
        finalize = self.script.payloads[0]["messages"]
        # Everything sent before the approval, byte for byte, starts the finalize prompt.
        self.assertEqual(json.dumps(finalize[:len(json.loads(before))]), before)
        self.assertEqual(len(self.notes("Reviewer feedback")), 1)
        self.assertEqual(len(self.notes("Test outcome")), 2)
        self.assertEqual(self.saved()["final"], "qty +1 in two files")

    def test_each_rejection_is_noted_once_in_order(self):
        self.start(self.edits(), steps=2)
        sha = self.gate()["result"]["sha256"]
        self.review("reject", sha, "first reason")
        self.resume([read(2)], steps=1)
        self.resume([read(3)], steps=1)  # a later resume adds nothing
        self.assertEqual(self.notes("Reviewer feedback"), [agent.reviewer_feedback("first reason")])

    def test_snapshot_keeps_a_pending_rejection_only(self):
        self.start(self.edits(), steps=2)
        sha = self.gate()["result"]["sha256"]
        self.review("reject", sha, "first reason")
        state = self.saved()
        with patch.object(agent, "text_tokens", return_value=10):
            self.assertIn("Latest " + agent.reviewer_feedback("first reason"), agent.build_snapshot(state))
            state["reviews"].append({"verdict": "approve", "reasons": "fine", "at": time.time()})
            self.assertNotIn("Reviewer feedback", agent.build_snapshot(state))

    def test_checkpoint_from_before_the_change_reports_the_pending_rejection_once(self):
        self.start(self.edits(), steps=2)
        sha = self.gate()["result"]["sha256"]
        self.review("reject", sha, "old reason")
        state = self.saved()
        state.pop("review_noted_at", None)
        self.state.write_text(json.dumps(state), encoding="utf-8")
        self.resume([read(2)], steps=1)
        self.resume([read(3)], steps=1)
        self.assertEqual(self.notes("Reviewer feedback"), [agent.reviewer_feedback("old reason")])
        # An old checkpoint whose rejection was already resolved (note removed on approval) adds nothing.
        state = self.saved()
        for key in ("review_noted_at", "reviewer_note"):
            state.pop(key, None)
        state["history"] = []
        self.state.write_text(json.dumps(state), encoding="utf-8")
        self.resume([read(4)], steps=1)
        self.assertEqual(self.notes("Reviewer feedback"), [])


class HiddenWindowTests(unittest.TestCase):
    def test_helpers_add_create_no_window_on_windows(self):
        for name in ("run", "Popen", "check_output"):
            with patch.object(procs.os, "name", "nt"), patch.object(procs.subprocess, name) as target:
                helper = {"run": procs.run, "Popen": procs.popen, "check_output": procs.check_output}[name]
                helper(["x"], creationflags=0x200, cwd="c")
                options = target.call_args.kwargs
                self.assertEqual(options["creationflags"], 0x200 | procs.CREATE_NO_WINDOW)
                self.assertEqual(options["cwd"], "c")
                helper(["x"])
                self.assertEqual(target.call_args.kwargs["creationflags"], procs.CREATE_NO_WINDOW)

    def test_helpers_leave_flags_alone_elsewhere(self):
        with patch.object(procs.os, "name", "posix"), patch.object(procs.subprocess, "run") as target:
            procs.run(["x"], cwd="c")
        self.assertNotIn("creationflags", target.call_args.kwargs)

    @unittest.skipUnless(os.name == "nt", "Windows process flags")
    def test_spawn_uses_a_hidden_console_not_a_detached_process(self):
        log = Path(self.id().replace(".", "_") + ".log")
        self.addCleanup(lambda: log.unlink(missing_ok=True))
        with patch.object(procs.subprocess, "Popen") as target:
            _, broke_away = jobs.spawn([sys.executable, "-c", "pass"], log)
        flags = target.call_args.kwargs["creationflags"]
        self.assertTrue(broke_away)
        self.assertTrue(flags & procs.CREATE_NO_WINDOW)
        self.assertTrue(flags & jobs.CREATE_NEW_PROCESS_GROUP)
        self.assertTrue(flags & jobs.CREATE_BREAKAWAY_FROM_JOB)
        self.assertFalse(flags & 0x00000008)  # DETACHED_PROCESS

    @unittest.skipUnless(os.name == "nt", "Windows process flags")
    def test_spawn_falls_back_without_breakaway_and_stays_hidden(self):
        log = Path(self.id().replace(".", "_") + ".log")
        self.addCleanup(lambda: log.unlink(missing_ok=True))
        with patch.object(procs.subprocess, "Popen", side_effect=[OSError("denied"), object()]) as target:
            _, broke_away = jobs.spawn([sys.executable, "-c", "pass"], log)
        flags = target.call_args.kwargs["creationflags"]
        self.assertFalse(broke_away)
        self.assertTrue(flags & procs.CREATE_NO_WINDOW)
        self.assertFalse(flags & jobs.CREATE_BREAKAWAY_FROM_JOB)
        self.assertFalse(flags & 0x00000008)

    def test_no_direct_process_calls_outside_procs(self):
        pattern = re.compile(r"subprocess\.(run|Popen|check_output|call|check_call)\(|os\.(system|popen|spawn\w*)\(")
        offenders = [f"{path.name}:{number}" for path in sorted(SRC.glob("**/*.py")) if path.name != "procs.py"
                     for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                     if pattern.search(line)]
        self.assertEqual(offenders, [])
        tests = Path(__file__).resolve().parent
        offenders = [f"{path.name}:{number}" for path in sorted(tests.glob("*.py")) if path.name != Path(__file__).name
                     for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                     if "subprocess.Popen(" in line]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
