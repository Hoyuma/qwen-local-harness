"""Isolated live trial of the automatic gate over stdio MCP.

Phase "run": create a fresh demo, start the task, let Qwen edit and request the gate,
then run the harness gate and print the diff for the reviewer.
Phase "review": record the reviewer's verdict (given on the command line by the reviewer,
never computed here), finalize and verify.
"""
import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from qwen_local_harness.setup import create_demo

TEST_SOURCE = '''import json, unittest
class Inventory(unittest.TestCase):
    def test_values(self):
        with open("inventory.json", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data, {"warehouse": "North", "retries": 7, "timeout": 12})
'''
CONFIG = '''autonomy = "auto-until-pr"
[write]
paths = ["inventory.json"]
[gate]
command = ["{python}", "-I", "-m", "unittest", "discover", "-s", "tests"]
result = "unittest"
timeout_seconds = 60
max_runs = 3
protected = ["tests/**"]
[review]
max_rejects = 2
'''
OBJECTIVE = ("Edit inventory.json so retries is the integer 7, preserving all other values. "
             "Read before editing. Then call request_behavior and wait for the result. "
             "After a passing result and approval, call finish_task.")


def engine(base):
    props = json.load(urllib.request.urlopen(base + "/props", timeout=5))
    return {"model": props.get("model_alias"), "build": props.get("build_info"),
            "n_ctx": props["default_generation_settings"]["n_ctx"]}


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


async def session(root, work):
    config = json.loads((root / ".mcp.json").read_bytes())["mcpServers"]["qwen_local"]
    server = StdioServerParameters(command=config["command"], args=config["args"], env=config["env"])
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()

            async def call(name, arguments):
                start = time.monotonic()
                with anyio.fail_after(255):
                    result = await client.call_tool(name, arguments)
                data = result.structuredContent
                emit(name, elapsed=round(time.monotonic() - start, 3), result=data)
                if result.isError or data is None:
                    raise RuntimeError(result.content)
                while data.get("status") == "running" and data.get("job_id"):
                    with anyio.fail_after(255):
                        data = (await client.call_tool("job_status", {"job_id": data["job_id"],
                                                                      "wait_seconds": 200})).structuredContent
                    emit("job_status", elapsed=round(time.monotonic() - start, 3), result=data)
                return data
            return await work(call)


def prepare(root):
    create_demo(root, "http://127.0.0.1:8081", None)
    (root / "objective.txt").write_text(OBJECTIVE + "\n", encoding="utf-8")
    (root / "workspace" / "tests").mkdir()
    (root / "workspace" / "tests" / "test_inventory.py").write_text(TEST_SOURCE, encoding="utf-8")
    (root / "qwen-project.toml").write_text(CONFIG, encoding="utf-8")
    mcp = json.loads((root / ".mcp.json").read_bytes())
    env = mcp["mcpServers"]["qwen_local"]["env"]
    for key in ("QWEN_AGENT_WRITE_PATHS", "QWEN_AGENT_BEHAVIOR_PATHS"):
        env.pop(key)
    env["QWEN_PROJECT_CONFIG"] = str(root / "qwen-project.toml")
    (root / ".mcp.json").write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")


async def phase_run(root):
    async def work(call):
        task = await call("run_workspace_task", {"task": OBJECTIVE, "steps": 8})
        task_id = task["task_id"]
        for _ in range(3):
            if task.get("pause_reason") == "gate_requested" or task["status"] != "paused":
                break
            task = await call("resume_workspace_task", {"task_id": task_id, "steps": 6})
        gate = (await call("run_gate", {"task_id": task_id})).get("gate", {})
        (root / "trial.json").write_text(json.dumps({"task_id": task_id, "gate": gate}, indent=2), encoding="utf-8")
        return task_id
    return await session(root, work)


async def phase_review(root, verdict, reasons, tokens):
    trial = json.loads((root / "trial.json").read_text(encoding="utf-8"))
    task_id, sha = trial["task_id"], trial["gate"]["result"]["sha256"]

    async def work(call):
        review = await call("submit_review", {"task_id": task_id, "sha256": sha, "verdict": verdict,
                                              "reasons": reasons, "scope_checked": ["inventory.json diff",
                                              "scope report"], "claude_tokens": tokens})
        if review["review"]["status"] == "approved":
            await call("resume_workspace_task", {"task_id": task_id, "steps": 2, "finalize": True})
        return await call("workspace_task_status", {"task_id": task_id})
    return await session(root, work)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("run", "review"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--verdict", choices=("approve", "reject"))
    parser.add_argument("--reasons")
    parser.add_argument("--claude-tokens", type=int)
    args = parser.parse_args()
    root = args.directory.resolve()
    emit("engine", **engine("http://127.0.0.1:8081"))
    start = time.monotonic()
    if args.phase == "run":
        prepare(root)
        anyio.run(phase_run, root)
    else:
        anyio.run(phase_review, root, args.verdict, args.reasons, args.claude_tokens)
    emit("elapsed", seconds=round(time.monotonic() - start, 1))


if __name__ == "__main__":
    sys.exit(main())
