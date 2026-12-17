"""Development jobs, chat and apps share one model: jobs.take_turn, the service queue and runtime."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_runtime import RuntimeFixture

from qwen_local_harness import jobs, runtime, service
from qwen_local_harness.console.data import Sources

URL = "http://127.0.0.1:18099"


class TurnTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        patcher = patch.dict(os.environ, {"QWEN_MODEL_LOCK_DIR": self.temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.temp.cleanup)
        self.me = jobs.identity()

    def test_a_step_holds_the_model_only_for_its_turn(self):
        owner = {**self.me, "job_id": "step"}
        # The first step on a machine finds no lock folder yet.
        os.environ["QWEN_MODEL_LOCK_DIR"] = str(Path(self.temp.name) / "new")
        self.assertLess(jobs.take_turn(owner, base_url=URL), 1)
        self.assertEqual(jobs.model_busy(URL)["job_id"], "step")
        self.assertFalse(jobs.dev_wait_path(URL).exists())
        jobs.end_turn(owner, base_url=URL)
        self.assertIsNone(jobs.model_busy(URL))

    def test_a_step_waits_for_a_request_and_says_it_waits(self):
        other = {**self.me, "job_id": "inference"}
        self.assertIs(jobs.acquire(jobs.model_lock_path(URL), other), True)
        seen = []

        def answer():
            time.sleep(0.5)
            seen.append(jobs.live_holder(jobs.dev_wait_path(URL)))
            jobs.release(jobs.model_lock_path(URL), other)
        threading.Thread(target=answer).start()
        waited = jobs.take_turn({**self.me, "job_id": "step"}, base_url=URL)
        self.assertGreaterEqual(waited, 0.4)
        self.assertEqual(seen[0]["job_id"], "step")       # chat and apps saw the job waiting
        self.assertFalse(jobs.dev_wait_path(URL).exists())

    def test_a_stop_request_ends_the_wait(self):
        self.assertIs(jobs.acquire(jobs.model_lock_path(URL), {**self.me, "job_id": "inference"}), True)
        with self.assertRaises(jobs.ModelWaitStopped):
            jobs.take_turn({**self.me, "job_id": "step"}, stop=lambda: True, base_url=URL)
        self.assertFalse(jobs.dev_wait_path(URL).exists())

    def test_a_step_lets_one_waiting_request_go_first(self):
        waiting = {**self.me, "job_id": "inference"}
        jobs.inference_wait_path(URL).parent.mkdir(parents=True, exist_ok=True)
        jobs.inference_wait_path(URL).write_text(json.dumps(waiting))
        order = []

        def request():
            time.sleep(0.2)
            self.assertIs(jobs.acquire(jobs.model_lock_path(URL), waiting), True)
            jobs.release(jobs.inference_wait_path(URL), waiting)
            order.append("request")
            time.sleep(0.3)
            jobs.release(jobs.model_lock_path(URL), waiting)
        thread = threading.Thread(target=request)
        thread.start()
        jobs.take_turn({**self.me, "job_id": "step"}, base_url=URL)
        order.append("step")
        thread.join()
        self.assertEqual(order, ["request", "step"])

    def test_a_dead_marker_is_ignored(self):
        dead = {"pid": 2**22 + 12345, "start": "x", "job_id": "step"}
        jobs.dev_wait_path(URL).parent.mkdir(parents=True, exist_ok=True)
        jobs.dev_wait_path(URL).write_text(json.dumps(dead))
        self.assertIsNone(jobs.live_holder(jobs.dev_wait_path(URL)))


class ServiceYieldsTests(RuntimeFixture):
    def setUp(self):
        super().setUp()
        self.config.write_text(self.config.read_text().replace(
            "[guard]", '[guard]\nactors={harness=["api","console","operator","claude"]}'))
        self.cfg = runtime.load(self.config)
        self.service = service.Service(Sources(self.root), 18788, self.project)
        self.url = runtime.base_url(self.cfg)
        self.me = jobs.identity()

    def ask(self):
        reply = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        with (
            patch.object(service, "context_usage", return_value=(10, 4096)),
            patch.object(runtime, "http", return_value=reply),
            patch.object(service, "CONSOLE_WAIT", 1),
        ):
            return self.service.generate(self.cfg, "console", [{"role": "user", "content": "hi"}], 16, 0.5)

    def test_an_app_waits_while_a_development_step_waits(self):
        step = {**self.me, "job_id": "step"}
        jobs.dev_wait_path(self.url).parent.mkdir(parents=True, exist_ok=True)
        jobs.dev_wait_path(self.url).write_text(json.dumps(step))
        self.assertEqual(self.ask().status_code, 409)          # the model was free, but the job goes first
        self.assertFalse(jobs.inference_wait_path(self.url).exists())
        jobs.dev_wait_path(self.url).unlink()
        self.assertEqual(self.ask().status_code, 200)
        self.assertIsNone(jobs.live_holder(jobs.model_lock_path(self.url)))

    def test_an_app_is_answered_between_the_steps_of_a_running_job(self):
        job = {**self.me, "job_id": "job-1", "task_id": "t", "checkpoint": str(self.root / "c.json")}
        self.assertIs(jobs.acquire(jobs.dev_lock_path(self.url), job), True)
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(jobs.live_holder(jobs.dev_lock_path(self.url))["job_id"], "job-1")
        self.assertIsNone(jobs.live_holder(jobs.model_lock_path(self.url)))

    def test_runtime_changes_wait_for_the_whole_job(self):
        self.start_standard()
        checkpoint = self.root / "task" / "checkpoint.json"
        checkpoint.parent.mkdir()
        job = {**self.me, "job_id": "job-1", "task_id": "task-1", "checkpoint": str(checkpoint)}
        self.assertIs(jobs.acquire(jobs.dev_lock_path(self.url), job), True)
        # Between two steps the model lock is free, yet the server must not restart.
        self.assertEqual(runtime.stop(self.cfg, "between steps", "claude")["status"], "model_busy")
        self.assertEqual(runtime.set_owner(self.cfg, "user", "x", "operator")["status"], "model_busy")
        with patch.dict(self.cfg, pause_timeout=1):
            me, paused, busy = runtime.take_model_lock(self.cfg, True, "need 32K")
        self.assertIsNone(me)
        self.assertEqual(busy["status"], "pause_timeout")
        self.assertEqual(paused, ["task-1"])
        self.assertIn("need 32K", jobs.stop_requested(checkpoint)["reason"])
        self.assertEqual(jobs.live_holder(jobs.dev_lock_path(self.url))["job_id"], "job-1")
        jobs.release(jobs.dev_lock_path(self.url), job)
        me, _, busy = runtime.take_model_lock(self.cfg, False, "free")
        self.assertIsNone(busy)
        self.assertEqual(jobs.model_busy(self.url)["job_id"], "runtime")
        runtime.release_model_lock(self.cfg, me)
        self.assertIsNone(jobs.model_busy(self.url))


if __name__ == "__main__":
    unittest.main()
