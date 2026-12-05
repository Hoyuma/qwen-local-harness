"""Add the bounded workspace tool loop to the validated Qwen stdio server.

Every operation runs as a detached background job (see jobs.py). Tools wait up to
wait_seconds for the job and otherwise return {status: "running", job_id}; job_status
long-polls the same job and reports progress, and task_stop stops it.
"""
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import anyio
from mcp.types import ToolAnnotations
from . import jobs, project, runtime
from .qwen_mcp import server
from .workspace import atomic_write

MAX_WAIT = 230
DEFAULT_JOB_SECONDS = 600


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
    auto=saved.get("project",{}).get("autonomy","manual")!="manual"
    status="halted" if saved.get("halted") else "interrupted_write" if saved["pending"] else (
        "operator_accepted" if saved.get("operator_accepted") else
        "ready_for_pr" if saved["final"] and auto else
        "completed" if saved["final"] else "paused")
    return {"status":status,"task_id":task_id,"steps":saved["steps"],
            "autonomy":saved.get("project",{}).get("autonomy","manual"),
            "answer":saved["final"],"pause_reason":saved.get("pause_reason"),"halted":saved.get("halted"),
            "changes":saved.get("changes",[]),"compactions":saved["savings"],
            "behavior_request":gate.get("pending"),"behavior_results":gate.get("results",[])[-3:],
            "reviews":saved.get("reviews",[])[-2:]}


def job_seconds(workspace):
    config=os.environ.get("QWEN_PROJECT_CONFIG")
    if config:
        return project.load(config,workspace)["limits"]["max_job_minutes"]*60
    return DEFAULT_JOB_SECONDS


def last_action(audit):
    try:
        with audit.open("rb") as log:
            log.seek(0,os.SEEK_END)
            log.seek(max(log.tell()-8192,0))
            line=log.read().decode("utf-8",errors="replace").strip().splitlines()[-1]
        event=json.loads(line)
    except (OSError,ValueError,IndexError):
        return None
    result=event.get("result") if isinstance(event.get("result"),dict) else {}
    arguments=event.get("arguments") if isinstance(event.get("arguments"),dict) else {}
    summary={"name":event.get("name"),"actor":event.get("actor")}
    for key in ("path","status","reason","error","passed"):
        value=arguments.get(key,result.get(key))
        if value is not None:
            summary[key]=str(value)[:160] if isinstance(value,str) else value
    return summary


def progress(job):
    now=time.time()
    steps=tier=thinking=None
    touched=[job.get("started_at") or job["created_at"]]
    launch=jobs.read_job(Path(job["path"]).with_suffix(".launch")) if job.get("path") else None
    if not job.get("checkpoint"):
        return {"elapsed_seconds":round(now-job["created_at"],1),"seconds_since_progress":round(now-max(touched),1),
                "host_detached":(launch or {}).get("breakaway")}
    state=Path(job["checkpoint"])
    audit=state.with_suffix(".audit.jsonl")
    try:
        saved=json.loads(state.read_bytes())
        steps,tier,thinking=saved["steps"],saved.get("tier"),saved.get("think_used")
    except (OSError,ValueError,KeyError):
        pass
    for path in (state,audit):
        try:
            touched.append(path.stat().st_mtime)
        except OSError:
            pass
    return {"steps":steps,"step_limit":(job.get("steps_at_start") or 0)+job["steps"] if job.get("uses_model") else None,
            "last_action":last_action(audit),"elapsed_seconds":round(now-job["created_at"],1),
            "seconds_since_progress":round(now-max(touched),1),
            "host_detached":(launch or {}).get("breakaway"),"tier":tier,"think_used":thinking}


