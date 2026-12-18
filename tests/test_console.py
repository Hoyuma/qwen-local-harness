"""C1, the read-only operator console: the protections (Host, Origin, the one-time login value,
the cookie, CSRF, the response headers, no CORS) and the read API on hand-made task folders, without
runtime settings and with the fake llama-server. Nothing here uses a model."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from qwen_local_harness import jobs, procs, runtime
from qwen_local_harness.console import __main__ as launcher
from qwen_local_harness.console import app as console_app
from qwen_local_harness.console.app import Console, create_app
from qwen_local_harness.console.data import Sources
from test_runtime import RuntimeFixture, free_port

PORT = 8090
ORIGIN = f"http://127.0.0.1:{PORT}"
JSON = {"Origin": ORIGIN, "Content-Type": "application/json", "X-Qwen-Console": "login"}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def write_task(sessions, status="paused", running=False):
    """A task folder as the harness leaves it: checkpoint, audit log and one job."""
    task_id = str(uuid.uuid4())
    run_dir = Path(sessions) / task_id
    (run_dir / "jobs").mkdir(parents=True)
    state = {"steps": 7, "pending": None, "final": None, "savings": 0, "tier": "deliberate", "think_used": 1,
             "objective": "Raise retries to 7", "write_paths": ["inventory.json"], "halted": status == "halted",
             "pause_reason": "needs_guidance" if status == "halted" else "step_limit",
             "project": {"autonomy": "auto-until-pr"}, "plan_updates": 2,
             "plan": {"goal": "Raise retries", "next": "Edit inventory.json",
                      "steps": [{"text": "Read the file", "status": "done"}, {"text": "Edit it", "status": "doing"}]},
             "reviews": [{"verdict": "reject", "reasons": "<script>alert(1)</script> Rule 2 failed"}],
             "behavior": {"results": [{"status": "failed", "passed": 0}]}}
    (run_dir / "checkpoint.json").write_text(json.dumps(state), encoding="utf-8")
    events = [
        {"name": "read_file", "actor": "qwen", "arguments": {"path": "inventory.json"}, "result": {"ok": True},
         "timings": {"prompt_per_second": 400.0, "predicted_per_second": 30.0}, "at": time.time()},
        {"name": "thinking", "actor": "harness", "result": {"step": 3, "requested": True, "tokens": 12}},
        {"name": "model_reply_rejected", "actor": "harness",
         "result": {"step": 4, "reason": "cut_off", "finish_reason": "length", "timings": {"x": 1}}},
        {"name": "run_tests", "actor": "qwen", "result": {"status": "passed", "passed": 1, "failed": 0,
                                                          "timed_out": False, "duration_ms": 1200}},
        {"name": "edit_file", "actor": "qwen", "arguments": {"path": "inventory.json"}, "result": {"diff": "x" * 9000}},
    ]
    (run_dir / "checkpoint.audit.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    job_id = str(uuid.uuid4())
    job = {"job_id": job_id, "task_id": task_id, "kind": "start", "status": "running" if running else "succeeded",
           "created_at": time.time(), "checkpoint": str(run_dir / "checkpoint.json"), "steps": 20,
           "uses_model": True, "path": str(run_dir / "jobs" / f"{job_id}.json")}
    if running:
        job["runner"] = jobs.identity()
    (run_dir / "jobs" / f"{job_id}.json").write_text(json.dumps(job), encoding="utf-8")
    return task_id


class ConsoleCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        (self.home / "gpu-owner.txt").write_text("harness\n", encoding="utf-8")
        self.clock = Clock()
        self.make(Sources(self.home, base_url=f"http://127.0.0.1:{free_port()}"))

    def make(self, sources):
        self.console = Console(PORT, sources, clock=self.clock)
        self.opened = []
        self.console.open_window = self.opened.append
        self.client = TestClient(create_app(self.console), base_url=ORIGIN)

    def login(self, client=None):
        client = client or self.client
        response = client.post("/login", json={"key": self.console.new_key()}, headers=JSON)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["csrf"]


class ProjectConfigEditingTests(ConsoleCase):
    def test_save_validated_config_and_reject_stale_or_invalid(self):
        parent = self.home / "example"
        (parent / "repo").mkdir(parents=True)
        config = parent / "qwen-project.toml"
        config.write_text('[write]\npaths = ["a.txt"]\n', encoding="utf-8")
        registry = self.home / "console" / "projects.toml"
        registry.parent.mkdir(parents=True)
        registry.write_text('[[project]]\nname = "example"\nparent = "../example"\n', encoding="utf-8")
        csrf = self.login()
        headers = {**JSON, "X-Qwen-Console": csrf}
        row = self.client.get("/api/projects").json()["projects"][0]
        payload = {"index": 0, "config": row["config"], "revision": row["config_revision"],
                   "content": '[write]\npaths = ["b.txt"]\n'}
        self.assertEqual(self.client.post("/api/project-config", json=payload, headers=headers).status_code, 200)
        self.assertIn("b.txt", config.read_text(encoding="utf-8"))
        self.assertEqual(self.client.post("/api/project-config", json=payload, headers=headers).status_code, 409)
        row = self.client.get("/api/projects").json()["projects"][0]
        payload.update(revision=row["config_revision"], content="invalid toml = [")
        self.assertEqual(self.client.post("/api/project-config", json=payload, headers=headers).status_code, 400)
        self.assertIn("b.txt", config.read_text(encoding="utf-8"))


class ProtectionTests(ConsoleCase):
    def test_host_must_be_the_console_itself(self):
        for host in ("evil.example:8090", "127.0.0.1:8091", "127.0.0.1", "[::1]:8090"):
            with self.subTest(host):
                response = self.client.get("/", headers={"Host": host})
                self.assertEqual(response.status_code, 421)
                self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get("/", headers={"Host": "localhost:8090"}).status_code, 200)

    def test_the_api_needs_the_cookie(self):
        for path in ("/api/status", "/api/tasks", "/api/projects", "/api/records", "/api/speed", "/api/server"):
            with self.subTest(path):
                self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get("/").status_code, 200)              # the page itself is public
        self.assertEqual(self.client.get("/static/app.js").status_code, 200)

    def test_login_checks_origin_type_and_header(self):
        key = self.console.new_key()
        cases = [({"Content-Type": "application/json", "X-Qwen-Console": "login"}, 403),           # no Origin
                 ({**JSON, "Origin": "http://localhost:8090"}, 403), ({**JSON, "Origin": "null"}, 403),
                 ({**JSON, "Content-Type": "text/plain"}, 415),
                 ({"Origin": ORIGIN, "Content-Type": "application/json"}, 403)]                    # no header
        for headers, code in cases:
            with self.subTest(headers):
                self.assertEqual(self.client.post("/login", content=json.dumps({"key": key}), headers=headers).status_code, code)
        form = self.client.post("/login", data={"key": key}, headers={"Origin": ORIGIN, "X-Qwen-Console": "x"})
        self.assertEqual(form.status_code, 415)
        self.assertEqual(self.client.post("/login", json={"key": "wrong"}, headers=JSON).status_code, 403)
        good = self.client.post("/login", json={"key": key}, headers=JSON)  # a wrong value does not use it up
        self.assertEqual(good.status_code, 200)
        cookie = good.headers["set-cookie"].lower()
        for part in ("qwen_console=", "httponly", "samesite=strict", "path=/"):
            self.assertIn(part, cookie)
        self.assertNotIn("max-age", cookie)
        self.assertEqual(self.client.get("/api/status").status_code, 200)

    def test_the_one_time_value_works_once_and_for_sixty_seconds(self):
        key = self.console.new_key()
        self.assertEqual(self.client.post("/login", json={"key": key}, headers=JSON).status_code, 200)
        other = TestClient(create_app(self.console), base_url=ORIGIN)
        self.assertEqual(other.post("/login", json={"key": key}, headers=JSON).status_code, 403)
        late = self.console.new_key()
        self.clock.now += console_app.KEY_SECONDS + 1
        self.assertEqual(other.post("/login", json={"key": late}, headers=JSON).status_code, 403)
        older, newer = self.console.new_key(), self.console.new_key()
        self.assertEqual(other.post("/login", json={"key": older}, headers=JSON).status_code, 403)
        self.assertEqual(other.post("/login", json={"key": newer}, headers=JSON).status_code, 200)

    def test_posts_under_api_need_the_session_csrf_value(self):
        csrf = self.login()
        beat = {"Origin": ORIGIN, "Content-Type": "application/json"}
        self.assertEqual(self.client.post("/api/heartbeat", json={}, headers={**beat, "X-Qwen-Console": "login"}).status_code, 403)
        self.assertEqual(self.client.post("/api/heartbeat", json={}, headers={**beat, "X-Qwen-Console": csrf}).status_code, 200)
        self.assertEqual(self.client.post("/api/heartbeat", json={}, headers={**beat, "Origin": "http://evil.example",
                                                                               "X-Qwen-Console": csrf}).status_code, 403)
        stranger = TestClient(create_app(self.console), base_url=ORIGIN)
        self.assertEqual(stranger.post("/api/heartbeat", json={}, headers={**beat, "X-Qwen-Console": csrf}).status_code, 401)

    def test_headers_on_every_answer_and_no_cors(self):
        self.login()
        asks = {"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"}
        for method, path in (("GET", "/"), ("GET", "/api/status"), ("GET", "/static/style.css"),
                             ("GET", "/missing"), ("OPTIONS", "/api/status"), ("GET", "/api/tasks/not-a-uuid")):
            with self.subTest(path=path, method=method):
                response = self.client.request(method, path, headers=asks)
                self.assertEqual(response.headers["content-security-policy"], "default-src 'self'; frame-ancestors 'none'")
                self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertFalse([name for name in response.headers if name.lower().startswith("access-control-")])
        for method in ("PUT", "DELETE", "PATCH", "OPTIONS"):
            self.assertEqual(self.client.request(method, "/api/status").status_code, 405)

    def test_only_operator_routes_allow_writes(self):
        posts = sorted(route.path for route in console_app.ROUTES if "POST" in (getattr(route, "methods", None) or ()))
        self.assertEqual(posts, ["/api/heartbeat", "/api/manage", "/api/project-config", "/login", "/reopen"])
        others = {method for route in console_app.ROUTES for method in (getattr(route, "methods", None) or ())}
        self.assertEqual(others - {"GET", "HEAD", "POST"}, set())

    def test_the_page_writes_text_only_and_loads_nothing_from_outside(self):
        for name in ("index.html", "app.js", "style.css"):
            source = (console_app.STATIC / name).read_text(encoding="utf-8")
            with self.subTest(name):
                for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                               "new Function", "https://", "<script>", "style="):
                    self.assertNotIn(banned, source)
        page = self.client.get("/").text
        self.assertIn('<script type="module" src="/static/app.js">', page)

    def test_reopen_opens_a_window_without_returning_the_value(self):
        headers = {**JSON, "X-Qwen-Console": "reopen"}
        response = self.client.post("/reopen", json={}, headers=headers)
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(len(self.opened), 1)
        self.assertRegex(self.opened[0], r"^http://127\.0\.0\.1:8090/#k=[A-Za-z0-9_-]{40,}$")
        self.assertNotIn(self.opened[0].split("#k=")[1], response.text)
        self.assertEqual(self.client.post("/reopen", json={}, headers=headers).status_code, 429)
        self.assertEqual(self.client.post("/reopen", json={}, headers={**headers, "Origin": "http://evil.example"}).status_code, 403)
        self.clock.now += console_app.REOPEN_SECONDS + 1
        self.assertEqual(self.client.post("/reopen", json={}, headers=headers).status_code, 200)
        self.assertEqual(len(self.opened), 2)
        key = self.opened[1].split("#k=")[1]
        self.assertEqual(self.client.post("/login", json={"key": key}, headers=JSON).status_code, 200)

    def test_idle_after_fifteen_minutes_without_api_calls(self):
        self.login()
        self.clock.now += console_app.IDLE_SECONDS - 10
        self.assertFalse(self.console.idle())
        self.client.get("/api/speed")
        self.clock.now += console_app.IDLE_SECONDS - 10
        self.assertFalse(self.console.idle())
        self.clock.now += 20
        self.assertTrue(self.console.idle())
        self.client.get("/")                     # the page alone is not activity
        self.assertTrue(self.console.idle())


class ReadTests(ConsoleCase):
    def setUp(self):
        super().setUp()
        self.parent = self.home / "work" / "inventory"
        (self.parent / "repo").mkdir(parents=True)
        (self.parent / "prepared.json").write_text("{}", encoding="utf-8")
        (self.parent / "qwen-project.toml").write_text('autonomy = "auto-until-pr"\n[runtime]\nallowed_profiles = ["standard"]\n',
                                                       encoding="utf-8")
        self.halted = write_task(self.parent / "sessions", status="halted")
        self.legacy = self.home / "old"
        legacy_sessions = self.home / "old-sessions"
        self.running = write_task(legacy_sessions, running=True)
        self.legacy.mkdir()
        (self.legacy / ".mcp.json").write_text(json.dumps({"mcpServers": {"qwen": {"command": "python", "env": {
            "QWEN_AGENT_SESSIONS": str(legacy_sessions), "QWEN_AGENT_WORKSPACE": str(self.legacy / "repo"),
            "QWEN_BASE_URL": "http://127.0.0.1:8081"}}}}), encoding="utf-8")
        (self.home / "console").mkdir()
        self.registry = self.home / "console" / "projects.toml"
        self.registry.write_text(
            f'[[project]]\nname = "inventory"\nparent = {json.dumps(str(self.parent))}\n'
            f'[[project]]\nname = "old"\nparent = "../old"\n'
            f'[[project]]\nname = "gone"\nparent = {json.dumps(str(self.home / "missing"))}\n', encoding="utf-8")
        self.login()

    def test_status_without_runtime_settings(self):
        status = self.client.get("/api/status").json()
        self.assertEqual(status["server"]["status"], "stopped")
        self.assertEqual(status["server"]["gpu_owner"], "harness")
        self.assertFalse(status["config"]["loaded"])
        self.assertIsNone(status["config"]["error"])
        self.assertEqual([row["task_id"] for row in status["running"]], [self.running])
        kinds = {note["kind"] for note in status["attention"]}
        self.assertTrue({"halted", "project_error"} <= kinds, status["attention"])
        self.assertEqual(status["counts"], {"projects": 3, "tasks": 2})

    def test_projects_read_both_layouts(self):
        projects = self.client.get("/api/projects").json()
        rows = {row["name"]: row for row in projects["projects"]}
        self.assertEqual(rows["inventory"]["layout"], "prepared")
        self.assertEqual(rows["inventory"]["autonomy"], "auto-until-pr")
        self.assertEqual(rows["inventory"]["runtime"], {"allowed_profiles": ["standard"]})
        self.assertEqual(rows["inventory"]["tasks"], 1)
        self.assertEqual(rows["old"]["layout"], "legacy")
        self.assertEqual(rows["old"]["tasks"], 1)
        self.assertIn("does not exist", rows["gone"]["error"])
        self.registry.unlink()
        empty = self.client.get("/api/projects").json()
        self.assertEqual((empty["exists"], empty["projects"]), (False, []))
        self.assertIn("[[project]]", empty["example"])
        self.registry.write_text("project = 3\n", encoding="utf-8")
        self.assertIn("array of tables", self.client.get("/api/projects").json()["error"])

    def test_task_list_detail_and_audit(self):
        listed = self.client.get("/api/tasks").json()["tasks"]
        self.assertEqual({row["task_id"]: row["project"] for row in listed}, {self.halted: "inventory", self.running: "old"})
        detail = self.client.get(f"/api/tasks/{self.halted}").json()
        self.assertEqual(detail["summary"]["status"], "halted")
        self.assertEqual(detail["tier"], "deliberate")
        self.assertEqual(detail["plan"]["steps"][1]["status"], "doing")
        self.assertEqual(detail["run_tests"][0]["duration_ms"], 1200)
        self.assertEqual(detail["rejected_replies"], [{"step": 4, "reason": "cut_off", "finish_reason": "length"}])
        self.assertEqual(detail["thinking"][0]["tokens"], 12)
        self.assertEqual(detail["reviews"][0]["reasons"], "<script>alert(1)</script> Rule 2 failed")  # shown as text
        self.assertEqual(detail["jobs"][0]["kind"], "start")
        running = self.client.get(f"/api/tasks/{self.running}").json()
        self.assertEqual(running["jobs"][0]["status"], "running")
        audit = self.client.get(f"/api/tasks/{self.halted}/audit", params={"names": "run_tests,edit_file"}).json()["events"]
        self.assertEqual([event["name"] for event in audit], ["run_tests", "edit_file"])
        self.assertLess(len(audit[1]["result"]["diff"]), 1600)
        self.assertEqual(len(self.client.get(f"/api/tasks/{self.halted}/audit", params={"n": "2"}).json()["events"]), 2)
        self.assertEqual(self.client.get(f"/api/tasks/{self.halted}/audit", params={"actors": "harness"}).json()["events"][0]["name"],
                         "thinking")
        self.assertEqual(self.client.get(f"/api/tasks/{self.halted}/audit", params={"n": "5000"}).status_code, 400)
        self.assertEqual(self.client.get("/api/tasks/not-a-uuid").status_code, 404)
        self.assertEqual(self.client.get(f"/api/tasks/{uuid.uuid4()}").status_code, 404)
        self.assertEqual(self.client.get("/api/tasks/..%2F..%2Fconsole/audit").status_code, 404)

    def test_speed_and_records_without_settings(self):
        speed = self.client.get("/api/speed").json()
        self.assertEqual((speed["samples"], speed["prompt_per_second"]), (2, 400.0))
        (self.home / "gpu-owner-history.jsonl").write_text(json.dumps({"from": "user", "to": "harness", "actor": "operator",
                                                                       "reason": "x", "at": 1}) + "\n", encoding="utf-8")
        records = self.client.get("/api/records").json()
        self.assertEqual((records["runtime"], records["owner_history"][0]["to"]), ([], "harness"))

    def test_nothing_is_written_outside_orphan_bookkeeping(self):
        before = {path: path.stat().st_mtime_ns for path in self.home.rglob("*") if path.is_file()}
        for path in ("/api/status", "/api/tasks", f"/api/tasks/{self.halted}", f"/api/tasks/{self.running}",
                     f"/api/tasks/{self.halted}/audit", "/api/records", "/api/projects", "/api/speed"):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        after = {path: path.stat().st_mtime_ns for path in self.home.rglob("*") if path.is_file()}
        self.assertEqual(before, after)


class FakeServerTests(RuntimeFixture):
    """With qwen-runtime.toml and the fake llama-server, and without settings pointed at it."""

    def client(self, sources):
        console = Console(PORT, sources)
        client = TestClient(create_app(console), base_url=ORIGIN)
        client.post("/login", json={"key": console.new_key()}, headers=JSON)
        return client

    def test_settings_status_profiles_log_and_records(self):
        client = self.client(Sources(self.root, runtime_config=self.config))
        self.assertEqual(client.get("/api/status").json()["server"]["status"], "stopped")
        self.start_standard()
        client = self.client(Sources(self.root, runtime_config=self.config))
        status = client.get("/api/status").json()
        self.assertTrue(status["config"]["loaded"])
        self.assertEqual((status["server"]["status"], status["server"]["managed"], status["server"]["profile"]),
                         ("running", True, "standard"))
        found = {"port": self.cfg["port"], "listening": []}
        with patch.object(runtime, "find_server", return_value=found) as finder:
            server = client.get("/api/server").json()
            client.get("/api/server")
        self.assertEqual(finder.call_count, 1)                      # reused for FIND_SECONDS
        self.assertIn("standard", server["profiles"]["profiles"])
        self.assertTrue(server["log"]["path"].endswith(".log"))
        self.assertEqual(server["find_server"], found)
        records = client.get("/api/records").json()
        self.assertEqual(records["runtime"][-1]["name"], "start")

    def test_without_settings_the_base_url_is_read(self):
        self.start_standard()
        (self.root / "elsewhere").mkdir()
        client = self.client(Sources(self.root / "elsewhere", runtime_config=None, base_url=runtime.base_url(self.cfg)))
        with patch.dict("os.environ", {"QWEN_RUNTIME_CONFIG": ""}):
            status = client.get("/api/status").json()
        self.assertEqual((status["server"]["status"], status["server"]["external"]), ("running", True))
        self.assertEqual(status["server"]["props"]["n_ctx"], 16384)

    def test_a_broken_settings_file_is_reported(self):
        self.config.write_text("[server]\nhost = '10.0.0.1'\n", encoding="utf-8")
        status = self.client(Sources(self.root, runtime_config=self.config, base_url="http://127.0.0.1:9")).get("/api/status").json()
        self.assertIn("loopback", status["config"]["error"])
        self.assertEqual(status["attention"][0]["kind"], "config_error")


class LauncherTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.lock = self.home / "console" / "console.lock"

    def launch(self, *extra):
        env = {**os.environ, "QWEN_RUNTIME_CONFIG": "", "QWEN_BASE_URL": f"http://127.0.0.1:{free_port()}"}
        return procs.popen([sys.executable, "-m", "qwen_local_harness.console", "--home", str(self.home),
                                 "--no-window", *extra], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, env=env)

    def test_free_port_skips_ports_in_use(self):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            port = taken.getsockname()[1]
            self.assertIsNone(launcher.free_port([port]))
            self.assertEqual(launcher.free_port([port, free_port()]) is not None, True)

    def test_one_console_per_home_a_second_start_reopens_and_idle_ends_it(self):
        first = self.launch("--idle-minutes", "1")
        self.addCleanup(lambda: first.poll() is None and (first.kill(), first.wait(10)))
        url = first.stdout.readline().strip()
        self.assertRegex(url, r"^http://127\.0\.0\.1:80(9\d)/#k=[A-Za-z0-9_-]{40,}$")
        holder = json.loads(self.lock.read_text(encoding="utf-8"))
        self.assertEqual(holder["port"], int(url.split(":")[2][:4]))   # (pid: the venv launcher starts a child)
        second = self.launch()
        out, _ = second.communicate(timeout=30)
        self.assertEqual(second.returncode, 0, out)
        self.assertIn("already running", out)
        again = first.stdout.readline().strip()
        self.assertTrue(again.startswith(url.split("#")[0]) and again != url)
        first.kill()
        first.wait(10)
        first.stdout.close()
        self.assertTrue(self.lock.exists())                                # killed: the lock is stale
        third = self.launch("--idle-minutes", "0")                          # reclaims it, then idles out
        out, _ = third.communicate(timeout=60)
        self.assertEqual(third.returncode, 0, out)
        self.assertFalse(self.lock.exists())


if __name__ == "__main__":
    unittest.main()
