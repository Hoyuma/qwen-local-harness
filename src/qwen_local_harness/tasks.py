"""Tasks and jobs without MCP: summaries, progress, listing, stopping and reading audit logs.

The MCP server (mcp_workspace) and the console both call these functions; nothing here imports
the MCP server, and every stop request records who asked for it (actor).
"""
import json
import os
import statistics
import time
import uuid
from pathlib import Path

from . import jobs
from .workspace import atomic_write

ACTORS = ("mcp", "claude", "operator", "console")
STOP_MODES = ("checkpoint", "now")
TAIL_BYTES = 1 << 20     # tail_audit reads at most the last 1 MiB of a log


def checkpoint_summary(state, task_id):
    saved = json.loads(Path(state).read_bytes())
    gate = saved.get("behavior", {})
    auto = saved.get("project", {}).get("autonomy", "manual") != "manual"
    status = "halted" if saved.get("halted") else "interrupted_write" if saved["pending"] else (
        "operator_accepted" if saved.get("operator_accepted") else
        "ready_for_pr" if saved["final"] and auto else
        "completed" if saved["final"] else "paused")
    review_info = {}
    if "flow" in saved and status in ("ready_for_pr", "paused"):
        from . import autogate
        from .workspace import Files
        files = Files(Path(saved["workspace"]))
        flow = saved["flow"]
        if status == "ready_for_pr" and (autogate.guard(files,saved) or not autogate.status(files,saved)["accepted"]):
            status = "stale_approval"
        if status == "paused":
            stage = autogate.stage_needed(files,saved)
            if stage == "plan" and not saved.get("plan"):
                stage = None
            if stage == "implementation" and not gate.get("pending"):
                stage = None
            if not stage and saved.get("pause_reason") == "review_required":
                stage = "result"
            if stage and flow.get(stage,{}).get("verdict") != "reject":
                event = flow.get(stage,{})
                phase = "レビュー待ち"
                if event.get("verdict") == "receive":
                    phase = "レビュー中" if time.time()-event["at"] < 300 else "親の応答未確認"
                review_info = {"review_stage": stage, "review_state": phase,
                               "last_received": event.get("at"), "next_actor": flow.get("parent")}
    return {"status": status, **review_info, "task_id": task_id, "steps": saved["steps"],
            "autonomy": saved.get("project", {}).get("autonomy", "manual"),
            "answer": saved["final"], "pause_reason": saved.get("pause_reason"), "halted": saved.get("halted"),
            "changes": saved.get("changes", []), "compactions": saved["savings"],
            "behavior_request": gate.get("pending"), "behavior_results": gate.get("results", [])[-3:],
            "reviews": saved.get("reviews", [])[-2:]}


def last_action(audit):
    try:
        with Path(audit).open("rb") as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(log.tell() - 8192, 0))
            line = log.read().decode("utf-8", errors="replace").strip().splitlines()[-1]
        event = json.loads(line)
    except (OSError, ValueError, IndexError):
        return None
    result = event.get("result") if isinstance(event.get("result"), dict) else {}
    arguments = event.get("arguments") if isinstance(event.get("arguments"), dict) else {}
    summary = {"name": event.get("name"), "actor": event.get("actor")}
    for key in ("path", "status", "reason", "error", "passed"):
        value = arguments.get(key, result.get(key))
        if value is not None:
            summary[key] = str(value)[:160] if isinstance(value, str) else value
    return summary


def progress(job):
    now = time.time()
    steps = tier = thinking = None
    touched = [job.get("started_at") or job["created_at"]]
    launch = jobs.read_job(Path(job["path"]).with_suffix(".launch")) if job.get("path") else None
    if not job.get("checkpoint"):
        return {"elapsed_seconds": round(now - job["created_at"], 1),
                "seconds_since_progress": round(now - max(touched), 1),
                "host_detached": (launch or {}).get("breakaway")}
    state = Path(job["checkpoint"])
    audit = state.with_suffix(".audit.jsonl")
    try:
        saved = json.loads(state.read_bytes())
        steps, tier, thinking = saved["steps"], saved.get("tier"), saved.get("think_used")
    except (OSError, ValueError, KeyError):
        pass
    for path in (state, audit):
        try:
            touched.append(path.stat().st_mtime)
        except OSError:
            pass
    return {"steps": steps, "step_limit": (job.get("steps_at_start") or 0) + job["steps"] if job.get("uses_model") else None,
            "last_action": last_action(audit), "elapsed_seconds": round(now - job["created_at"], 1),
            "seconds_since_progress": round(now - max(touched), 1),
            "host_detached": (launch or {}).get("breakaway"), "tier": tier, "think_used": thinking}