def view(job):
    """Shape a job record for the MCP client."""
    base={"job_id":job["job_id"],"task_id":job["task_id"],"kind":job["kind"]}
    status=job["status"]
    if status in ("starting","running"):
        return {**base,"status":"running","job_status":status,"progress":progress(job)}
    result=job.get("result") or {}
    if status in ("rejected","failed","orphaned"):
        return {**base,"status":result.get("status",status),"job_status":status,**{
            key:value for key,value in result.items() if key!="status"}}
    if job["kind"] in ("gate","review") or job["kind"].startswith("runtime"):
        return {**base,"job_status":status,**result,
                **({"stop":job["stop"]} if job.get("stop") else {})}
    state=Path(job["checkpoint"])
    try:
        response={**base,"job_status":status,**checkpoint_summary(state,job["task_id"])}
    except (OSError,ValueError,KeyError):
        return {**base,"status":"unavailable_task","job_status":status}
    if job.get("stop"):
        response["stop"]=job["stop"]
    if result.get("status")=="finalize_refused":
        # The finalize preconditions were not met; the task itself is unchanged.
        response.update(status="finalize_refused",task_status=response["status"],checks=result["checks"])
    if os.environ.get("QWEN_AGENT_INCLUDE_DIFF")=="1" and state.with_suffix(".audit.jsonl").is_file():
        with state.with_suffix(".audit.jsonl").open(encoding="utf-8") as log:
            events=list(map(json.loads,log))
        edits=[event["result"]["diff"] for event in events
               if event.get("name") in ("edit_file","edit_file_multi") and isinstance(event.get("result"),dict)
               and event["result"].get("diff")]
        response["review_diffs"]=[diff[:1500] for diff in edits[-3:]]
        response["review_checks"]=[
            {"tool":event["name"],"arguments":event.get("arguments"),"passed":event["result"].get("passed",False)}
            for event in events if event.get("name") in ("check_file","git_review","run_reviewed_command")
        ][-8:]
    return response


async def wait(path, seconds):
    deadline=time.monotonic()+seconds
    while True:
        job=jobs.refresh(path)
        if job is None:
            return {"status":"unknown_job"}
        if job["status"] not in ("starting","running") or time.monotonic()>=deadline:
            return view(job)
        await anyio.sleep(min(0.25,max(deadline-time.monotonic(),0)))


def running_job(run_dir):
    holder=jobs._read(run_dir/"job.lock")
    if holder and jobs.alive(holder):
        return holder
    folder=run_dir/"jobs"
    if folder.is_dir():
        for path in folder.glob("*.json"):
            job=jobs.refresh(path)
            if job and job["status"] in ("starting","running"):
                return {"job_id":job["job_id"]}
    return None


async def execute(task_id, workspace, sessions, steps, wait_seconds, task=None, finalize=False, operation=None):
    if operation is None and not 1<=steps<=40:
        return {"status":"invalid_step_budget"}
    if not 0<=wait_seconds<=MAX_WAIT:
        return {"status":"invalid_wait_seconds","max":MAX_WAIT}
    run_dir=sessions/task_id
    state=run_dir/"checkpoint.json"
    try:
        seconds=job_seconds(workspace)
    except (OSError,ValueError) as error:
        return {"status":"invalid_project_config","error":str(error)}
    argv=["--workspace",str(workspace),"--state",str(state),"--steps",str(steps),
          "--turn-seconds",str(seconds)]
    steps_at_start=0
    if task is None:
        if not state.is_file():
            return {"status":"unknown_task"}
        if busy:=running_job(run_dir):
            return {"status":"task_busy","task_id":task_id,"running_job_id":busy.get("job_id")}
        try:
            steps_at_start=json.loads(state.read_bytes())["steps"]
        except (OSError,ValueError,KeyError):
            pass
        argv.append("--resume")
        if finalize:
            argv.append("--finalize")
        if operation:
            argv+=operation
    else:
        run_dir.mkdir()
        objective=run_dir/"objective.txt"
        atomic_write(objective,task.encode())
        argv+=["--task",str(objective)]
        if os.environ.get("QWEN_AGENT_PUBLIC_SEARCH")=="1":
            argv.append("--allow-public-search")
        if os.environ.get("QWEN_AGENT_GIT_REVIEW")=="1":
            argv.append("--allow-git-review")
        config=os.environ.get("QWEN_PROJECT_CONFIG")
        if config:
            argv+=["--project-config",config]
        else:
            try:
                allowed=json.loads(os.environ.get("QWEN_AGENT_WRITE_PATHS","[]"))
            except ValueError:
                return {"status":"invalid_write_path_configuration"}
            if not isinstance(allowed,list) or not all(isinstance(path,str) for path in allowed):
                return {"status":"invalid_write_path_configuration"}
            for path in allowed:
                argv.extend(("--write-path",path))
            if not allowed:
                argv.append("--read-only")
        if os.environ.get("QWEN_AGENT_CRITERIA"):
            criteria=Path(os.environ["QWEN_AGENT_CRITERIA"]).resolve(strict=True)
            if criteria.is_relative_to(workspace):
                return {"status":"criteria_must_be_outside_workspace"}
            argv+=["--criteria",str(criteria)]
        if not config:
            if os.environ.get("QWEN_AGENT_BEHAVIOR_PATHS"):
                paths=json.loads(os.environ["QWEN_AGENT_BEHAVIOR_PATHS"])
                if not isinstance(paths,list) or not paths or not all(isinstance(path,str) for path in paths):
                    return {"status":"invalid_behavior_paths"}
                for path in paths:
                    argv.extend(("--behavior-path",path))
            elif os.environ.get("QWEN_AGENT_BEHAVIOR_PATH"):
                argv+=["--behavior-path",os.environ["QWEN_AGENT_BEHAVIOR_PATH"]]
    kind="gate" if operation and operation[0]=="--run-gate" else "review" if operation else (
        "finalize" if finalize else "start" if task is not None else "resume")
    job,path=jobs.start(run_dir,kind,argv,uses_model=operation is None,
                        extra={"checkpoint":str(state),"steps":steps,"steps_at_start":steps_at_start})
    return await wait(path,wait_seconds)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=True))
