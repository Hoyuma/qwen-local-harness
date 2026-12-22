"""Real child lifecycle with a synthetic server, no model or personal data."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from qwen_local_harness import demand, jobs, runtime, score_activity
from qwen_local_harness.console.app import inference_source
from qwen_local_harness.scores.pipeline import Pipeline
from qwen_local_harness.service import Service


class DemandTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        env = patch.dict(os.environ, QWEN_MODEL_LOCK_DIR=str(root))
        env.start()
        self.addCleanup(env.stop)
        (root / "owner").write_text("test", encoding="utf8")
        (root / "local.gguf").touch()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.cfg = dict(host="127.0.0.1", port=port, state_dir=root, startup_timeout=12,
                        owner_file=root / "owner", guard_actors={"test": ["console"]},
                        models={"test": {"gguf": str(root / "local.gguf")}},
                        args=[], env={"FAKE_VISION": "1", "FAKE_STARTUP_SECONDS": "0.01"},
                        command=[sys._base_executable, str(Path(__file__).with_name("fake_llama_server.py"))],
                        profiles={"standard": dict(model="test", ctx=4096, n_cpu_moe=0, parallel=1,
                                                   batch=128, ubatch=64, extra_args=[])})
        self.url = runtime.base_url(self.cfg)
        self.cancel = threading.Event()
        self.events = []

    def lease(self, seconds=20):
        return demand.VisionLease(self.cfg, {"allowed_profiles": ["standard"]}, "standard",
                                  self.cancel.is_set, self.events.append, seconds)

    def source(self):
        return inference_source(None, self.cfg, dict(base_url=self.url, status="stopped"), [])

    def activity(self):
        rows = score_activity.snapshot(self.url, jobs.live_holder(jobs.model_lock_path(self.url)))
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_live_progress_joins_lease_and_cleans_up_on_error(self):
        sources = type("VisionSources", (), {"__module__": "vision_session"})()
        state = dict(choices={}, metadata={"title": "private"}, reason="private")
        pipe = Pipeline(SimpleNamespace(sources=sources), self.cfg["state_dir"], state,
                        state.update, self.cancel, threading.RLock())

        def prepare():
            pipe.update(stage="Audiveris で認識", completed_pages=2, page=[1, 2, 3], span=[3, 3])
            self.assertEqual(self.activity()["phase"], "recognition")
            self.assertEqual(self.source(), "モデル停止中")
            owner = dict(jobs.identity(), kind="score", job_id="inference")
            with patch.object(demand, "waiting_owners", return_value=[jobs.identity(), owner]):
                self.assertEqual(self.activity()["position"], 2)
                self.assertIs(jobs.acquire(jobs.dev_lock_path(self.url), owner), True)
                self.assertIs(jobs.acquire(jobs.model_lock_path(self.url), owner), True)
                try:
                    pipe.update(stage="Qwen 画像校正", measures=32, mapped=True, unchecked=22,
                                target=[11, 12], calls=4, holds=[{"reason": "private"}])
                    row = self.activity()
                    self.assertEqual((row["phase"], row["status"]), ("inference", "running"))
                    self.assertEqual(self.source(), "奏 · 画像校正")
                    self.assertEqual(row["progress"]["checked"], 10)
                    self.assertEqual(row["progress"]["completed"], 2)
                    self.assertNotIn("private", json.dumps(row))
                    self.assertNotIn("pid", row)
                    marker, = self.cfg["state_dir"].glob("kanade-*.json")
                    self.assertNotIn(b"private", marker.read_bytes())
                finally:
                    jobs.release(jobs.model_lock_path(self.url), owner)
                    jobs.release(jobs.dev_lock_path(self.url), owner)
            raise ValueError("cancelled")

        with patch.dict(os.environ, KANADE_RUNTIME="", QWEN_RUNTIME_CONFIG=""), \
                patch.object(pipe, "_prepare", prepare), self.assertRaisesRegex(ValueError, "cancelled"):
            pipe.prepare()
        self.assertEqual(score_activity.snapshot(self.url, None), [])
        self.assertFalse(list(self.cfg["state_dir"].glob("kanade-*.json")))

    def test_shared_generate_tags_only_kanade_and_releases_after_inference(self):
        sources = SimpleNamespace(home=self.cfg["state_dir"], score_origin="kanade")
        service = Service(sources, 5180)

        def answer(*args, **kwargs):
            self.assertEqual(self.source(), "奏 · 画像校正")
            self.assertEqual(self.activity()["phase"], "inference")
            return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

        with patch.object(runtime, "http", side_effect=answer), \
                patch("qwen_local_harness.service.context_usage", return_value=(10, 4096)):
            response = service.generate(self.cfg, "console", [{"role": "user", "content": "test"}], 10, 0)
            self.assertEqual(response.status_code, 200)
        self.assertEqual(score_activity.snapshot(self.url, None), [])
        self.assertFalse(jobs.model_busy(self.url))

    def test_ignore_dead_worker_and_do_not_monitor_console(self):
        folder = self.cfg["state_dir"]
        (folder / "kanade-stale.json").write_text(json.dumps(dict(pid=os.getpid(), start=-1, progress={})))
        (folder / "kanade-invalid.json").write_bytes(b"{")
        pipe = SimpleNamespace(service=None, update=lambda **fields: None)
        with score_activity.progress(pipe):
            pipe.update(stage="原譜を検査")
            self.assertEqual(score_activity.snapshot(self.url, None), [])

    def test_own_child_reused_then_stopped_even_on_exception(self):
        with self.assertRaisesRegex(ValueError, "fixture"):
            with self.lease() as lease:
                self.assertIsNone(lease.child)
                endpoint = lease.acquire()
                self.assertNotEqual(endpoint["port"], self.cfg["port"])
                self.assertIs(lease.acquire(), endpoint)
                self.assertTrue(runtime.health(endpoint))
                self.assertEqual(self.activity()["phase"], "exclusive")
                self.assertIn("奏", self.source())
                raise ValueError("fixture")
        self.assertIsNotNone(lease.child.poll())
        self.assertFalse(jobs.model_busy(self.url))

    def test_queue_behind_development_and_borrow(self):
        owner = jobs.identity()
        path = jobs.dev_lock_path(self.url)
        self.assertIs(jobs.acquire(path, owner), True)

        def progress(text):
            if "番目" in text:
                self.assertEqual(demand.queued(self.url), ["奏・画像校正"])
                self.assertEqual(self.activity()["position"], 1)
                self.assertEqual(self.source(), "モデル停止中")
                jobs.release(path, owner)

        with patch.object(runtime, "health", return_value=True), \
                patch.object(runtime, "props", return_value={"vision": True, "model": "local.gguf", "n_ctx": 4096}), \
                patch.object(demand.procs, "popen") as spawn:
            with self.lease() as lease:
                lease.report = progress
                self.assertIs(lease.acquire(), self.cfg)
                self.assertFalse(jobs.live_holder(jobs.model_lock_path(self.url)))
                self.assertTrue(jobs.live_holder(path))
                self.assertEqual(self.activity()["phase"], "shared")
            spawn.assert_not_called()
        self.assertFalse(jobs.model_busy(self.url))
        self.assertEqual(demand.queued(self.url), [])

    def test_mismatched_context_is_not_borrowed(self):
        with patch.object(runtime, "health", return_value=True), patch.object(
            runtime, "props", return_value={"vision": True, "model": "local.gguf", "n_ctx": 16384}
        ), patch.object(demand.procs, "popen") as spawn:
            with self.lease() as lease:
                with self.assertRaisesRegex(demand.Unavailable, "16384.*4096"):
                    lease.acquire()
            spawn.assert_not_called()
            self.assertFalse(jobs.model_busy(self.url))

    def test_cancelled_wait_does_not_release_someone_elses_lock(self):
        path = jobs.dev_lock_path(self.url)
        self.assertIs(jobs.acquire(path, jobs.identity()), True)
        with self.lease() as lease:
            lease.report = lambda text: self.cancel.set() if "番目" in text else None
            with self.assertRaises(demand.Unavailable):
                lease.acquire()
        self.assertTrue(jobs.live_holder(path))
        self.assertEqual(demand.queued(self.url), [])

    def test_refusal_timeout_wrong_model_and_failed_start(self):
        with self.assertRaises(demand.Unavailable):
            self.lease(seconds=0).acquire()
        with patch.object(runtime, "health", return_value=True), \
                patch.object(runtime, "props", return_value={"vision": False}):
            with self.assertRaises(demand.Unavailable):
                self.lease().acquire()
        self.cfg["env"]["FAKE_VISION"] = "0"
        with self.lease() as lease:
            with self.assertRaises(demand.Unavailable):
                lease.acquire()
            self.assertIsNotNone(lease.child.poll())
        self.cfg["guard_actors"] = {}
        with self.assertRaises(demand.Unavailable):
            self.lease().acquire()
        self.assertFalse(jobs.model_busy(self.url))