def view(job, include_diff=False):
    """Shape a job record for a client (the MCP server or the console)."""
    base = {"job_id": job["job_id"], "task_id": job["task_id"], "kind": job["kind"]}
    status = job["status"]
    if status in jobs.ACTIVE:
        return {**base, "status": "running", "job_status": status, "queue_position": job.get("queue_position"), "progress": progress(job)}
    result = job.get("result") or {}
    if status in ("rejected", "failed", "orphaned", "cancelled"):
        return {**base, "status": result.get("status", status), "job_status": status, **{
            key: value for key, value in result.items() if key != "status"}}
    if job["kind"] in ("gate", "review", "prepare") or job["kind"].startswith("runtime"):
        return {**base, "job_status": status, **result,
                **({"stop": job["stop"]} if job.get("stop") else {})}
    state = Path(job["checkpoint"])
    try:
        response = {**base, "job_status": status, **checkpoint_summary(state, job["task_id"])}
    except (OSError, ValueError, KeyError):
        return {**base, "status": "unavailable_task", "job_status": status}
    if job.get("stop"):
        response["stop"] = job["stop"]
    if result.get("status") == "finalize_refused":
        # The finalize preconditions were not met; the task itself is unchanged.
        response.update(status="finalize_refused", task_status=response["status"], checks=result["checks"])
    if include_diff and state.with_suffix(".audit.jsonl").is_file():
        with state.with_suffix(".audit.jsonl").open(encoding="utf-8") as log:
            events = list(map(json.loads, log))
        edits = [event["result"]["diff"] for event in events
                 if event.get("name") in ("edit_file", "edit_file_multi") and isinstance(event.get("result"), dict)
                 and event["result"].get("diff")]
        response["review_diffs"] = [diff[:1500] for diff in edits[-3:]]
        response["review_checks"] = [
            {"tool": event["name"], "arguments": event.get("arguments"), "passed": event["result"].get("passed", False)}
            for event in events if event.get("name") in ("check_file", "git_review", "run_reviewed_command")
        ][-8:]
    return response


def running_job(run_dir):
    holder = jobs._read(Path(run_dir) / "job.lock")
    if holder and jobs.alive(holder):
        return holder
    folder = Path(run_dir) / "jobs"
    if folder.is_dir():
        for path in folder.glob("*.json"):
            job = jobs.refresh(path)
            if job and job["status"] in jobs.ACTIVE:
                return {"job_id": job["job_id"]}
    return None


def task_dir(sessions, task_id):
    """The run directory of a task, checked to be a UUID directly inside sessions."""
    if str(uuid.UUID(task_id)) != task_id:
        raise ValueError("Expected a task UUID")
    sessions = Path(sessions).resolve(strict=True)
    run_dir = sessions / task_id
    if run_dir.resolve() != run_dir or (run_dir / "checkpoint.json").is_symlink():
        raise ValueError("Task files must remain inside the sessions directory")
    return run_dir


def resumable(saved):
    # A missing handoff is never permission to continue a parent-controlled task.
    return (not any(saved.get(k) for k in ("pending", "halted", "final", "operator_accepted", "flow"))
            and not saved.get("behavior", {}).get("pending")
            and saved.get("project", {}).get("autonomy", "manual") == "manual"
            and saved.get("pause_reason") in ("step_budget", "time_budget", "stopped_by_request"))


def describe(folder, saved, found):
    running = next((job for job in found if job["status"] in jobs.ACTIVE), None)
    start = next((job for job in found if job["kind"] == "start"), {})
    row = dict(title=start.get("title"), client=start.get("client"), jobs=len(found),
               archived=(folder / "ARCHIVED").is_file(), running_job=None, last_job=None)
    if found:
        last = found[-1]
        row["last_job"] = {key: last.get(key) for key in ("job_id", "kind", "status", "created_at")}
        row["job_reason"] = (last.get("result") or {}).get("status")
    if running:
        row["running_job"] = {key: running.get(key) for key in ("job_id", "kind", "status", "queue_position")}
        row["running_job"]["progress"] = progress(running)
    row["can_resume"] = bool(saved and resumable(saved) and not running and not row["archived"]
                             and row.get("job_reason") not in ("queue_inputs_changed", "queue_timeout", "cancelled"))
    if not saved and found:
        row["status"] = "waiting" if running else row.get("job_reason") or last["status"]
    return row


def task_jobs(folder):
    records = (jobs.refresh(path) for path in (folder / "jobs").glob("*.json"))
    return sorted((job for job in records if job), key=lambda job: job["created_at"])