async def run_workspace_task(task: str, steps: int = 3, wait_seconds: int = 200) -> dict[str, Any]:
    """Start Qwen on the operator-selected workspace. May create or edit text files.
    Waits up to wait_seconds (0-230); if still running, returns status running with a job_id
    to pass to job_status."""
    if not task.strip() or len(task)>12000:
        return {"status":"invalid_task"}
    try:
        workspace,sessions=settings()
    except (OSError,ValueError,KeyError):
        return {"status":"workspace_not_configured"}
    return await execute(str(uuid.uuid4()),workspace,sessions,steps,wait_seconds,task)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=True))
async def resume_workspace_task(task_id: str, steps: int = 3, finalize: bool = False,
                                wait_seconds: int = 200) -> dict[str, Any]:
    """Continue a previous task. After the gate passes, finalize restricts Qwen to finish_task.
    If the finalize preconditions are not met it returns status finalize_refused with each check.
    Waits up to wait_seconds (0-230); otherwise returns a job_id for job_status."""
    try:
        workspace,sessions,_=task_files(task_id)
    except (OSError,ValueError,KeyError):
        return {"status":"invalid_task_id_or_workspace"}
    return await execute(task_id,workspace,sessions,steps,wait_seconds,finalize=finalize)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False))
async def run_gate(task_id: str, wait_seconds: int = 200) -> dict[str, Any]:
    """Run the operator's fixed test command (from qwen-project.toml) on the task's current source.
    The harness records the outcome; callers cannot choose the command or supply results.
    Returns the result, a deterministic scope report and the diff to review.
    Waits up to wait_seconds (0-230); otherwise returns a job_id for job_status."""
    try:
        workspace,sessions,_=task_files(task_id)
    except (OSError,ValueError,KeyError):
        return {"status":"invalid_task_id_or_workspace"}
    return await execute(task_id,workspace,sessions,1,wait_seconds,operation=["--run-gate"])


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False))
async def submit_review(task_id: str, sha256: str, verdict: str, reasons: str,
                        scope_checked: list[str] | None = None, claude_tokens: int | None = None) -> dict[str, Any]:
    """Record your review of the harness-tested snapshot: verdict is approve or reject.
    sha256 must be the tested snapshot from run_gate. reasons (<=1200 chars) is required;
    on reject it is passed to Qwen as revision guidance. scope_checked lists what you inspected."""
    try:
        workspace,sessions,_=task_files(task_id)
    except (OSError,ValueError,KeyError):
        return {"status":"invalid_task_id_or_workspace"}
    review={"sha256":sha256,"verdict":verdict,"reasons":reasons,"scope_checked":scope_checked or []}
    if claude_tokens is not None:
        review["claude_tokens"]=claude_tokens
    path=sessions/task_id/f"review-{uuid.uuid4()}.json"
    atomic_write(path,json.dumps(review,ensure_ascii=False).encode())
    return await execute(task_id,workspace,sessions,1,MAX_WAIT,operation=["--review",str(path)])


