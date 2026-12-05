"""Rejected model replies, the finalize request, and hidden console windows.

Qwen is replaced by scripted replies; nothing here uses a model."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import agent, jobs, procs
from test_progress import Harness, read, size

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
        body = {"choices": [{"finish_reason": turn["finish_reason"], "message": {
            "role": "assistant", "content": turn.get("content"), "tool_calls": turn.get("tool_calls")}}],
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
        # The system prompt (with the tool schemas) and the objective match the earlier prompts. The next
        # message lists the gate outcomes, so it changes after a gate run; the cache is reused up to there.
        self.assertEqual(payload["messages"][:2], self.before["messages"][:2])
        self.assertNotEqual(payload["messages"][2], self.before["messages"][2])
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