def list_tasks(sessions):
    """Include queued starts, which intentionally have no checkpoint yet."""
    rows = []
    for folder in Path(sessions).iterdir():
        try:
            folder = task_dir(sessions, folder.name)
        except (ValueError, OSError):
            continue
        state = folder / "checkpoint.json"
        found = task_jobs(folder)
        if not state.is_file() and not found:
            continue
        saved = {}
        try:
            saved = json.loads(state.read_bytes())
            row = checkpoint_summary(state, folder.name)
            row = {key: row[key] for key in ("status", "task_id", "steps", "autonomy", "pause_reason",
                    "halted", "review_stage", "review_state", "last_received", "next_actor") if key in row}
        except (OSError, ValueError, KeyError):
            row = {"status": "unavailable_task", "task_id": folder.name}
        row.update(describe(folder, saved, found))
        objective = saved.get("objective")
        if not objective and (folder / "objective.txt").is_file():
            objective = (folder / "objective.txt").read_text("utf-8", errors="replace")
        row.update(objective=objective, tier=saved.get("tier"), plan_next=(saved.get("plan") or {}).get("next"))
        row["updated_at"] = max(state.stat().st_mtime if state.exists() else 0,
                                found[-1]["created_at"] if found else 0)
        rows.append(row)
    return sorted(rows, key=lambda row: row["updated_at"], reverse=True)


def stop_task(sessions, task_id, mode, reason, actor, expected_job=None):
    """Stop the task's running job. mode checkpoint asks Qwen to pause at the next step boundary (or
    stops a running gate without a result); mode now kills the job and the commands it started."""
    if mode not in STOP_MODES or not isinstance(reason, str) or not reason.strip() or len(reason) > 600 \
            or actor not in ACTORS:
        return {"status": "invalid_stop_request"}
    try:
        run_dir = task_dir(sessions, task_id)
    except (OSError, ValueError):
        return {"status": "invalid_task_id_or_workspace"}
    state = run_dir / "checkpoint.json"
    holder = jobs._read(run_dir / "job.lock")
    if not holder or not jobs.alive(holder) or (expected_job and holder.get("job_id") != expected_job):
        return {"status": "no_running_job", "task_id": task_id}
    request = {"job_id": holder["job_id"], "mode": mode, "reason": reason.strip(), "actor": actor, "at": time.time()}
    path = run_dir / "jobs" / f"{holder['job_id']}.json"
    # An audit file created before the first checkpoint would invalidate a fresh start.
    if mode == "checkpoint" and not state.exists():
        atomic_write(jobs.stop_path(state), json.dumps(request).encode())
        return {"status":"stop_requested", "task_id":task_id, "job_id":holder["job_id"]}
    with state.with_suffix(".audit.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"name": "stop_requested", "actor": actor, "result": request}, ensure_ascii=False) + "\n")
    if mode == "checkpoint":
        atomic_write(jobs.stop_path(state), json.dumps(request).encode())
        return {"status": "stop_requested", "task_id": task_id, "job_id": holder["job_id"],
                "next": "job_status with wait_seconds to see it pause"}
    # Kill the runner and any gate command it started; keep the task lock until both are gone,
    # so no other operation can touch the workspace while a test is still running.
    left = jobs.stop_now(run_dir, holder)
    if left:
        return {"status": "stop_failed", "task_id": task_id, "job_id": holder["job_id"],
                "still_running": [owner["pid"] for owner in left]}
    job = jobs.read_job(path)
    if job:
        job.update(status="stopped", stop=request, finished_at=time.time())
        jobs.write_job(path, job)
    jobs.release(run_dir / "job.lock", holder)
    return {"status": "stopped", "task_id": task_id, "job_id": holder["job_id"]}


def tail_audit(path, n=50, names=None, actors=None):
    """The last n events of an audit log (JSON lines), oldest first, optionally only those whose
    name or actor is listed. Reads at most the last TAIL_BYTES; unreadable lines are skipped."""
    if type(n) is not int or not 1 <= n <= 1000:
        raise ValueError("n must be an integer from 1 to 1000")
    try:
        with Path(path).open("rb") as log:
            log.seek(0, os.SEEK_END)
            size = log.tell()
            log.seek(max(size - TAIL_BYTES, 0))
            lines = log.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    if size > TAIL_BYTES:
        lines = lines[1:]  # the first line may be cut
    events = []
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or names and event.get("name") not in names \
                or actors and event.get("actor") not in actors:
            continue
        events.append(event)
        if len(events) == n:
            break
    return events[::-1]


def recent_speed(sessions_list, n=20):
    """Median prompt and generation speed of the last n Qwen steps in the newest audit logs, from
    the timings llama.cpp returned; the model is not used."""
    logs = sorted((path for sessions in sessions_list for path in Path(sessions).glob("*/checkpoint.audit.jsonl")),
                  key=lambda path: path.stat().st_mtime, reverse=True)
    rows = []
    for log in logs:
        for event in reversed(tail_audit(log, 200, actors=("qwen",))):
            timings = event.get("timings") or {}
            if timings.get("prompt_per_second") is not None and timings.get("predicted_per_second") is not None:
                rows.append((timings["prompt_per_second"], timings["predicted_per_second"], event.get("at")))
            if len(rows) == n:
                break
        if len(rows) == n:
            break
    if not rows:
        return {"samples": 0}
    return {"samples": len(rows), "prompt_per_second": round(statistics.median(row[0] for row in rows), 1),
            "predicted_per_second": round(statistics.median(row[1] for row in rows), 2),
            "latest_at": max((row[2] for row in rows if row[2]), default=None)}