def find_job(job_id):
    if str(uuid.UUID(job_id))!=job_id:
        raise ValueError("Expected a job UUID")
    folders=[]
    try:
        folders.append(settings()[1])
    except (OSError,ValueError,KeyError):
        pass
    if os.environ.get("QWEN_RUNTIME_CONFIG"):
        folders.append(runtime.paths(runtime.load(os.environ["QWEN_RUNTIME_CONFIG"]))[2])
    for folder in folders:
        for path in [*folder.glob(f"*/jobs/{job_id}.json"),*folder.glob(f"jobs/{job_id}.json")]:
            if path.resolve().is_relative_to(folder.resolve()):
                return path
    raise ValueError("Unknown job")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
async def job_status(job_id: str, wait_seconds: int = 0) -> dict[str, Any]:
    """Report a background job. Waits up to wait_seconds (0-230) for it to finish, then returns
    the result, or status running with progress (steps, step_limit, last_action, elapsed_seconds,
    seconds_since_progress)."""
    if not 0<=wait_seconds<=MAX_WAIT:
        return {"status":"invalid_wait_seconds","max":MAX_WAIT}
    try:
        path=find_job(job_id)
    except (OSError,ValueError,KeyError):
        return {"status":"unknown_job"}
    return await wait(path,wait_seconds)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=True,openWorldHint=False))
async def task_stop(task_id: str, reason: str, mode: str = "checkpoint") -> dict[str, Any]:
    """Stop the task's running job. mode checkpoint (default) lets Qwen save at the next step
    boundary (resume later) or stops a running gate without recording a result; mode now kills
    the job immediately (an interrupted write then needs operator inspection). reason is required."""
    if mode not in ("checkpoint","now") or not reason.strip() or len(reason)>600:
        return {"status":"invalid_stop_request"}
    try:
        _,sessions,state=task_files(task_id)
    except (OSError,ValueError,KeyError):
        return {"status":"invalid_task_id_or_workspace"}
    run_dir=sessions/task_id
    holder=jobs._read(run_dir/"job.lock")
    if not holder or not jobs.alive(holder):
        return {"status":"no_running_job","task_id":task_id}
    request={"mode":mode,"reason":reason.strip(),"actor":"claude","at":time.time()}
    path=run_dir/"jobs"/f"{holder['job_id']}.json"
    audit=state.with_suffix(".audit.jsonl")
    with audit.open("a",encoding="utf-8") as log:
        log.write(json.dumps({"name":"stop_requested","actor":"claude","result":request},ensure_ascii=False)+"\n")
    if mode=="checkpoint":
        atomic_write(jobs.stop_path(state),json.dumps(request).encode())
        return {"status":"stop_requested","task_id":task_id,"job_id":holder["job_id"],
                "next":"job_status with wait_seconds to see it pause"}
    # Kill the runner and any gate command it started; keep the task lock until both are gone,
    # so no other operation can touch the workspace while a test is still running.
    left=jobs.stop_now(run_dir,holder)
    if left:
        return {"status":"stop_failed","task_id":task_id,"job_id":holder["job_id"],
                "still_running":[owner["pid"] for owner in left]}
    job=jobs.read_job(path)
    if job:
        job.update(status="stopped",stop=request,finished_at=time.time())
        jobs.write_job(path,job)
    jobs.release(run_dir/"job.lock",holder)
    return {"status":"stopped","task_id":task_id,"job_id":holder["job_id"]}


@server.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
async def workspace_task_status(task_id: str) -> dict[str, Any]:
    """Read the last saved checkpoint without running Qwen. A saved verdict can become stale after edits."""
    try:
        _,sessions,state=task_files(task_id)
        summary=checkpoint_summary(state,task_id)
    except (OSError,ValueError,KeyError):
        return {"status":"unavailable_task"}
    if busy:=running_job(sessions/task_id):
        summary["running_job_id"]=busy.get("job_id")
    return summary


