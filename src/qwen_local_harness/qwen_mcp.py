"""Optional local stdio adapter for the Qwen proposal CLI."""
import json
import subprocess
import sys
from typing import Any

import anyio
from .qwen_propose import request
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

server = FastMCP("Local Qwen proposals")
lock = anyio.Lock()


@server.tool(annotations=ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, openWorldHint=False,
))
async def propose(task: str) -> dict[str, Any]:
    """Ask the local model for a proposal for a self-contained synthetic coding task."""
    if not task.strip() or len(task) > 24000:
        return {"status": "invalid_task", "error": "Task must contain 1 to 24000 characters."}
    async with lock:
        try:
            with anyio.fail_after(240):
                process = await anyio.run_process(
                    [sys.executable, "-X", "utf8", "-m", "qwen_local_harness.qwen_propose", "-"],
                    input=task.encode("utf-8"), check=False,
                )
        except TimeoutError:
            return {"status": "timeout"}
        try:
            return json.loads(process.stdout)
        except ValueError:
            return {"status": "worker_error", "exit_code": process.returncode}


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
async def status() -> dict[str, Any]:
    """Get the local Qwen model and engine status."""
    try:
        health = await anyio.to_thread.run_sync(request, "/health")
        props = await anyio.to_thread.run_sync(request, "/props")
        return {"status": health["status"], "model": props["model_alias"], "engine": props["build_info"],
                "context": props["default_generation_settings"]["n_ctx"]}
    except (OSError, ValueError, KeyError) as exc:
        return {"status": "unavailable", "error": str(exc)}


async def run_fixture(module: str) -> dict[str, Any]:
    async with lock:
        try:
            with anyio.fail_after(150):
                result = await anyio.run_process(
                    [sys.executable, "-X", "utf8", "-m", f"qwen_local_harness.{module}"],
                    stdin=subprocess.DEVNULL, check=False,
                )
        except TimeoutError:
            return {"status": "timeout"}
    if result.returncode != 0:
        return {"status": "worker_error", "exit_code": result.returncode,
                "diagnostic": result.stderr.decode(errors="replace")[-1200:]}
    try:
        return json.loads(result.stdout)
    except ValueError:
        return {"status": "invalid_worker_output"}


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
async def verify_browser_fixture() -> dict[str, Any]:
    """Ask Qwen to solve the fixed synthetic Playwright shipping-code task in a new offline browser page."""
    return await run_fixture("browser_fixture")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
async def verify_repair_fixture() -> dict[str, Any]:
    """Ask Qwen to repair the fixed CPython leap-year expression and test the result."""
    return await run_fixture("repair_fixture")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True))
async def verify_research_fixture() -> dict[str, Any]:
    """Run Qwen on a fixed public Playwright Issue search, temporary report and reviewed SHA-256 command."""
    return await run_fixture("research_fixture")


if __name__ == "__main__":
    server.run(transport="stdio")
