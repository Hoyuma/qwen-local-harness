"""Check whether turning thinking on for one step keeps the prompt prefix (and its cache).

Usage (needs a running llama-server; QWEN_BASE_URL, default http://127.0.0.1:8081):

    python -m qwen_local_harness.template_probe <trial dir or checkpoint.json> --out <dir>

The same steps work for any model: the chat template is taken from the running server's /props,
saved next to the report with its SHA-256, and every check renders through /apply-template. The
conversation is a real checkpoint, rendered with the harness's own tool list.

Checks (each reports the first differing character, the tokens before it and the context there):
  generation       the whole conversation with the generation prompt, thinking off vs on
  history          the same without the generation prompt: are the earlier turns rendered the same?
  past_reasoning   thinking off, the last assistant turn with and without reasoning_content
  thinking_turn    thinking on, the same: does a kept reasoning text change what follows?
A check is "same" when the renderings are identical, "tail" when they differ only within the
last TAIL_CHARS characters (the generation prompt), and "prefix" otherwise: then a thinking
step reprocesses everything after the first difference, and so does the step after it.
"""
import argparse
import hashlib
import json
import pathlib
import sys

from . import agent

TAIL_CHARS = 64
PROBE_REASONING = "The probe's reasoning text."


def first_difference(a, b):
    return next((index for index, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))


def compare(a, b, tokens=None):
    """Where two renderings diverge. `tokens(text)` counts tokens of the common prefix when given."""
    index = first_difference(a, b)
    if a == b:
        kind = "same"
    elif index >= min(len(a), len(b)) - TAIL_CHARS:
        kind = "tail"
    else:
        kind = "prefix"
    row = {"kind": kind, "first_difference": index, "chars": [len(a), len(b)]}
    if kind != "same":
        row["context"] = [a[max(0, index - 80):index + 80], b[max(0, index - 80):index + 80]]
    if tokens and kind != "same":
        row["prefix_tokens"] = tokens(a[:index])
        row["total_tokens"] = [tokens(a), tokens(b)]
    return row


def with_reasoning(conversation):
    """The conversation with reasoning_content on its last assistant turn, or None without one."""
    last = max((i for i, m in enumerate(conversation) if m["role"] == "assistant"), default=None)
    if last is None:
        return None
    changed = [dict(m) for m in conversation]
    changed[last]["reasoning_content"] = PROBE_REASONING
    return changed


def probe(render, conversation, tools, tokens=None):
    """render(messages, tools, kwargs, generation) -> prompt text. Returns the report rows."""
    off, on = agent.KWARGS, agent.THINK_KWARGS
    report = {"kwargs": {"off": off, "on": on}}
    report["generation"] = compare(render(conversation, tools, off, True), render(conversation, tools, on, True), tokens)
    report["history"] = compare(render(conversation, tools, off, False), render(conversation, tools, on, False), tokens)
    reasoned = with_reasoning(conversation)
    if reasoned is not None:
        report["past_reasoning"] = compare(render(conversation, tools, off, True), render(reasoned, tools, off, True), tokens)
        report["thinking_turn"] = compare(render(conversation, tools, on, True), render(reasoned, tools, on, True), tokens)
    kinds = [row["kind"] for key, row in report.items() if isinstance(row, dict) and "kind" in row]
    report["prefix_stable"] = report["history"]["kind"] == "same" and report["generation"]["kind"] != "prefix"
    report["kinds"] = kinds
    return report


def load_checkpoint(path):
    path = pathlib.Path(path)
    if path.is_dir():
        path = next(path.glob("sessions/*/checkpoint.json"), None) or next(path.rglob("checkpoint.json"))
    return path, json.loads(path.read_bytes())


def server_render(messages, tools, kwargs, generation):
    body = {"messages": messages, "tools": tools, "chat_template_kwargs": kwargs,
            "add_generation_prompt": generation}
    return agent.request("/apply-template", body)["prompt"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("checkpoint", help="a trial directory (sessions/*/checkpoint.json) or a checkpoint.json")
    parser.add_argument("--out", required=True, help="directory for report.json, report.txt and the template")
    args = parser.parse_args(argv)
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    source, state = load_checkpoint(args.checkpoint)
    props = agent.request("/props")
    template = props.get("chat_template") or ""
    digest = hashlib.sha256(template.encode("utf-8")).hexdigest()
    (out / f"chat_template-{digest[:12]}.jinja").write_text(template, encoding="utf-8")
    conversation = agent.messages(state)
    tools = agent.schema(state.get("public_search", False), state.get("git_review", False),
                         bool(state.get("behavior")), agent.self_test_enabled(state))
    # The server may ignore add_generation_prompt; then "history" compares full prompts and says so.
    honoured = server_render(conversation, tools, agent.KWARGS, False) != server_render(conversation, tools, agent.KWARGS, True)
    report = probe(server_render, conversation, tools, agent.text_tokens)
    report.update({"checkpoint": str(source), "messages": len(conversation),
                   "model": props.get("model_alias"), "model_path": props.get("model_path"),
                   "build": props.get("build_info"), "template_sha256": digest,
                   "add_generation_prompt_honoured": honoured})
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"model {report['model']}  build {report['build']}  template {digest[:12]}",
             f"checkpoint {source}  messages {len(conversation)}  add_generation_prompt honoured: {honoured}"]
    for key in ("generation", "history", "past_reasoning", "thinking_turn"):
        if key in report:
            row = report[key]
            lines.append(f"{key:15} {row['kind']:6} first difference at char {row['first_difference']} of {row['chars']}"
                         + (f", {row['prefix_tokens']} tokens before it of {row['total_tokens']}" if "prefix_tokens" in row else ""))
            if "context" in row:
                lines += [f"    off/without >>> {row['context'][0]!r}", f"    on/with     >>> {row['context'][1]!r}"]
    lines.append(f"prefix stable when thinking is switched for one step: {report['prefix_stable']}")
    (out / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0 if report["prefix_stable"] else 1


if __name__ == "__main__":
    sys.exit(main())
