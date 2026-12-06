"""Runtime control (status, profiles, start/stop, reconfigure, rollback, speed) against a fake llama-server."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from qwen_local_harness import jobs, runtime, procs

FAKE = Path(__file__).with_name("fake_llama_server.py")

RUNTIME = '''[server]
command = {command}
args = ["--offline"]
host = "127.0.0.1"
port = {port}
startup_timeout_seconds = 15
state_dir = "state"
env = {{ FAKE_MAX_CTX = "65536", FAKE_CLAMP_CTX = "49152", FAKE_STARTUP_SECONDS = "0.3" }}

[models.q4km]
hf = "ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M"

[profiles.standard]
model = "q4km"
ctx = 16384
batch = 1024
ubatch = 1024
n_cpu_moe = 36
parallel = 1

[profiles.long]
model = "q4km"
ctx = 32768
batch = 1024
ubatch = 1024
n_cpu_moe = 36
parallel = 1

[profiles.clamped]
model = "q4km"
ctx = 65536
batch = 1024
ubatch = 1024
n_cpu_moe = 36
parallel = 1

[profiles.huge]
model = "q4km"
ctx = 131072
batch = 1024
ubatch = 1024
n_cpu_moe = 36
parallel = 1

[reconfigure]
min_interval_seconds = 0
max_per_hour = 3
pause_timeout_seconds = 15

[guard]
owner_file = {owner}

[benchmark]
tokens = 300
runs = 3
n_predict = 4
'''

PROJECT = '''autonomy = "manual"
[write]
paths = ["inventory.json"]
[runtime]
allowed_profiles = ["standard", "long"]
ranges = { ctx = [4096, 32768], batch = [256, 2048], ubatch = [128, 1024] }
'''

HOLDER = '''
import json, sys, time
from pathlib import Path
from qwen_local_harness import jobs
lock, checkpoint = sys.argv[1], sys.argv[2]
me = jobs.identity()
assert jobs.acquire(lock, {**me, "job_id": "qwen-job", "task_id": "task-1", "checkpoint": checkpoint}) is True
print("held", flush=True)
while not jobs.stop_path(checkpoint).exists():
    time.sleep(0.1)
jobs.release(lock, me)
'''


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class RuntimeFixture(unittest.TestCase):
    """A runtime config with a fake llama-server; no tests of its own."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.root = Path(scratch.name)
        self.owner = self.root / "gpu-owner.txt"
        self.owner.write_text("harness\n", encoding="utf-8")
        self.config = self.root / "qwen-runtime.toml"
        self.config.write_text(RUNTIME.format(command=json.dumps([sys.executable, str(FAKE)]), port=free_port(),
                                              owner=json.dumps(str(self.owner))), encoding="utf-8")
        self.project = self.root / "qwen-project.toml"
        self.project.write_text(PROJECT, encoding="utf-8")
        locks = patch.dict(os.environ, {"QWEN_MODEL_LOCK_DIR": str(self.root / "locks")})
        locks.start()
        self.cfg = runtime.load(self.config)
        self.allowed = runtime.allowance(self.project)
        self.addCleanup(scratch.cleanup)
        self.addCleanup(locks.stop)
        self.addCleanup(self.cleanup_server)

    def cleanup_server(self):
        state = runtime.read_state(self.cfg)
        if state and jobs.alive(state["process"]):
            runtime.terminate(self.cfg, state)
        for process in getattr(self, "external", []):
            jobs.kill_tree(process.pid)
            process.wait(10)

    def start_standard(self, actor="claude"):
        result = runtime.start(self.cfg, self.allowed, "standard", None, "begin work", actor)
        self.assertEqual(result["status"], "started", result)
        return result

    def events(self):
        return runtime.history(self.cfg)


