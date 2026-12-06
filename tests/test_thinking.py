"""Thinking on chosen steps: the setting, when a step thinks, what the request and the history
carry, and the template probe. Qwen is replaced by scripted replies; nothing here uses a model."""
import json
import unittest

from qwen_local_harness import agent, template_probe, tiers
from test_progress import CONFIG, WRITABLE, read
from test_replies import CUT, call
from test_tiers import PLAN, TierHarness

REASONING = "First I list the files, then I edit item01. " * 3


def thought(name, arguments, reasoning=REASONING):
    return {"finish_reason": "tool_calls", "tool_calls": [call(name, arguments)], "reasoning_content": reasoning}


class ThinkNowTests(unittest.TestCase):
    def state(self, **changes):
        return {"tier": "deliberate", "plan_required": {"signals": ["rejected"]},
                "project": {"agent": {"mode": "auto", "think_steps": 2}}, **changes}

    def test_rules(self):
        self.assertTrue(tiers.think_now(self.state()))
        cases = {"light": self.state(tier="light"), "no review owed": self.state(plan_required=None),
                 "used up": self.state(think_used=2), "final": self.state(final="done"),
                 "default setting": {**self.state(), "project": {}}}
        for label, state in cases.items():
            with self.subTest(label):
                self.assertFalse(tiers.think_now(state))
        self.assertFalse(tiers.think_now(self.state(), finalize=True))

    def test_reasoning_is_stripped(self):
        cases = [({"content": None, "reasoning_content": " plan "}, "plan", None),
                 ({"content": "<think>\nplan\n</think>\n\nok"}, "plan", "ok"),
                 ({"content": "<think>plan</think>"}, "plan", None),
                 ({"content": "no think here"}, "", "no think here")]
        for message, removed, content in cases:
            with self.subTest(message):
                self.assertEqual(agent.strip_reasoning(message), removed)
                self.assertEqual(message.get("content"), content)
                self.assertNotIn("reasoning_content", message)


