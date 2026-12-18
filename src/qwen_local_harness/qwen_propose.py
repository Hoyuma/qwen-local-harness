"""Local Qwen connection prototype for llama.cpp (checked with b12973 and b13016)."""
import argparse
import json
import ipaddress
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

def base_url():
    url = os.environ.get("QWEN_BASE_URL", "http://127.0.0.1:8081").rstrip("/")
    parts = urlsplit(url)
    if (parts.scheme != "http" or parts.path or parts.query or parts.fragment
            or parts.username or parts.password or parts.port is None
            or not parts.hostname or not ipaddress.ip_address(parts.hostname).is_loopback):
        raise ValueError("QWEN_BASE_URL requires an HTTP loopback IP and explicit port")
    return url
HTTP = build_opener(ProxyHandler({}))
FIELDS = ("summary", "proposal")
LIMITS = {"summary": 240, "proposal": 12000}
SCHEMA = {
    "type": "object",
    "properties": {key: {"type": "string", "maxLength": LIMITS[key]} for key in FIELDS},
    "required": list(FIELDS),
    "additionalProperties": False,
}
# A tool call written as text. These requests pass no tools, but a model may still write one.
TOOL_CALL_TEXT = re.compile(r"</?tool_call>")
TOOL_CALL_BLOCK = re.compile(r"<tool_call>.*?(?:</tool_call>|$)|</tool_call>", re.S)
TOOL_CALL_NOTICE = ("Your last reply wrote a <tool_call>. No tools are available here. "
                    "Reply with the JSON object only, without <tool_call> tags.")


def open_request(path, payload=None, timeout=15):
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(base_url() + path, data=data, headers={"Content-Type": "application/json"})
    return HTTP.open(request, timeout=timeout)


def request(path, payload=None):
    with open_request(path, payload) as response:
        return json.load(response)


def validate(content):
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj

    obj = json.loads(content, object_pairs_hook=unique_object)
    if type(obj) is not dict or set(obj) != set(FIELDS):
        raise ValueError("unexpected fields")
    if any(type(obj[key]) is not str or not obj[key].strip() or len(obj[key]) > LIMITS[key]
           for key in FIELDS):
        raise ValueError("empty or invalid field")
    return obj


def infer(messages, model, context, effort, budget, timeout, *, seed=42, temperature=0.0, cache_prompt=True,
          retry_tool_call=True):
    """One structured reply. A reply containing <tool_call> text is asked for once more with a notice;
    the result then records the first reply under "tool_call_text". If the second reply still has
    such text, it is removed from the fields and "tool_call_text_removed" is set."""
    kwargs = {"reasoning_effort": effort, "enable_thinking": effort != "off"}
    conversation = {"messages": messages, "chat_template_kwargs": kwargs}
    prompt = request("/apply-template", conversation)["prompt"]
    token_count = len(request("/tokenize", {
        "content": prompt, "add_special": False, "parse_special": True,
    })["tokens"])
    # Reserve a small margin for differences between the helper and generation routes.
    if token_count + budget + 16 > context:
        return {"status": "context_budget", "estimated_input": token_count, "context": context,
                "max_tokens": budget, "hint": "Shorten the input or select a larger context."}

    payload = {
        **conversation, "model": model, "stream": True, "seed": seed, "max_tokens": budget,
        "temperature": temperature, "cache_prompt": cache_prompt,
        "stream_options": {"include_usage": True},
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "proposal", "strict": True, "schema": SCHEMA,
        }},
    }
    started = time.monotonic()
    content = []
    usage = None
    finish = None
    first = None
    completed_stream = False
    with open_request("/v1/chat/completions", payload, timeout) as response:
        for line in response:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                completed_stream = True
                break
            item = json.loads(data)
            if "error" in item:
                raise ValueError(f"stream error: {item['error']}")
            usage = item.get("usage") or usage
            for choice in item["choices"]:
                finish = choice.get("finish_reason") or finish
                delta = choice["delta"]
                if first is None and (delta.get("content") or delta.get("reasoning_content")):
                    first = round(time.monotonic() - started, 3)
                content.append(delta.get("content") or "")
    result = {
        "effort": effort, "estimated_input": token_count, "usage": usage,
        "first_delta_s": first, "seconds": round(time.monotonic() - started, 3),
        "finish": finish, "content_chars": sum(map(len, content)),
    }
    if token_count + budget + 16 > context * 0.8:
        result["context_warning"] = "Input and output budget exceed 80% of the context; consider a larger context."
    if not completed_stream:
        return {**result, "status": "incomplete_stream"}
    text = "".join(content)
    if TOOL_CALL_TEXT.search(text) and retry_tool_call:
        again = infer(messages + [{"role": "user", "content": TOOL_CALL_NOTICE}], model, context, effort,
                      budget, timeout, seed=seed, temperature=temperature, cache_prompt=cache_prompt,
                      retry_tool_call=False)
        first = {**result, "finish": finish, "content": text[:400]}
        return {**again, "tool_call_text": first}
    if finish != "stop":
        return {**result, "status": "length" if finish == "length" else "unexpected_stop"}
    try:
        obj = validate(text)
        if TOOL_CALL_TEXT.search(text):
            obj = {key: TOOL_CALL_BLOCK.sub("", value).strip() for key, value in obj.items()}
            result["tool_call_text_removed"] = True
            if not all(obj.values()):
                raise ValueError("only tool-call text in a field")
        return {**result, "status": "proposal", "result": obj}
    except ValueError as error:
        return {**result, "status": "invalid_output", "error": str(error)}