class RuntimeTests(RuntimeFixture):
    def test_guard_requires_harness_owner(self):
        self.owner.write_text("tuning\n", encoding="utf-8")
        self.assertEqual(runtime.start(self.cfg, self.allowed, "standard", None, "x", "claude")["status"],
                         "gpu_not_assigned")
        self.owner.unlink()
        for result in (runtime.start(self.cfg, self.allowed, "standard", None, "x", "operator"),
                       runtime.stop(self.cfg, "x", "operator"),
                       runtime.reconfigure(self.cfg, self.allowed, "long", None, "x", "operator")):
            self.assertEqual(result["status"], "gpu_not_assigned")
        self.assertEqual(runtime.status(self.cfg)["status"], "stopped")  # Reading is always allowed.

    def test_start_status_and_double_start(self):
        started = self.start_standard()
        self.assertEqual(started["props"]["n_ctx"], 16384)
        status = runtime.status(self.cfg)
        self.assertTrue(status["managed"])
        self.assertEqual(status["props"]["model"], "ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M")
        self.assertEqual(status["profile"], "standard")
        self.assertEqual(runtime.start(self.cfg, self.allowed, "standard", None, "again", "claude")["status"],
                         "already_running")
        event = self.events()[-1]
        self.assertEqual((event["name"], event["actor"], event["reason"]), ("start", "claude", "begin work"))

    def test_gguf_model_reported_as_a_full_path_is_accepted(self):
        # llama.cpp reports -m as the full path (b13016); a profile names the same file.
        gguf = str(self.root / "models" / "Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf")
        self.cfg["models"]["ud"] = {"gguf": gguf.replace("\\", "/")}
        self.cfg["profiles"]["standard"]["model"] = "ud"
        started = self.start_standard()
        self.assertEqual(started["props"]["model"], gguf.replace("\\", "/"))
        self.assertTrue(runtime.same_model(self.cfg, runtime.resolve(self.cfg, "standard", None), gguf))
        self.assertFalse(runtime.same_model(self.cfg, runtime.resolve(self.cfg, "standard", None),
                                            gguf.replace("UD-IQ4_XS", "Q4_K_M")))

    def test_claude_is_limited_to_the_project_allowance(self):
        self.assertEqual(runtime.start(self.cfg, self.allowed, "huge", None, "x", "claude")["status"],
                         "needs_operator_approval")
        self.start_standard()
        refused = runtime.reconfigure(self.cfg, self.allowed, "standard", {"ctx": 40000}, "bigger", "claude")
        self.assertEqual(refused["status"], "needs_operator_approval")
        self.assertIn("ctx=40000", refused["why"][0])
        with self.assertRaises(ValueError):
            runtime.resolve(self.cfg, "standard", {"ctx": "big"})

    def test_reconfigure_records_before_after_and_speed(self):
        self.start_standard()
        result = runtime.reconfigure(self.cfg, self.allowed, "long", {"batch": 512, "ubatch": 256},
                                     "input will exceed 80% of 16K", "claude", bench=True)
        self.assertEqual(result["status"], "reconfigured", result)
        self.assertEqual(result["props"]["n_ctx"], 32768)
        self.assertEqual(result["from"]["ctx"], 16384)
        self.assertEqual(result["to"]["batch"], 512)
        for key in ("benchmark_before", "benchmark_after"):
            self.assertEqual(result[key]["input_tokens"], 300)
            self.assertIn("median", result[key]["prompt_ms"])
        self.assertGreater(result["benchmark_after"]["prompt_ms"]["median"],
                           result["benchmark_before"]["prompt_ms"]["median"])
        self.assertEqual(runtime.status(self.cfg)["params"]["ctx"], 32768)
        self.assertEqual(self.events()[-1]["actor"], "claude")
        self.assertEqual(runtime.reconfigure(self.cfg, self.allowed, "long", {"batch": 512, "ubatch": 256},
                                             "same", "claude")["status"], "unchanged")

    def test_rollback_on_out_of_memory_and_on_mismatch(self):
        self.start_standard()
        oom = runtime.reconfigure(self.cfg, self.allowed, "huge", None, "operator tries 128K", "operator")
        self.assertEqual(oom["status"], "rolled_back", oom)
        self.assertEqual(oom["failure"]["hint"], "out of memory")
        self.assertEqual(oom["props"]["n_ctx"], 16384)
        mismatch = runtime.reconfigure(self.cfg, self.allowed, "clamped", None, "operator tries 64K", "operator")
        self.assertEqual(mismatch["status"], "rolled_back", mismatch)
        self.assertIn("n_ctx 49152 != 65536", mismatch["failure"]["error"])
        status = runtime.status(self.cfg)
        self.assertEqual((status["profile"], status["props"]["n_ctx"]), ("standard", 16384))

    def test_rate_limit(self):
        self.start_standard()
        self.cfg["min_interval"] = 600
        self.assertEqual(runtime.reconfigure(self.cfg, self.allowed, "long", None, "first", "claude")["status"],
                         "reconfigured")
        limited = runtime.reconfigure(self.cfg, self.allowed, "standard", None, "too soon", "claude")
        self.assertEqual(limited["status"], "rate_limited")
        self.assertGreater(limited["retry_after_seconds"], 500)
        forced = runtime.reconfigure(self.cfg, self.allowed, "standard", None, "operator override", "operator",
                                     force=True)
        self.assertEqual(forced["status"], "reconfigured")

    def test_running_job_is_paused_before_restart(self):
        self.start_standard()
        checkpoint = self.root / "task" / "checkpoint.json"
        checkpoint.parent.mkdir()
        lock = jobs.model_lock_path(runtime.base_url(self.cfg))
        holder = procs.popen([sys.executable, "-c", HOLDER, str(lock), str(checkpoint)],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait, 10)
        self.addCleanup(holder.stdout.close)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        self.assertEqual(runtime.stop(self.cfg, "no pause", "claude")["status"], "model_busy")
        result = runtime.reconfigure(self.cfg, self.allowed, "long", None, "need 32K", "claude")
        self.assertEqual(result["status"], "reconfigured", result)
        self.assertEqual(result["paused_tasks"], ["task-1"])
        self.assertIn("need 32K", jobs.stop_requested(checkpoint)["reason"])

    def test_external_server_is_refused_until_adopted(self):
        process = procs.popen([sys.executable, str(FAKE), "-hf", "ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M",
                                    "-c", "16384", "--port", str(self.cfg["port"])],
                                   stdout=subprocess.DEVNULL, env={**os.environ, "FAKE_STARTUP_SECONDS": "0"})
        self.external = [process]
        deadline = time.monotonic() + 10
        while not runtime.health(self.cfg) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(runtime.status(self.cfg)["external"])
        self.assertEqual(runtime.stop(self.cfg, "x", "claude")["status"], "external_server")
        self.assertEqual(runtime.start(self.cfg, self.allowed, "standard", None, "x", "claude")["status"],
                         "external_server")
        self.assertEqual(runtime.reconfigure(self.cfg, self.allowed, "long", None, "x", "claude")["status"],
                         "external_server")
        self.assertEqual(runtime.adopt(self.cfg, process.pid, "long", "wrong profile")["status"], "profile_mismatch")
        adopted = runtime.adopt(self.cfg, process.pid, "standard", "register the tuned server")
        self.assertEqual(adopted["status"], "adopted")
        self.assertTrue(runtime.status(self.cfg)["managed"])
        stopped = runtime.stop(self.cfg, "done", "operator")
        self.assertEqual(stopped["status"], "stopped", stopped)
        self.assertFalse(runtime.health(self.cfg))

    def test_cli_requires_reason_and_operator_for_adopt(self):
        with self.assertRaisesRegex(ValueError, "reason"):
            runtime.cli(["start", "--config", str(self.config), "--profile", "standard"])
        with self.assertRaisesRegex(ValueError, "operator"):
            runtime.cli(["adopt", "--config", str(self.config), "--actor", "claude", "--reason", "x",
                         "--pid", "1", "--profile", "standard"])
        self.assertEqual(runtime.cli(["profiles", "--config", str(self.config), "--project", str(self.project)])
                         ["allowed_profiles"], ["standard", "long"])

    def test_example_config_matches_production_command(self):
        example = Path(__file__).parents[1] / "examples" / "qwen-runtime.example.toml"
        cfg = runtime.load(example)
        command = runtime.argv(cfg, runtime.resolve(cfg, "standard", None))
        for flag, value in (("-c", "16384"), ("-b", "2048"), ("-ub", "2048"), ("--n-cpu-moe", "35"), ("-np", "1"),
                            ("--port", "8081"), ("--cache-ram", "2048"),
                            ("-m", "C:/LLM/Qwen4/models/unsloth/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf")):
            self.assertEqual(command[command.index(flag) + 1], value)
            self.assertEqual(command.count(flag), 1, flag)
        self.assertIn("--no-mmproj", command)
        self.assertTrue(command[0].endswith("cuda-b13016/llama-server.exe"))
        # The alias b13016 reports for -m is the full path, with backslashes on Windows.
        alias = r"C:\LLM\Qwen4\models\unsloth\UD-IQ4_XS\Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
        params = runtime.resolve(cfg, "standard", None)
        self.assertTrue(runtime.same_model(cfg, params, alias))
        self.assertFalse(runtime.same_model(cfg, params, "ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M"))
        self.assertEqual(set(cfg["models"]), {"ud_iq4xs"})
        self.assertEqual({name: profile["model"] for name, profile in cfg["profiles"].items()},
                         {"standard": "ud_iq4xs", "long": "ud_iq4xs"})

    def test_mcp_tools_run_as_jobs(self):
        env = {**os.environ, "QWEN_RUNTIME_CONFIG": str(self.config), "QWEN_PROJECT_CONFIG": str(self.project),
               "QWEN_MODEL_LOCK_DIR": str(self.root / "locks")}
        server = StdioServerParameters(command=sys.executable,
                                       args=["-X", "utf8", "-m", "qwen_local_harness.mcp_workspace"], env=env)

        async def go():
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    call = lambda name, args: client.call_tool(name, args)
                    names = {tool.name for tool in (await client.list_tools()).tools}
                    self.assertTrue({"runtime_status", "runtime_profiles", "runtime_start", "runtime_stop",
                                     "runtime_reconfigure"} <= names)
                    started = (await call("runtime_start", {"profile": "standard", "reason": "begin"})).structuredContent
                    self.assertEqual(started["status"], "started", started)
                    profiles = (await call("runtime_profiles", {})).structuredContent
                    self.assertEqual(profiles["current"]["profile"], "standard")
                    first = (await call("runtime_reconfigure", {"reason": "long input", "profile": "long",
                                                                "wait_seconds": 0})).structuredContent
                    self.assertEqual(first["status"], "running")
                    done = (await call("job_status", {"job_id": first["job_id"], "wait_seconds": 60})).structuredContent
                    self.assertEqual(done["status"], "reconfigured", done)
                    refused = (await call("runtime_reconfigure", {"reason": "too big", "profile": "huge"})).structuredContent
                    self.assertEqual(refused["status"], "needs_operator_approval")
                    status = (await call("runtime_status", {})).structuredContent
                    self.assertEqual(status["props"]["n_ctx"], 32768)
                    stopped = (await call("runtime_stop", {"reason": "finished"})).structuredContent
                    self.assertEqual(stopped["status"], "stopped", stopped)
        anyio.run(go)


if __name__ == "__main__":
    unittest.main()
