"""Real child lifecycle with a synthetic server, no model or personal data."""
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from qwen_local_harness import demand, jobs, runtime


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

    def test_own_child_reused_then_stopped_even_on_exception(self):
        with self.assertRaisesRegex(ValueError, "fixture"):
            with self.lease() as lease:
                self.assertIsNone(lease.child)
                endpoint = lease.acquire()
                self.assertNotEqual(endpoint["port"], self.cfg["port"])
                self.assertIs(lease.acquire(), endpoint)
                self.assertTrue(runtime.health(endpoint))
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
                jobs.release(path, owner)

        with patch.object(runtime, "health", return_value=True), \
                patch.object(runtime, "props", return_value={"vision": True, "model": "local.gguf"}), \
                patch.object(demand.procs, "popen") as spawn:
            with self.lease() as lease:
                lease.report = progress
                self.assertIs(lease.acquire(), self.cfg)
                self.assertFalse(jobs.live_holder(jobs.model_lock_path(self.url)))
                self.assertTrue(jobs.live_holder(path))
            spawn.assert_not_called()
        self.assertFalse(jobs.model_busy(self.url))
        self.assertEqual(demand.queued(self.url), [])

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
