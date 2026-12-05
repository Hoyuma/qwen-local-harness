"""Exercise stdio MCP, the demo's trusted checker and operator acceptance."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from qwen_local_harness import procs
from qwen_local_harness.setup import create_demo, test_demo


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


async def exercise(path, browser_channel, browser):
    create_demo(path, "http://127.0.0.1:8081", browser_channel)
    config = json.loads((path / ".mcp.json").read_bytes())["mcpServers"]["qwen_local"]
    server = StdioServerParameters(command=config["command"], args=config["args"], env=config["env"])
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            emit("tools", names=[tool.name for tool in (await client.list_tools()).tools])

            async def call(name, arguments):
                start = time.monotonic()
                with anyio.fail_after(255):
                    result = await client.call_tool(name, arguments)
                data = result.structuredContent
                emit(name, elapsed=round(time.monotonic() - start, 3), result=data)
                if result.isError or data is None:
                    raise RuntimeError(result.content)
                return data

            assert (await call("status", {}))["status"] == "ok"
            task = (path / "objective.txt").read_text(encoding="utf-8")
            current = await call("run_workspace_task", {"task": task})
            task_id = current["task_id"]
            cli = [sys.executable, "-X", "utf8", "-m", "qwen_local_harness.agent",
                   "--workspace", str(path / "workspace"),
                   "--state", str(path / "sessions" / task_id / "checkpoint.json"), "--resume"]

            def operator(*flags):
                result = procs.run(cli + list(flags), capture_output=True, encoding="utf-8", timeout=20)
                emit("operator", flags=flags, exit_code=result.returncode, output=result.stdout, error=result.stderr)
                result.check_returncode()
                return json.loads(result.stdout)

            for _ in range(5):
                current = await call("workspace_task_status", {"task_id": task_id})
                if current["behavior_request"]:
                    # These four checks inspect a synthetic JSON file and run no model-written code.
                    verdict = test_demo(path, task_id)
                    emit("trusted_demo_test", result=verdict)
                    operator("--behavior-result", verdict["receipt"])
                    if not verdict["failed"]:
                        try_model_finish = await call("resume_workspace_task",
                                                      {"task_id": task_id, "steps": 1, "finalize": True})
                        emit("model_finished_after_pass", finished=try_model_finish["status"] == "completed")
                        assert try_model_finish["status"] == "completed"
                        assert operator("--accept-behavior")["operator_accepted"]
                        assert operator("--verify")["passed"]
                        terminal = await call("resume_workspace_task", {"task_id": task_id})
                        assert terminal["status"] == "operator_accepted"
                        break
                else:
                    if current["changes"]:
                        operator("--request-behavior")
                        continue
                current = await call("resume_workspace_task", {"task_id": task_id})
                if current["status"] not in {"paused", "completed"}:
                    raise RuntimeError(current)
            else:
                raise AssertionError("Demo did not meet the four acceptance checks")
            if browser:
                details = await call("verify_browser_fixture", {})
                emit("browser_result", details=details)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--repeat", type=int, choices=range(1, 6), default=1)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--browser-channel", default=os.environ.get("QWEN_BROWSER_CHANNEL"))
    parameters = parser.parse_args()
    for index in range(parameters.repeat):
        path = parameters.directory.resolve() / f"run-{index + 1}"
        emit("run", index=index + 1)
        anyio.run(exercise, path, parameters.browser_channel, parameters.browser and index == 0)
