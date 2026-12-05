"""Drive live trials A and B (prepared by live_trials.py) over stdio MCP, logging every call.

The reviewer's verdicts are given on the command line by the reviewer after reading the printed
diff; this script never decides them. Events go to <dir>/events.jsonl with wall-clock times.

  start  DIR [--stop-after S]       run Qwen until the gate request, then run the gate and print the diff
                                    (--stop-after: trial B, task_stop(checkpoint) once S seconds and 5 steps passed)
  review DIR --verdict V --reasons  record the review; approve -> finalize, reject -> resume, gate, print diff
  gate   DIR [--stop-now-after S]   run the gate again (trial B3: task_stop(now) during it first)
"""
import argparse
import json
import time
import urllib.request
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class Trial:
    def __init__(self, root):
        self.root = root
        self.log = root / "events.jsonl"
        self.state_file = root / "trial.json"
        self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}

    def save(self):
        self.state_file.write_text(json.dumps(self.state, indent=2), encoding="utf-8")

    def emit(self, event, **fields):
        record = {"event": event, "at": time.time(), **fields}
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        result = fields.get("result") or {}
        brief = {key: result.get(key) for key in ("status", "job_status", "pause_reason", "steps") if key in result}
        gate = result.get("gate") or {}
        if gate:
            brief["gate"] = gate.get("status")
            brief["sha256"] = (gate.get("result") or {}).get("sha256") or gate.get("sha256")
        if "progress" in result:
            brief["progress"] = {k: result["progress"].get(k) for k in ("steps", "elapsed_seconds", "last_action")}
        print(event, fields.get("elapsed"), json.dumps(brief, ensure_ascii=False), flush=True)
        if gate.get("diff") is not None:
            print("SCOPE", json.dumps(gate.get("scope")), "\nDIFF\n" + gate["diff"], flush=True)


async def session(trial, work):
    config = json.loads((trial.root / ".mcp.json").read_bytes())["mcpServers"]["qwen_local"]
    server = StdioServerParameters(command=config["command"], args=config["args"], env=config["env"])
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()

            async def call(name, arguments, follow=True):
                start = time.monotonic()
                with anyio.fail_after(255):
                    result = await client.call_tool(name, arguments)
                data = result.structuredContent
                trial.emit(name, elapsed=round(time.monotonic() - start, 3), result=data, arguments=arguments)
                if result.isError or data is None:
                    raise RuntimeError(result.content)
                while follow and data.get("status") == "running" and data.get("job_id"):
                    data = await call("job_status", {"job_id": data["job_id"], "wait_seconds": 200}, follow=False)
                return data
            return await work(call)


def failed(result):
    return result.get("status") in ("halted", "worker_error", "orphaned", "interrupted_write") or \
        result.get("job_status") == "orphaned"


async def run_until_gate(trial, call, first=None, stop_after=None):
    """Start or resume Qwen until it requests the gate. Optionally stop once at a checkpoint (trial B)."""
    task_id = trial.state.get("task_id")
    if first is None:
        first = await call("resume_workspace_task", {"task_id": task_id, "steps": 40, "wait_seconds": 30}, follow=False)
    result = first
    stopped = trial.state.get("stopped", False)
    while True:
        if failed(result):
            return result
        if result.get("status") == "running":
            progress = result.get("progress") or {}
            if (stop_after and not stopped and progress.get("elapsed_seconds", 0) >= stop_after
                    and (progress.get("steps") or 0) >= 5):
                trial.state.update(stopped=True, stop_requested_at=time.time(), steps_at_request=progress.get("steps"))
                trial.save()
                await call("task_stop", {"task_id": task_id, "reason": "trial B: checkpoint stop during Qwen work"})
                stopped = True
            result = await call("job_status", {"job_id": result["job_id"], "wait_seconds": 15}, follow=False)
            continue
        if result.get("pause_reason") == "stopped_by_request":
            trial.state.update(stopped_at=time.time(), steps_at_stop=result.get("steps"))
            trial.save()
        if result.get("pause_reason") == "gate_requested" or result.get("status") != "paused":
            return result
        result = await call("resume_workspace_task", {"task_id": task_id, "steps": 40, "wait_seconds": 30},
                            follow=False)


async def gate(trial, call, stop_now_after=None):
    task_id = trial.state["task_id"]
    if stop_now_after:
        first = await call("run_gate", {"task_id": task_id, "wait_seconds": stop_now_after}, follow=False)
        await call("task_stop", {"task_id": task_id, "reason": "trial B3: stop the gate now", "mode": "now"})
        await call("job_status", {"job_id": first["job_id"]}, follow=False)
    result = await call("run_gate", {"task_id": task_id, "wait_seconds": 200})
    trial.state["last_gate"] = result.get("gate")
    trial.save()
    return result


def props():
    data = json.load(urllib.request.urlopen("http://127.0.0.1:8081/props", timeout=5))
    return {"model": data.get("model_alias"), "build": data.get("build_info"),
            "n_ctx": data["default_generation_settings"]["n_ctx"], "slots": data.get("total_slots")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("start", "review", "gate"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--stop-after", type=float)
    parser.add_argument("--stop-now-after", type=int)
    parser.add_argument("--no-gate", action="store_true", help="start: return at the gate request (trial B3)")
    parser.add_argument("--verdict", choices=("approve", "reject"))
    parser.add_argument("--reasons")
    args = parser.parse_args()
    trial = Trial(args.directory.resolve())
    trial.emit("engine", result=props())

    async def work(call):
        if args.command == "start":
            objective = (trial.root / "objective.txt").read_text(encoding="utf-8").strip()
            first = await call("run_workspace_task", {"task": objective, "steps": 40, "wait_seconds": 30}, follow=False)
            trial.state["task_id"] = first["task_id"]
            trial.save()
            result = await run_until_gate(trial, call, first, args.stop_after)
            if failed(result) or result.get("pause_reason") != "gate_requested" or args.no_gate:
                return result
            return await gate(trial, call)
        if args.command == "gate":
            return await gate(trial, call, args.stop_now_after)
        sha = trial.state["last_gate"]["result"]["sha256"]
        review = await call("submit_review", {"task_id": trial.state["task_id"], "sha256": sha,
                                              "verdict": args.verdict, "reasons": args.reasons,
                                              "scope_checked": ["diff of all write paths", "scope report",
                                                                "REVIEW_POLICY.md" if (trial.root / "REVIEW_POLICY.md").exists()
                                                                else "objective"]})
        status = (review.get("review") or {}).get("status")
        if status == "approved":
            await call("resume_workspace_task", {"task_id": trial.state["task_id"], "steps": 2, "finalize": True,
                                                 "wait_seconds": 200})
            return await call("workspace_task_status", {"task_id": trial.state["task_id"]})
        if status == "rejected":
            result = await run_until_gate(trial, call)
            if failed(result) or result.get("pause_reason") != "gate_requested":
                return result
            return await gate(trial, call)
        return review

    started = time.monotonic()
    final = anyio.run(session, trial, work)
    trial.emit("phase_done", elapsed=round(time.monotonic() - started, 1), result=final)


if __name__ == "__main__":
    main()