def wait_for_idle():
    started = time.monotonic()
    for _ in range(20):
        with open_request("/slots", timeout=1) as response:
            slots = json.load(response)
        if slots and all(not slot["is_processing"] for slot in slots):
            return {"slot_idle": True, "check_seconds": round(time.monotonic() - started, 3)}
        time.sleep(0.25)
    return {"slot_idle": False}


def run(args):
    props = request("/props")
    task = (sys.stdin.read() if args.task == "-" else Path(args.task).read_text(encoding="utf-8-sig"))
    messages = [{"role": "user", "content": (
        "Propose a concise solution to the following synthetic development task. "
        "Return exactly one JSON object with summary and proposal strings. "
        "Use one sentence for summary and give a complete proposal. "
        "When giving code, omit Markdown fences.\n\n" + task
    )}]
    params = (messages, props["model_alias"], props["default_generation_settings"]["n_ctx"])
    attempts = [infer(*params, args.effort, args.max_tokens, args.read_timeout)]
    if attempts[0]["status"] == "length" and args.effort != "off":
        attempts.append(infer(*params, "off", args.max_tokens, args.read_timeout))
    return {"status": attempts[-1]["status"], "attempts": attempts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", help="UTF-8 task file, or - for stdin")
    parser.add_argument("--effort", choices=("off", "low", "high"), default="off")
    parser.add_argument("--max-tokens", type=int, choices=range(1, 8193), metavar="1..8192", default=2048)
    parser.add_argument("--read-timeout", type=float, default=180, help="socket inactivity timeout in seconds")
    args = parser.parse_args()
    if not 0 < args.read_timeout <= 600:
        parser.error("--read-timeout must be positive and at most 600")
    try:
        result = run(args)
    except (KeyboardInterrupt, TimeoutError) as error:
        result = {"status": "cancelled" if isinstance(error, KeyboardInterrupt) else "timeout"}
        try:
            result.update(wait_for_idle())
        except (OSError, ValueError, KeyError) as check_error:
            result["slot_check_error"] = str(check_error)
    except HTTPError as error:
        result = {"status": "http_error", "http_status": error.code,
                  "error": error.read(1024).decode(errors="replace")}
    except (OSError, ValueError, KeyError, TypeError) as error:
        result = {"status": "error", "error": str(error)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "proposal" else 1


if __name__ == "__main__":
    sys.exit(main())
