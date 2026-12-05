"""Add the bounded workspace tool loop to the validated Qwen stdio server."""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import anyio
from mcp.types import ToolAnnotations
from .qwen_mcp import lock, server
from .workspace import atomic_write



def settings():
    workspace=Path(os.environ["QWEN_AGENT_WORKSPACE"]).resolve(strict=True)
    sessions=Path(os.environ["QWEN_AGENT_SESSIONS"]).resolve(strict=True)
    if not workspace.is_dir() or not sessions.is_dir() or sessions.is_relative_to(workspace):
        raise ValueError("Configure separate workspace and session directories")
    return workspace,sessions


def task_files(task_id):
    if str(uuid.UUID(task_id))!=task_id:
        raise ValueError("Expected a task UUID")
    workspace,sessions=settings()
    run_dir=sessions/task_id
    if run_dir.resolve()!=run_dir or (run_dir/"checkpoint.json").is_symlink():
        raise ValueError("Task files must remain inside the configured sessions directory")
    return workspace,sessions,run_dir/"checkpoint.json"


def checkpoint_summary(state, task_id):
    saved=json.loads(state.read_bytes())
    gate=saved.get("behavior",{})
    status="interrupted_write" if saved["pending"] else (
        "operator_accepted" if saved.get("operator_accepted") else
        "completed" if saved["final"] else "paused")
    return {"status":status,"task_id":task_id,"steps":saved["steps"],
            "answer":saved["final"],"pause_reason":saved.get("pause_reason"),
            "changes":saved.get("changes",[]),"compactions":saved["savings"],
            "behavior_request":gate.get("pending"),"behavior_results":gate.get("results",[])}


async def execute(task_id, workspace, sessions, steps, task=None, finalize=False):
    if not 1<=steps<=12:
        return {"status":"invalid_step_budget"}
    run_dir=sessions/task_id
    state=run_dir/"checkpoint.json"
    cli=[sys.executable,"-X","utf8","-m","qwen_local_harness.agent","--workspace",str(workspace),
         "--state",str(state),"--steps",str(steps),"--turn-seconds","120","--final-compact"]
    async with lock:
        if task is None:
            if not state.is_file():
                return {"status":"unknown_task"}
            cli+=["--resume"]
            if finalize:
                cli.append("--finalize")
        else:
            run_dir.mkdir()
            objective=run_dir/"objective.txt"
            atomic_write(objective,task.encode())
            cli+=["--task",str(objective)]
            if os.environ.get("QWEN_AGENT_PUBLIC_SEARCH")=="1":
                cli.append("--allow-public-search")
            if os.environ.get("QWEN_AGENT_GIT_REVIEW")=="1":
                cli.append("--allow-git-review")
            try:
                allowed=json.loads(os.environ.get("QWEN_AGENT_WRITE_PATHS","[]"))
            except ValueError:
                return {"status":"invalid_write_path_configuration"}
            if not isinstance(allowed,list) or not all(isinstance(path,str) for path in allowed):
                return {"status":"invalid_write_path_configuration"}
            for path in allowed:
                cli.extend(("--write-path",path))
            if not allowed:
                cli.append("--read-only")
            if os.environ.get("QWEN_AGENT_CRITERIA"):
                criteria=Path(os.environ["QWEN_AGENT_CRITERIA"]).resolve(strict=True)
                if criteria.is_relative_to(workspace):
                    return {"status":"criteria_must_be_outside_workspace"}
                cli+=["--criteria",str(criteria)]
            if os.environ.get("QWEN_AGENT_BEHAVIOR_PATHS"):
                paths=json.loads(os.environ["QWEN_AGENT_BEHAVIOR_PATHS"])
                if not isinstance(paths,list) or not paths or not all(isinstance(path,str) for path in paths):
                    return {"status":"invalid_behavior_paths"}
                for path in paths:
                    cli.extend(("--behavior-path",path))
            elif os.environ.get("QWEN_AGENT_BEHAVIOR_PATH"):
                cli+=["--behavior-path",os.environ["QWEN_AGENT_BEHAVIOR_PATH"]]
        try:
            with anyio.fail_after(170):
                result=await anyio.run_process(cli,stdin=subprocess.DEVNULL,check=False)
        except TimeoutError:
            try:
                response=checkpoint_summary(state,task_id)
            except (OSError,ValueError):
                return {"status":"timeout","task_id":task_id}
            response["worker_timeout"]=True
            return response
        if result.returncode:
            return {"status":"worker_error","task_id":task_id,
                    "diagnostic":result.stderr.decode(errors="replace")[-800:]}
        response=checkpoint_summary(state,task_id)
        if os.environ.get("QWEN_AGENT_INCLUDE_DIFF")=="1" and state.with_suffix(".audit.jsonl").is_file():
            with state.with_suffix(".audit.jsonl").open(encoding="utf-8") as log:
                events=list(map(json.loads,log))
            edits=[event["result"]["diff"] for event in events
                   if event["name"]=="edit_file" and event["result"].get("diff")]
            response["review_diffs"]=[diff[:1500] for diff in edits[-3:]]
            response["review_checks"]=[
                {"tool":event["name"],"arguments":event["arguments"],"passed":event["result"].get("passed",False)}
                for event in events if event["name"] in ("check_file","git_review","run_reviewed_command")
            ][-8:]
        return response


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=True))
async def run_workspace_task(task: str, steps: int = 3) -> dict[str, Any]:
    """Run Qwen against the operator-selected scratch workspace. May create or edit text files."""
    if not task.strip() or len(task)>12000:
        return {"status":"invalid_task"}
    try:
        workspace,sessions=settings()
    except (OSError,ValueError,KeyError):
        return {"status":"workspace_not_configured"}
    return await execute(str(uuid.uuid4()),workspace,sessions,steps,task)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=True))
async def resume_workspace_task(task_id: str, steps: int = 3, finalize: bool = False) -> dict[str, Any]:
    """Continue a previous task. After the operator records a pass, finalize restricts Qwen to finish_task."""
    try:
        workspace,sessions,_=task_files(task_id)
    except (OSError,ValueError,KeyError):
        return {"status":"invalid_task_id_or_workspace"}
    return await execute(task_id,workspace,sessions,steps,finalize=finalize)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
async def workspace_task_status(task_id: str) -> dict[str, Any]:
    """Read the last saved checkpoint without running Qwen. A saved verdict can become stale after edits."""
    try:
        _,_,state=task_files(task_id)
        return checkpoint_summary(state,task_id)
    except (OSError,ValueError,KeyError):
        return {"status":"unavailable_task"}


if __name__=="__main__":
    server.run(transport="stdio")
