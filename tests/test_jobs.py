"""Background jobs, stop requests and limits, exercised without a real model."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from qwen_local_harness import agent, autogate, jobs, procs
from qwen_local_harness.setup import create_demo

CONFIG = '''autonomy = "auto-until-pr"
[write]
paths = ["inventory.json"]
[gate]
command = {command}
result = "exit_code"
timeout_seconds = 60
max_runs = 3
[limits]
max_steps = {max_steps}
'''


class FakeModel(BaseHTTPRequestHandler):
    """Minimal llama.cpp stand-in: each completion takes a moment and reads a different line."""
    calls = 0
    delay = 0.4

    def log_message(self, *args):
        pass

    def reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply({"model_alias": "fake", "build_info": "test",
                    "default_generation_settings": {"n_ctx": 16384}})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/apply-template":
            return self.reply({"prompt": "p"})
        if self.path == "/tokenize":
            return self.reply({"tokens": [1] * 200})
        type(self).calls += 1
        time.sleep(self.delay)
        call = {"id": f"c{self.calls}", "type": "function", "function": {
            "name": "read_file", "arguments": json.dumps({"path": "inventory.json", "start": self.calls})}}
        self.reply({"choices": [{"finish_reason": "tool_calls",
                                 "message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 20}})


def demo(scratch, command, base_url, max_steps=80):
    root = create_demo(Path(scratch) / "demo", base_url, None)
    (root / "qwen-project.toml").write_text(CONFIG.format(command=json.dumps(command), max_steps=max_steps),
                                            encoding="utf-8")
    env = json.loads((root / ".mcp.json").read_bytes())["mcpServers"]["qwen_local"]["env"]
    env.pop("QWEN_AGENT_WRITE_PATHS")
    env.pop("QWEN_AGENT_BEHAVIOR_PATHS")
    env["QWEN_PROJECT_CONFIG"] = str(root / "qwen-project.toml")
    env["QWEN_MODEL_LOCK_DIR"] = str(Path(scratch) / "locks")
    return root, env


def mcp(env):
    return StdioServerParameters(command=sys.executable, args=["-X", "utf8", "-m", "qwen_local_harness.mcp_workspace"],
                                 env={**os.environ, **env})


def poll(path, done, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        job = jobs.read_job(path)
        if job and done(job):
            return job
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {path}: {jobs.read_job(path)}")


SLEEP_PASS = ["{python}", "-c", "import time; time.sleep(4)"]


def remove_tree(path, seconds=10):
    """Windows can keep a just-closed job log open for a moment (seen in 1 of 20 full runs, after
    the runner had exited): retry the cleanup instead of failing the test on it."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return shutil.rmtree(path)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


class IdentityAndLockTests(unittest.TestCase):
    def test_queue_orders_live_runners_and_expires(self):
        with tempfile.TemporaryDirectory() as scratch, patch.dict(os.environ, {"QWEN_MODEL_LOCK_DIR": scratch}):
            root = Path(scratch)
            owner = jobs.identity()
            lock = jobs.dev_lock_path()
            self.assertIs(jobs.acquire(lock, owner), True)
            order = []

            def run(n):
                result = jobs.wait_for_development(root / str(n), {}, owner, root / "checkpoint.json")
                if result is None:
                    order.append(n)
                    jobs.release(lock, owner)

            workers = []
            try:
                for n in range(2):
                    worker = threading.Thread(target=run, args=(n,))
                    worker.start()
                    workers.append(worker)
                    poll(root / str(n), lambda job: job and job.get("queue_position") == n + 1, 5)
            finally:
                jobs.release(lock, owner)
                for worker in workers:
                    worker.join(timeout=10)
            self.assertEqual(order, [0, 1])
            with patch.object(jobs, "QUEUE_SECONDS", 0):
                self.assertEqual(jobs.wait_for_development(root / "3", {}, owner, root / "checkpoint.json"),
                                 "queue_timeout")
            self.assertFalse(lock.exists())

    def test_identity_requires_matching_start_time(self):
        me = jobs.identity()
        self.assertTrue(jobs.alive(me))
        self.assertFalse(jobs.alive({"pid": me["pid"], "start": "not-the-start"}))
        child = procs.popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertIsNone(jobs.process_start(child.pid))
        self.assertFalse(jobs.alive({"pid": child.pid, "start": 1}))

    def test_lock_reclaims_only_dead_owner(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "x.lock"
            me = jobs.identity()
            self.assertIs(jobs.acquire(path, me), True)
            self.assertEqual(jobs.acquire(path, {**me, "job_id": "other"})["pid"], me["pid"])
            jobs.release(path, me)
            child = procs.popen([sys.executable, "-c", "pass"])
            dead = jobs.identity(child.pid)
            child.wait()
            path.write_text(json.dumps(dead), encoding="utf-8")
            self.assertIs(jobs.acquire(path, me), True)


class LimitTests(unittest.TestCase):
    def test_step_and_time_limits_halt(self):
        with tempfile.TemporaryDirectory() as scratch:
            root, _ = demo(scratch, ["{python}", "-c", "pass"], "http://127.0.0.1:9", max_steps=1)
            (root / "sessions" / "t").mkdir()
            state = root / "sessions" / "t" / "checkpoint.json"
            base = ["--workspace", str(root / "workspace"), "--state", str(state), "--turn-seconds", "30"]
            with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}), \
                    patch.object(agent.time, "monotonic", side_effect=[0, 31]):
                agent.cli(base + ["--task", str(root / "objective.txt"),
                                  "--project-config", str(root / "qwen-project.toml")])
            saved = json.loads(state.read_bytes())
            saved["steps"] = 1
            state.write_text(json.dumps(saved), encoding="utf-8")
            self.assertEqual(agent.cli(base + ["--resume"])["halted"]["reason"], "step_limit")
            saved = json.loads(state.read_bytes())
            saved.pop("halted")
            saved["project"]["started_at"] -= 10 * 3600
            state.write_text(json.dumps(saved), encoding="utf-8")
            self.assertEqual(agent.cli(base + ["--resume", "--run-gate"])["halted"]["reason"], "time_limit")


class BackgroundJobTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = scratch.name

    def start_task(self, env):
        """Create a task whose model call fails fast (closed port), then make the passing edit."""
        async def go():
            async with stdio_client(mcp(env)) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    return (await client.call_tool("run_workspace_task", {"task": "edit"})).structuredContent
        started = anyio.run(go)
        self.assertEqual(started["status"], "worker_error", started)
        return started["task_id"]

    def test_gate_job_reports_progress_and_blocks_second_job(self):
        root, env = demo(self.scratch, SLEEP_PASS, "http://127.0.0.1:9")
        task_id = self.start_task(env)

        async def go():
            async with stdio_client(mcp(env)) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    call = lambda name, args: client.call_tool(name, args)
                    first = (await call("run_gate", {"task_id": task_id, "wait_seconds": 0})).structuredContent
                    self.assertEqual(first["status"], "running", first)
                    await anyio.sleep(1)
                    busy = (await call("run_gate", {"task_id": task_id, "wait_seconds": 0})).structuredContent
                    self.assertEqual(busy["status"], "task_busy", busy)
                    status = (await call("job_status", {"job_id": first["job_id"]})).structuredContent
                    self.assertEqual(status["status"], "running")
                    for key in ("steps", "step_limit", "last_action", "elapsed_seconds", "seconds_since_progress",
                                "host_detached"):
                        self.assertIn(key, status["progress"])
                    done = (await call("job_status", {"job_id": first["job_id"], "wait_seconds": 30})).structuredContent
                    self.assertEqual(done["gate"]["status"], "passed", done)
        anyio.run(go)
        self.assertFalse((root / "sessions" / task_id / "job.lock").exists())

    def test_stop_checkpoint_and_now_during_gate(self):
        root, env = demo(self.scratch, ["{python}", "-c", "import time; time.sleep(30)"], "http://127.0.0.1:9")
        task_id = self.start_task(env)

        async def go():
            async with stdio_client(mcp(env)) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    call = lambda name, args: client.call_tool(name, args)
                    first = (await call("run_gate", {"task_id": task_id, "wait_seconds": 1})).structuredContent
                    stop = (await call("task_stop", {"task_id": task_id, "reason": "test checkpoint stop"})).structuredContent
                    self.assertEqual(stop["status"], "stop_requested", stop)
                    done = (await call("job_status", {"job_id": first["job_id"], "wait_seconds": 20})).structuredContent
                    self.assertEqual(done["gate"]["status"], "stopped", done)
                    self.assertEqual(done["stop"]["reason"], "test checkpoint stop")
                    second = (await call("run_gate", {"task_id": task_id, "wait_seconds": 1})).structuredContent
                    marker = jobs.gate_path(root / "sessions" / task_id / "checkpoint.json")
                    deadline = time.monotonic() + 20
                    while not marker.exists() and time.monotonic() < deadline:
                        await anyio.sleep(0.1)
                    gate = json.loads(marker.read_text(encoding="utf-8"))
                    self.assertTrue(jobs.alive(gate))
                    killed = (await call("task_stop", {"task_id": task_id, "reason": "now", "mode": "now"})).structuredContent
                    self.assertEqual(killed["status"], "stopped", killed)
                    # The gate command itself is gone before the task lock is released.
                    self.assertFalse(jobs.alive(gate))
                    self.assertFalse(marker.exists())
                    after = (await call("job_status", {"job_id": second["job_id"]})).structuredContent
                    self.assertEqual(after["job_status"], "stopped")
                    again = (await call("task_stop", {"task_id": task_id, "reason": "x"})).structuredContent
                    self.assertEqual(again["status"], "no_running_job")
        anyio.run(go)
        saved = json.loads((root / "sessions" / task_id / "checkpoint.json").read_bytes())
        self.assertEqual(saved["behavior"]["results"], [])
        self.assertIsNotNone(saved["behavior"]["pending"])
        audit = (root / "sessions" / task_id / "checkpoint.audit.jsonl").read_text(encoding="utf-8")
        self.assertIn("stop_requested", audit)

    def test_input_stamp_tracks_config_and_only_requested_files(self):
        root = Path(self.scratch)
        folder = root / "files"
        folder.mkdir()
        config = root / "qwen-project.toml"
        config.write_text('[write]\npatterns=["*.txt"]')
        argv = ["--workspace", str(folder), "--state", str(root / "checkpoint.json"),
                "--project-config", str(config), "--requested-write-path", "one.txt"]
        target = folder / "one.txt"
        target.write_text("a")
        before = jobs.input_stamp(argv)
        (folder / "two.txt").write_text("b")
        self.assertEqual(before, jobs.input_stamp(argv))
        target.write_text("c")
        self.assertNotEqual(before, jobs.input_stamp(argv))
        target.write_text("a")
        config.write_text('[write]\npatterns=["*.txt"]\n# changed')
        self.assertNotEqual(before, jobs.input_stamp(argv))

    def test_qwen_steps_stop_at_checkpoint_and_model_is_exclusive(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        root, env = demo(self.scratch, SLEEP_PASS, f"http://127.0.0.1:{server.server_port}")

        async def go():
            async with stdio_client(mcp(env)) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    call = lambda name, args: client.call_tool(name, args)
                    # run_workspace_task's wait_seconds bounds the initial observation,
                    # not worker startup. Do not resubmit or accept starting as queued.
                    async def after_start(job):
                        deadline = time.monotonic() + 10
                        job_id = job["job_id"]
                        while job["job_status"] == "starting":
                            self.assertLess(time.monotonic(), deadline, job)
                            await anyio.sleep(0.05)
                            job = (await call("job_status", {"job_id": job_id})).structuredContent
                            self.assertEqual(job["job_id"], job_id)
                        return job

                    first = (await call("run_workspace_task", {"task": "edit", "steps": 30,
                                                               "wait_seconds": 2})).structuredContent
                    first = await after_start(first)
                    self.assertEqual(first["status"], "running", first)
                    self.assertEqual(first["job_status"], "running", first)
                    other = (await call("run_workspace_task", {"task": "edit", "steps": 2,
                                                               "wait_seconds": 1})).structuredContent
                    other = await after_start(other)
                    state = (await call("job_status", {"job_id": first["job_id"]})).structuredContent
                    self.assertEqual(state["job_status"], "running", state)
                    self.assertEqual(other["job_status"], "queued", (other, state))
                    self.assertEqual(other["queue_position"], 1)
                    await call("task_stop", {"task_id": other["task_id"], "reason": "cancel"})
                    ended = (await call("job_status", {"job_id": other["job_id"], "wait_seconds": 5})).structuredContent
                    self.assertEqual(ended["status"], "cancelled")
                    self.assertFalse((root / "sessions" / other["task_id"] / "checkpoint.json").exists())
                    # Between two steps the model is free for one chat or app request, and the job
                    # says it waits for its next step while that request is answered.
                    url = f"http://127.0.0.1:{server.server_port}"
                    with patch.dict(os.environ, {"QWEN_MODEL_LOCK_DIR": env["QWEN_MODEL_LOCK_DIR"]}):
                        app = {**jobs.identity(), "job_id": "inference"}
                        jobs.inference_wait_path(url).write_text(json.dumps(app))
                        deadline = time.monotonic() + 15
                        while jobs.acquire(jobs.model_lock_path(url), app) is not True:
                            self.assertLess(time.monotonic(), deadline, "the job never let the model go")
                            await anyio.sleep(0.05)
                        jobs.release(jobs.inference_wait_path(url), app)
                        try:
                            deadline = time.monotonic() + 15
                            while not jobs.live_holder(jobs.dev_wait_path(url)):
                                self.assertLess(time.monotonic(), deadline, "the job did not wait for its turn")
                                await anyio.sleep(0.05)
                            self.assertEqual(jobs.live_holder(jobs.dev_lock_path(url))["job_id"], first["job_id"])
                        finally:
                            jobs.release(jobs.model_lock_path(url), app)
                    stop = (await call("task_stop", {"task_id": first["task_id"],
                                                     "reason": "operator wants a pause"})).structuredContent
                    self.assertEqual(stop["status"], "stop_requested", stop)
                    done = (await call("job_status", {"job_id": first["job_id"], "wait_seconds": 30})).structuredContent
                    self.assertEqual(done["pause_reason"], "stopped_by_request", done)
                    self.assertLess(done["steps"], 30)
                    resumed = (await call("resume_workspace_task", {"task_id": first["task_id"], "steps": 1,
                                                                    "wait_seconds": 30})).structuredContent
                    self.assertEqual(resumed["steps"], done["steps"] + 1, resumed)
                    return first["task_id"]
        task_id = anyio.run(go)
        saved = json.loads((root / "sessions" / task_id / "checkpoint.json").read_bytes())
        self.assertEqual(saved["runtime_history"][0]["n_ctx"], 16384)
        self.assertEqual(saved["runtime_history"][0]["model"], "fake")
        self.assertEqual(len(saved["runtime_history"]), 1)  # Unchanged engine: one entry across resumes.


HOST = """
import json, sys, time
from qwen_local_harness import jobs
sys.stdin.readline()
job, path = jobs.start(sys.argv[1], "gate", json.loads(sys.argv[2]), False,
                       {"checkpoint": sys.argv[3], "steps": 1, "steps_at_start": 0})
print(path, flush=True)
time.sleep(60)
"""


@unittest.skipUnless(os.name == "nt", "Job Objects are Windows-specific")
class HostJobObjectTests(unittest.TestCase):
    """A host (like an MCP server) inside a kill-on-close Job Object starts a gate job, then dies."""

    def run_host(self, breakaway_ok):
        import win32api, win32con, win32job
        scratch = tempfile.mkdtemp()
        self.addCleanup(remove_tree, scratch)
        root, _ = demo(scratch, SLEEP_PASS, "http://127.0.0.1:9")
        (root / "sessions" / "t").mkdir()
        state = root / "sessions" / "t" / "checkpoint.json"
        base = ["--workspace", str(root / "workspace"), "--state", str(state), "--turn-seconds", "30"]
        with patch.object(agent, "request", return_value={"default_generation_settings": {"n_ctx": 16384}}),                 patch.object(agent.time, "monotonic", side_effect=[0, 31]):
            agent.cli(base + ["--task", str(root / "objective.txt"),
                              "--project-config", str(root / "qwen-project.toml")])
        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | (
            win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK if breakaway_ok else 0)
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        host = procs.popen([sys.executable, "-X", "utf8", "-c", HOST, str(state.parent),
                                 json.dumps(base + ["--resume", "--run-gate"]), str(state)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                env={**os.environ, "QWEN_MODEL_LOCK_DIR": scratch})
        handle = win32api.OpenProcess(win32con.PROCESS_ALL_ACCESS, False, host.pid)
        win32job.AssignProcessToJobObject(job, handle)
        host.stdin.write("go\n")
        host.stdin.flush()
        path = Path(host.stdout.readline().strip())
        poll(path, lambda job: job["status"] == "running", 15)
        win32job.TerminateJobObject(job, 1)  # The host and everything still inside its job die.
        win32api.CloseHandle(job)
        host.wait(10)
        host.stdin.close()
        host.stdout.close()
        return path

    def test_job_survives_host_when_breakaway_is_allowed(self):
        path = self.run_host(breakaway_ok=True)
        self.assertTrue(jobs.read_job(path.with_suffix(".launch"))["breakaway"])
        job = poll(path, lambda job: job["status"] == "finished")
        self.assertEqual(job["result"]["gate"]["status"], "passed")
        # The runner records "finished" just before it exits; wait so its log is closed before cleanup.
        poll(path, lambda job: not jobs.alive(job["runner"]), 15)

    def test_orphan_is_detected_when_runner_dies(self):
        # Where the host's job refuses breakaway the runner dies with the host. That cannot be
        # reproduced inside the Claude desktop app (its job lets children leave silently), so the
        # runner is killed directly to check the PID-plus-start-time orphan detection.
        path = self.run_host(breakaway_ok=True)
        job = poll(path, lambda job: job["status"] == "running" and job.get("runner"))
        jobs.kill_tree(job["runner"]["pid"])
        time.sleep(1)
        self.assertEqual(jobs.refresh(path)["status"], "orphaned")
        lock = Path(job["checkpoint"]).with_name("job.lock")
        self.assertIs(jobs.acquire(lock, jobs.identity()), True)  # The dead runner's lock is reclaimed.


if __name__ == "__main__":
    unittest.main()