def runtime_config():
    return runtime.load(os.environ["QWEN_RUNTIME_CONFIG"])


async def runtime_job(command, arguments, wait_seconds):
    if not 0<=wait_seconds<=MAX_WAIT:
        return {"status":"invalid_wait_seconds","max":MAX_WAIT}
    try:
        cfg=runtime_config()
    except (OSError,ValueError,KeyError) as error:
        return {"status":"runtime_not_configured","error":str(error)}
    argv=[command,"--config",cfg["path"],"--actor","claude",*arguments]
    if os.environ.get("QWEN_PROJECT_CONFIG"):
        argv+=["--project",os.environ["QWEN_PROJECT_CONFIG"]]
    _,_,folder=runtime.paths(cfg)
    _,path=jobs.start(folder,"runtime-"+command,argv,uses_model=False,extra={"module":"runtime"})
    return await wait(path,wait_seconds)


def override_args(overrides):
    if overrides is None:
        return []
    if not isinstance(overrides,dict) or not all(key in runtime.TUNABLE and type(value) is int
                                                 for key,value in overrides.items()):
        raise ValueError("overrides accepts integer "+", ".join(runtime.TUNABLE))
    return [item for key,value in overrides.items() for item in ("--set",f"{key}={value}")]


@server.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
async def runtime_status() -> dict[str, Any]:
    """Report the local llama.cpp server: running or not, started by the harness or externally,
    the values it actually applied (/props: n_ctx, model, build), VRAM, the GPU owner and the last change."""
    try:
        cfg=runtime_config()
    except (OSError,ValueError,KeyError) as error:
        return {"status":"runtime_not_configured","error":str(error)}
    return await anyio.to_thread.run_sync(runtime.status,cfg)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
async def runtime_profiles() -> dict[str, Any]:
    """List the operator's server profiles, which profiles and value ranges the project lets you choose,
    the current settings and the restart rate limit."""
    try:
        cfg=runtime_config()
        allowed=runtime.allowance(os.environ.get("QWEN_PROJECT_CONFIG"))
    except (OSError,ValueError,KeyError) as error:
        return {"status":"runtime_not_configured","error":str(error)}
    return runtime.profiles(cfg,allowed)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False))
async def runtime_start(profile: str, reason: str, overrides: dict[str, int] | None = None,
                        wait_seconds: int = 200) -> dict[str, Any]:
    """Start the server with an allowed profile (optionally overriding ctx, batch, ubatch, n_cpu_moe,
    parallel within the project's ranges). Refused unless the GPU owner file names the harness.
    reason is required and audited."""
    try:
        extra=override_args(overrides)
    except ValueError as error:
        return {"status":"invalid_overrides","error":str(error)}
    return await runtime_job("start",["--profile",profile,"--reason",reason,*extra],wait_seconds)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=True,openWorldHint=False))
async def runtime_stop(reason: str, pause_jobs: bool = False, wait_seconds: int = 200) -> dict[str, Any]:
    """Stop a server that the harness started. External servers are refused. With pause_jobs, running
    Qwen jobs are first asked to pause at a checkpoint; otherwise a running job returns model_busy."""
    return await runtime_job("stop",["--reason",reason,*(["--pause-jobs"] if pause_jobs else [])],wait_seconds)


@server.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=True,openWorldHint=False))
async def runtime_reconfigure(reason: str, profile: str | None = None, overrides: dict[str, int] | None = None,
                              benchmark: bool = False, wait_seconds: int = 200) -> dict[str, Any]:
    """Restart the server with another allowed profile or values (for example a larger ctx when inputs
    approach 80% of the context). Running Qwen jobs pause at a checkpoint first and are listed in
    paused_tasks for you to resume. Applied values are verified via /props; on failure the previous
    settings are restored (rolled_back). Rate limited. benchmark measures speed before and after.
    reason is required and audited."""
    try:
        extra=override_args(overrides)
    except ValueError as error:
        return {"status":"invalid_overrides","error":str(error)}
    arguments=["--reason",reason,*extra,*(["--profile",profile] if profile else []),
               *(["--benchmark"] if benchmark else [])]
    return await runtime_job("reconfigure",arguments,wait_seconds)


if __name__=="__main__":
    server.run(transport="stdio")