class ThinkingLoopTests(TierHarness):
    def thinking_config(self, steps=2, mode="deliberate"):
        path = self.root / "qwen-project.toml"
        path.write_text(CONFIG.format(autonomy="auto-until-pr", paths=json.dumps(WRITABLE), extra="", mode=mode)
                        + f"think_steps = {steps}\n", encoding="utf-8")
        return ["--project-config", str(path)]

    def kwargs(self):
        return [(payload["chat_template_kwargs"]["enable_thinking"], payload["max_tokens"])
                for payload in self.script.payloads]

    def test_plan_reviews_think_and_the_reasoning_stays_out_of_the_history(self):
        turns = [thought(*PLAN), read(1), CUT, thought(*PLAN), read(2)]
        self.start(turns, steps=len(turns), setup=self.thinking_config())
        self.assertEqual(self.kwargs(), [(True, 2048), (False, 640), (False, 640), (True, 2048), (False, 640)])
        self.assertEqual(self.script.payloads[0]["chat_template_kwargs"], agent.THINK_KWARGS)
        state = self.saved()
        self.assertEqual(state["think_used"], 2)
        self.assertFalse(any("reasoning_content" in m or REASONING[:20] in str(m.get("content"))
                             for m in state["history"]))
        rows = self.results("thinking")
        self.assertEqual([(r["step"], r["requested"], r["used"]) for r in rows], [(1, True, 1), (4, True, 2)])
        self.assertEqual(rows[0]["head"], REASONING.strip()[:400])
        self.assertEqual(rows[0]["tokens"], len(REASONING.strip()) // 4)
        # Thinking changes the request only: messages and tools still extend the earlier prompts.
        self.assert_prefixes_extend()
        self.assertTrue(all(payload["tools"] == self.script.payloads[0]["tools"] for payload in self.script.payloads))

    def test_think_steps_limit_the_thinking_steps(self):
        turns = [thought(*PLAN), read(1), CUT, PLAN, read(2)]
        self.start(turns, steps=len(turns), setup=self.thinking_config(steps=1))
        self.assertEqual([on for on, _ in self.kwargs()], [True, False, False, False, False])
        self.assertEqual(self.saved()["think_used"], 1)

    def test_the_default_setting_never_thinks(self):
        self.start([PLAN, read(1)], steps=2, setup=self.config(mode="deliberate"))
        self.assertEqual(self.kwargs(), [(False, 640), (False, 640)])
        self.assertEqual(self.results("thinking"), [])

    def test_light_tasks_never_think(self):
        self.start([read(1), read(2)], steps=2, setup=self.thinking_config(mode="light"))
        self.assertEqual([on for on, _ in self.kwargs()], [False, False])

    def test_unrequested_reasoning_is_audited_and_removed(self):
        self.start([thought(*read(1), reasoning="stray"), read(2)], steps=2, setup=self.config(paths=WRITABLE[:1]))
        row = self.results("thinking")[0]
        self.assertEqual((row["requested"], row["head"]), (False, "stray"))
        self.assertNotIn("reasoning_content", self.saved()["history"][0])

    def test_project_setting(self):
        self.thinking_config(steps=13)
        with self.assertRaisesRegex(ValueError, "think_steps"):
            self.start([read(1)], steps=1, setup=["--project-config", str(self.root / "qwen-project.toml")])


def qwen_like(messages, tools, kwargs, generation):
    """A stand-in template with the Qwen4 shape: the effort is named in the first system line."""
    effort = "off" if kwargs["enable_thinking"] is False else kwargs.get("reasoning_effort", "high")
    text = f"<|im_start|>system\nReasoning effort is set to {effort}.\n" + json.dumps(tools)
    for message in messages:
        reasoning = message.get("reasoning_content", "")
        body = f"<think>{reasoning}</think>" if message["role"] == "assistant" else ""
        text += f"<|im_start|>{message['role']}\n{body}{message.get('content')}<|im_end|>\n"
    if generation:
        text += "<|im_start|>assistant\n<think>" + ("</think>" if effort == "off" else "")
    return text


def tail_only(messages, tools, kwargs, generation):
    """A template where only the generation prompt depends on thinking and reasoning is dropped."""
    text = "<|im_start|>system\n" + json.dumps(tools)
    for message in messages:
        text += f"<|im_start|>{message['role']}\n{message.get('content')}<|im_end|>\n"
    if generation:
        text += "<|im_start|>assistant\n<think>" + ("</think>" if kwargs["enable_thinking"] is False else "")
    return text


class TemplateProbeTests(unittest.TestCase):
    conversation = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
                    {"role": "assistant", "content": "a"}, {"role": "tool", "content": "t"}]

    def test_a_template_that_names_the_effort_up_front_breaks_the_prefix(self):
        report = template_probe.probe(qwen_like, self.conversation, [{"name": "x"}], tokens=len)
        self.assertFalse(report["prefix_stable"])
        self.assertEqual(report["history"]["kind"], "prefix")
        self.assertEqual(report["history"]["first_difference"], len("<|im_start|>system\nReasoning effort is set to "))
        self.assertEqual(report["history"]["prefix_tokens"], report["history"]["first_difference"])
        self.assertEqual(report["past_reasoning"]["kind"], "prefix")

    def test_a_template_that_changes_only_the_generation_prompt_is_stable(self):
        report = template_probe.probe(tail_only, self.conversation, [], tokens=len)
        self.assertTrue(report["prefix_stable"])
        self.assertEqual((report["generation"]["kind"], report["history"]["kind"], report["past_reasoning"]["kind"]),
                         ("tail", "same", "same"))

    def test_compare(self):
        self.assertEqual(template_probe.compare("abc", "abc"), {"kind": "same", "first_difference": 3, "chars": [3, 3]})
        self.assertEqual(template_probe.compare("x" * 100 + "a", "x" * 100 + "b")["kind"], "tail")
        self.assertEqual(template_probe.compare("a" + "x" * 100, "b" + "x" * 100)["kind"], "prefix")


if __name__ == "__main__":
    unittest.main()
