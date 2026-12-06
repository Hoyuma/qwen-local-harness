"""C0, the API the operator console needs: actors per GPU owner (API-1), tasks without MCP
(API-2), finding an external server (API-4), recent speed (API-5) and the GPU owner switch (API-6).
Nothing here uses a model; API-4 starts the fake llama-server."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from qwen_local_harness import jobs, procs, runtime, tasks
from test_runtime import FAKE, HOLDER, RuntimeFixture

TABLE = '\nactors = { harness = ["claude", "operator"], user = ["operator", "console"] }\n'


class ActorTests(RuntimeFixture):
    def with_table(self, table=TABLE):
        text = self.config.read_text(encoding="utf-8").replace("[guard]\n", "[guard]" + table, 1)
        self.config.write_text(text, encoding="utf-8")
        self.cfg = runtime.load(self.config)

    def test_without_a_table_only_the_harness_owner_is_accepted(self):
        self.assertEqual(self.cfg["guard_actors"], {"harness": ["claude", "operator"]})
        self.assertIsNone(runtime.guarded(self.cfg, "claude"))
        self.assertEqual(runtime.guarded(self.cfg, "console")["status"], "gpu_not_assigned")
        self.owner.write_text("user\n", encoding="utf-8")
        for actor in runtime.ACTORS:
            self.assertEqual(runtime.guarded(self.cfg, actor)["status"], "gpu_not_assigned")

    def test_the_table_lets_people_act_while_the_user_holds_the_gpu(self):
        self.with_table()
        self.owner.write_text("user\n", encoding="utf-8")
        refused = runtime.start(self.cfg, self.allowed, "standard", None, "try", "claude")
        self.assertEqual((refused["status"], refused["allowed_actors"]), ("gpu_not_assigned", ["operator", "console"]))
        started = runtime.start(self.cfg, self.allowed, "standard", None, "operator screen", "console")
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(runtime.history(self.cfg)[-1]["actor"], "console")
        self.assertEqual(runtime.stop(self.cfg, "done", "console")["status"], "stopped")
        self.owner.unlink()
        self.assertEqual(runtime.guarded(self.cfg, "operator")["gpu_owner"], None)

    def test_bad_tables_are_refused(self):
        for table in ('\nactors = { user = ["root"] }\n', '\nactors = { user = [] }\n', '\nactors = []\n',
                      '\nowners = 1\n'):
            with self.subTest(table), self.assertRaises(ValueError):
                self.with_table(table)

    def test_cli_accepts_console_and_keeps_adopt_and_set_owner_for_people(self):
        base = ["--config", str(self.config), "--reason", "x"]
        self.assertEqual(runtime.cli(["status", "--config", str(self.config), "--actor", "console"])["status"], "stopped")
        for command in (["adopt", "--pid", "1", "--profile", "standard"], ["set-owner", "--owner", "user"]):
            with self.subTest(command[0]), self.assertRaisesRegex(ValueError, "operator command"):
                runtime.cli(command + base + ["--actor", "claude"])
        self.assertEqual(runtime.adopt(self.cfg, 1, "standard", "x", "claude")["status"], "needs_operator_approval")


class OwnerTests(RuntimeFixture):
    def test_set_owner_writes_the_file_and_the_history(self):
        result = runtime.set_owner(self.cfg, "tuning", "tuning stage 2", "operator")
        self.assertEqual((result["status"], result["from"], result["to"]), ("owner_set", "harness", "tuning"))
        self.assertEqual(self.owner.read_text(encoding="utf-8"), "tuning\n")
        history = [json.loads(line) for line in runtime.owner_history(self.cfg).read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(row["from"], row["to"], row["actor"]) for row in history], [("harness", "tuning", "operator")])
        self.assertEqual(runtime.history(self.cfg)[-1]["name"], "set_owner")
        self.assertEqual(runtime.set_owner(self.cfg, "tuning", "again", "console")["status"], "unchanged")
        self.assertEqual(runtime.set_owner(self.cfg, "x", "no", "claude")["status"], "needs_operator_approval")
        for bad in ("", "two words", "a\nharness", "x" * 65):
            with self.subTest(bad), self.assertRaises(ValueError):
                runtime.set_owner(self.cfg, bad, "bad", "operator")

    def test_set_owner_waits_for_the_model_and_runtime_jobs(self):
        checkpoint = self.root / "task" / "checkpoint.json"
        checkpoint.parent.mkdir()
        lock = jobs.model_lock_path(runtime.base_url(self.cfg))
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = procs.popen([sys.executable, "-c", HOLDER, str(lock), str(checkpoint)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait, 10)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        self.assertEqual(runtime.set_owner(self.cfg, "user", "x", "operator")["status"], "model_busy")
        jobs.stop_path(checkpoint).write_text("{}")
        holder.wait(10)
        _, _, folder = runtime.paths(self.cfg)
        me = jobs.identity()
        self.assertIs(jobs.acquire(folder / "runtime.lock", {**me, "job_id": "r"}), True)
        self.assertEqual(runtime.set_owner(self.cfg, "user", "x", "operator")["status"], "runtime_busy")
        jobs.release(folder / "runtime.lock", me)
        self.assertEqual(runtime.set_owner(self.cfg, "user", "x", "operator")["status"], "owner_set")


class FindServerTests(RuntimeFixture):
    def test_command_lines_are_parsed_into_profile_candidates(self):
        words = runtime.split_command_line(
            '"C:/LLM/llama-server.exe" -hf ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M -c 32768 -b 1024 -ub 1024 '
            '--n-cpu-moe 36 -np 1 --port 8081')
        found = runtime.parse_server_args(words)
        self.assertEqual(found, {"hf": "ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M", "ctx": 32768, "batch": 1024,
                                 "ubatch": 1024, "n_cpu_moe": 36, "parallel": 1})
        rows = runtime.profile_candidates(self.cfg, found)
        self.assertEqual((rows[0]["profile"], rows[0]["matches"]), ("long", True))
        standard = next(row for row in rows if row["profile"] == "standard")
        self.assertEqual(standard["differences"], {"ctx": {"profile": 16384, "process": 32768}})
        other = runtime.profile_candidates(self.cfg, {**found, "hf": "unsloth/other:IQ4_XS"})
        self.assertFalse(any(row["matches"] for row in other))

    def test_the_listening_server_is_found(self):
        process = procs.popen([sys.executable, str(FAKE), "-hf", "ggml-org/Qwen4-35B-A3B-GGUF:Q4_K_M",
                               "-c", "16384", "--port", str(self.cfg["port"])],
                              stdout=subprocess.DEVNULL, env={**os.environ, "FAKE_STARTUP_SECONDS": "0"})
        self.external = [process]
        deadline = time.monotonic() + 10
        while not runtime.health(self.cfg) and time.monotonic() < deadline:
            time.sleep(0.1)
        report = runtime.find_server(self.cfg)
        self.assertEqual(len(report["listening"]), 1, report)
        server = report["listening"][0]
        self.assertIn("fake_llama_server.py", server["command_line"])
        self.assertEqual(server["values"]["ctx"], 16384)
        self.assertEqual(server["candidates"][0]["profile"], "standard")
        self.assertTrue(server["candidates"][0]["matches"])
        self.assertTrue(jobs.alive(jobs.identity(server["pid"])))


def checkpoint(steps=3, **changes):
    return {"steps": steps, "pending": False, "final": None, "savings": [], "project": {"autonomy": "auto-until-pr"},
            "tier": "deliberate", "plan": {"next": "edit a"}, **changes}


class TaskTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.sessions = Path(scratch.name)

    def task(self, saved, audit=()):
        task_id = str(uuid.uuid4())
        folder = self.sessions / task_id
        folder.mkdir()
        (folder / "checkpoint.json").write_text(json.dumps(saved), encoding="utf-8")
        (folder / "checkpoint.audit.jsonl").write_text("".join(json.dumps(row) + "\n" for row in audit),
                                                       encoding="utf-8")
        return task_id

    def test_list_tasks(self):
        first = self.task(checkpoint())
        time.sleep(0.02)
        second = self.task(checkpoint(final="done"))
        (self.sessions / "notes").mkdir()
        broken = self.sessions / str(uuid.uuid4())
        broken.mkdir()
        (broken / "checkpoint.json").write_text("{")
        rows = tasks.list_tasks(self.sessions)
        by_id = {row["task_id"]: row for row in rows}
        self.assertEqual(set(by_id), {first, second, broken.name})
        self.assertEqual(by_id[second]["status"], "ready_for_pr")
        self.assertEqual((by_id[first]["status"], by_id[first]["tier"], by_id[first]["plan_next"]),
                         ("paused", "deliberate", "edit a"))
        self.assertEqual(by_id[broken.name]["status"], "unavailable_task")
        self.assertEqual((by_id[first]["jobs"], by_id[first]["running_job"]), (0, None))

    def test_stop_task_records_the_actor(self):
        task_id = self.task(checkpoint())
        self.assertEqual(tasks.stop_task(self.sessions, task_id, "checkpoint", "r", "console")["status"], "no_running_job")
        folder = self.sessions / task_id
        me = jobs.identity()
        self.assertIs(jobs.acquire(folder / "job.lock", {**me, "job_id": "j"}), True)
        result = tasks.stop_task(self.sessions, task_id, "checkpoint", " screen stop ", "console")
        self.assertEqual(result["status"], "stop_requested")
        self.assertEqual(json.loads(jobs.stop_path(folder / "checkpoint.json").read_text())["actor"], "console")
        self.assertEqual(tasks.tail_audit(folder / "checkpoint.audit.jsonl", 1)[0]["actor"], "console")
        for mode, reason, actor in (("later", "r", "console"), ("now", " ", "console"), ("now", "r", "qwen")):
            self.assertEqual(tasks.stop_task(self.sessions, task_id, mode, reason, actor)["status"], "invalid_stop_request")
        self.assertEqual(tasks.stop_task(self.sessions, "../x", "now", "r", "operator")["status"],
                         "invalid_task_id_or_workspace")

    def test_tail_audit_filters_and_survives_bad_lines(self):
        path = self.sessions / "audit.jsonl"
        rows = [{"name": "read_file", "actor": "qwen", "n": i} for i in range(5)] + [{"name": "halt", "actor": "harness"}]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows) + "not json\n", encoding="utf-8")
        self.assertEqual([row.get("n") for row in tasks.tail_audit(path, 3)], [3, 4, None])
        self.assertEqual([row["n"] for row in tasks.tail_audit(path, 2, actors=("qwen",))], [3, 4])
        self.assertEqual(tasks.tail_audit(path, 5, names=("halt",)), [rows[-1]])
        self.assertEqual(tasks.tail_audit(self.sessions / "missing", 5), [])
        with self.assertRaises(ValueError):
            tasks.tail_audit(path, 0)

    def test_recent_speed_uses_the_timings_in_the_audit_logs(self):
        audit = [{"name": "read_file", "actor": "qwen", "at": i,
                  "timings": {"prompt_per_second": 100 + i, "predicted_per_second": 28 + i / 10}} for i in range(5)]
        self.task(checkpoint(), audit + [{"name": "halt", "actor": "harness", "timings": {}}])
        speed = tasks.recent_speed([self.sessions], 3)
        self.assertEqual(speed, {"samples": 3, "prompt_per_second": 103.0, "predicted_per_second": 28.3, "latest_at": 4})
        self.assertEqual(tasks.recent_speed([self.sessions / "none"]), {"samples": 0})


if __name__ == "__main__":
    unittest.main()
