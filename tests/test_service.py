import io
import hashlib
import json
import os
import socket
import time
from unittest.mock import patch

from PIL import Image
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from test_runtime import RuntimeFixture

from qwen_local_harness import jobs, runtime, vision
from qwen_local_harness.console.data import Sources
from qwen_local_harness.service import Service


class GatewayTests(RuntimeFixture):
    def setUp(self):
        super().setUp()
        self.config.write_text(
            self.config.read_text().replace(
                "[guard]", '[guard]\nactors={harness=["api","console","operator","claude"]}'
            )
        )
        self.service = Service(Sources(self.root), 18787, self.project)
        self.web = TestClient(
            Starlette(
                routes=[
                    Route("/control", self.service.control, methods=["POST"]),
                    Route("/{path:path}", self.service.external, methods=["GET", "POST", "DELETE"]),
                ]
            ),
            base_url=self.service.url,
        )

    def issue(self, scope):
        result = self.web.post(
            "/control", json={"op": "issue", "name": "client", "scope": scope, "rpm": 60}
        ).json()
        return result["id"], {"Authorization": "Bearer " + result["token"]}

    def test_inline_ocr(self):
        _, headers = self.issue("inference")
        buf = io.BytesIO()
        Image.new("RGB", (32, 32)).save(buf, format="PNG")
        url = vision.inline_url(buf.getvalue(), "image/png")
        image = {"type": "image_url", "image_url": {"url": url}}
        parts = [{"type": "text", "text": "転記"}, image]
        body = {"model": "qwen-local", "messages": [{"role": "user", "content": parts}]}

        def post():
            return self.web.post("/v1/chat/completions", json=body, headers=headers)

        with patch.object(runtime, "http") as upstream, patch(
            "qwen_local_harness.service.context_usage", return_value=(24, 8192)
        ) as usage:
            upstream.side_effect = [
                {"modalities": {"vision": True}},
                {"choices": [{"message": {"content": "回答"}, "finish_reason": "stop"}]},
                {"modalities": {"vision": False}},
            ]
            self.assertEqual(post().status_code, 200)
            self.assertEqual(usage.call_args.args[1], [{"role": "user", "content": "転記"}])
            self.assertEqual(upstream.call_args.args[2]["messages"], body["messages"])
            self.assertEqual(upstream.call_args.args[2]["max_tokens"], 4096)
            self.assertEqual(post().json()["status"], "vision_unavailable")
            for bad in ("https://example.org/image", "file:///tmp/image", "data:image/png;base64,ZmFrZQ==",
                        url.replace("png", "jpeg"), "data:image/png;base64,!"):
                image["image_url"]["url"] = bad
                self.assertEqual(post().json()["status"], "invalid_image")
            self.assertEqual(upstream.call_count, 3)

    def test_reject_second_service_on_listening_port(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            self.service.port = listener.getsockname()[1]
            with self.assertRaises(SystemExit):
                self.service.start()

    def test_desktop_lifecycle(self):
        with patch.object(runtime, "start", return_value={"status": "started"}) as start:
            self.service.start_profile("missing")
            start.assert_not_called()
        self.service.active = "client"
        self.assertEqual(self.service.exit_app().status_code, 409)
        self.service.active = None
        with patch.object(runtime, "managed", return_value={"pid": 42}), patch.object(
            runtime, "stop", return_value={"status": "model_busy"}
        ):
            self.assertEqual(self.service.exit_app().status_code, 409)

    def test_text_boundary(self):
        uid, headers = self.issue("inference")
        self.assertEqual(self.web.get("/v1/models").status_code, 401)
        self.assertEqual(self.web.get("/management/runtime", headers=headers).status_code, 403)
        self.assertEqual(self.web.get("/v1/models", headers=headers).status_code, 200)
        body = {
            "model": "qwen-local",
            "messages": [{"role": "system", "content": "要約"}, {"role": "user", "content": "private text"}],
        }
        url = "/v1/chat/completions"
        self.assertEqual(self.web.post(url, json=dict(body, tools=[]), headers=headers).status_code, 422)
        with (
            patch("qwen_local_harness.service.context_usage", return_value=(512, 8192)),
            patch.object(
                runtime,
                "http",
                return_value={"choices": [{"message": {"content": "回答"}, "finish_reason": "stop"}]},
            ) as upstream,
        ):
            result = self.web.post(url, json=body, headers=headers).json()
            self.assertEqual(result["choices"][0]["message"]["content"], "回答")
            self.assertEqual(upstream.call_args.args[2]["messages"], body["messages"])
            self.assertEqual(upstream.call_args.args[2]["max_tokens"], 4096)
        self.assertNotIn("private text", json.dumps(self.service.sql("SELECT * FROM usage")))
        self.web.post("/control", json={"op": "revoke", "id": uid})
        self.assertEqual(self.web.get("/v1/models", headers=headers).status_code, 401)

    def test_tuzuri_json_schema_forwarded_and_invalid_formats_rejected(self):
        _, headers = self.issue("inference")
        url = "/v1/chat/completions"
        fmt = {"type": "json_schema", "json_schema": {"name": "tuzuri_answer", "strict": False,
               "schema": {"type": "object", "properties": {"answer": {"type": "string"}}}}}
        body = {"model": "qwen-local", "messages": [{"role": "user", "content": "まとめて"}],
                "response_format": fmt}
        with (patch("qwen_local_harness.service.context_usage", return_value=(10, 32768)),
              patch.object(runtime, "http", return_value={"choices": [{"message": {"content": '{"answer":"ok"}'},
                                                                    "finish_reason": "length"}]}) as upstream):
            result = self.web.post(url, json=body, headers=headers)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["choices"][0]["message"]["content"], '{"answer":"ok"}')
            self.assertEqual(result.json()["choices"][0]["finish_reason"], "length")
            self.assertEqual(upstream.call_args.args[2]["response_format"], fmt)
            self.assertEqual(upstream.call_args.args[2]["max_tokens"], 4096)
            self.assertEqual(upstream.call_args.kwargs["timeout"], 1500)
            self.assertEqual(self.web.post(url, json=dict(body, max_tokens=8192), headers=headers).status_code, 200)
            self.assertEqual(upstream.call_args.args[2]["max_tokens"], 8192)
            self.assertEqual(self.web.post(url, json=dict(body, max_tokens=16385), headers=headers).status_code, 422)
            for bad in (None, {}, {"type": "json_object"},
                        {"type": "json_schema", "json_schema": {"name": "x", "schema": []}},
                        {"type": "json_schema", "json_schema": {"name": "x", "schema": {}, "strict": "false"}}):
                self.assertEqual(self.web.post(url, json=dict(body, response_format=bad), headers=headers).status_code, 422)
            self.assertEqual(upstream.call_count, 2)

    def test_large_japanese_body_is_checked_before_generation(self):
        _, headers = self.issue("inference")
        body = {"model": "qwen-local", "messages": [{"role": "user", "content": "文書" * 60000}]}
        with patch.object(
            runtime,
            "http",
            side_effect=[
                {"default_generation_settings": {"n_ctx": 32768}},
                {"prompt": "rendered"},
                {"tokens": [1] * 32257},
            ],
        ) as upstream:
            result = self.web.post("/v1/chat/completions", json=body, headers=headers)
        self.assertEqual(result.status_code, 413)
        self.assertEqual(result.json()["prompt_tokens"], 32257)
        self.assertEqual(upstream.call_count, 3)
        self.assertNotIn("文書", result.text)

    def test_resume_passes_configured_endpoint_to_worker(self):
        folder = self.root / "session"
        folder.mkdir()
        project = {"workspace": str(self.root)}
        (folder / "checkpoint.json").write_text(json.dumps({**project, "steps": 2, "pause_reason":"step_budget"}))
        endpoint = runtime.base_url(self.cfg)
        with (
            patch.dict(os.environ, {"QWEN_BASE_URL": "http://127.0.0.1:8081"}),
            patch.object(self.service.sources, "find_task", return_value=(project, folder)),
            patch.object(runtime, "health", return_value=True) as health,
            patch.object(jobs, "spawn") as spawn,
        ):
            spawn.return_value = (type("Process", (), {"pid": os.getpid()})(), False)
            result = self.web.post("/control", json={"op": "resume_task", "task_id": folder.name,
                "revision": hashlib.sha256((folder / "checkpoint.json").read_bytes()).hexdigest()})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(runtime.base_url(health.call_args.args[0]), endpoint)
            self.assertEqual(spawn.call_args.kwargs["env"]["QWEN_BASE_URL"], endpoint)
            self.assertEqual(os.environ["QWEN_BASE_URL"], "http://127.0.0.1:8081")

    def test_review_and_archive_controls(self):
        folder = self.root / "session"
        folder.mkdir()
        project = {"workspace": str(self.root)}
        state = folder / "checkpoint.json"
        data = dict(**project, steps=1, pending=False, savings=[], final=None, pause_reason="step_budget")
        with patch.object(self.service.sources, "find_task", return_value=(project, folder)), patch.object(runtime, "health", return_value=True):
            for key, value in [("operator_accepted", True), ("behavior", {"pending": {"id": 1}}),
                               ("flow", {"parent":"codex"}), ("pause_reason","needs_guidance")]:
                state.write_text(json.dumps({**data, key: value}))
                result = self.web.post("/control", json={"op":"resume_task", "task_id":folder.name,
                    "revision":hashlib.sha256(state.read_bytes()).hexdigest()})
                self.assertEqual(result.status_code, 409)
            request = {"op":"archive_task", "task_id":folder.name, "archive":True}
            self.assertEqual(self.web.post("/control", json=request).status_code, 409)
            state.write_text(json.dumps({**data, "operator_accepted": True}))
            original = state.read_bytes()
            self.assertEqual(self.web.post("/control", json=request).json()["status"], "archived")
            self.assertTrue((folder / "ARCHIVED").exists())
            self.web.post("/control", json={**request, "archive": False})
            self.assertFalse((folder / "ARCHIVED").exists())
            self.assertEqual(original, state.read_bytes())

    def test_inference_attribution(self):
        from types import SimpleNamespace
        from qwen_local_harness.console.app import inference_source
        console = SimpleNamespace(service=self.service)
        uid, _ = self.issue("inference")
        server = {"status":"running", "base_url":runtime.base_url(self.cfg)}
        rows = [dict(task_id="abc", project="example", title="修正")]
        def source():
            return inference_source(console, self.cfg, server, rows)
        with patch.object(jobs, "live_holder") as live, patch.object(runtime, "http") as http:
            live.return_value = None
            http.return_value = [{"is_processing": False}]
            self.assertEqual(source(), "待機中")
            http.return_value = [{"is_processing": True}]
            self.assertEqual(source(), "不明")
            live.return_value = dict(job_id="step", task_id="abc")
            self.assertEqual(source(), "開発 · example / 修正")
            live.return_value = dict(job_id="inference", pid=os.getpid())
            self.service.active = "console"
            self.assertEqual(source(), "チャット")
            self.service.active = uid
            self.assertEqual(source(), "API · client")

    def test_changes(self):
        uid, headers = self.issue("runtime.write")
        headers["Idempotency-Key"] = "first"
        url = "/management/runtime/changes"
        rev = self.web.get("/management/runtime", headers=headers).json()["revision"]
        data = {"profile": "standard", "reason": "test", "expected_revision": rev}
        self.assertEqual(self.web.post(url, headers=headers, json=dict(data, command="x")).status_code, 422)
        self.assertEqual(
            self.web.post(url, headers=headers, json=dict(data, expected_revision="old")).status_code, 409
        )
        with patch.object(runtime, "start", return_value={"status": "model_busy"}):
            data.update(when="when_idle")
            result = self.web.post(url, headers=headers, json=data)
            self.assertEqual(result.status_code, 202, result.text)
            cid = result.json()["id"]
            self.assertEqual(self.web.post(url, headers=headers, json=data).json()["id"], cid)
            time.sleep(0.1)
            self.assertEqual(
                self.web.delete("/management/changes/" + cid, headers=headers).json()["status"], "cancelled"
            )

    def test_chat_reports_invalid_markup_and_final_disables_tools(self):
        request = {"op": "agent", "settings": {"mode": "ask", "web": True},
                   "messages": [{"role": "user", "content": "summarize"}]}
        message = {"content": "<tool_call><function=list_files></function></tool_call>"}
        with (
            patch("qwen_local_harness.service.context_usage", return_value=(10, 4096)),
            patch.object(runtime, "http", return_value={"choices": [{"message": message}]}) as upstream,
        ):
            for final in (False, True):
                result = self.web.post("/control", json={**request, "final": final}).json()
                self.assertEqual(result["status"], "invalid_reply")
                self.assertIn("a tool call written as text", result["problems"])
                self.assertEqual("tools" in upstream.call_args.args[2], not final)
            message["tool_calls"] = [{"function": {"name": "web_search", "arguments": "{}"}}]
            self.assertIn("a tool call written as text", self.web.post("/control", json=request).json()["problems"])
        self.assertEqual(self.service.sql("SELECT status FROM usage WHERE kind='chat'")[-1]["status"],
                         "invalid_reply")

    def test_console_tools_ask_before_writing_and_apps_get_no_tools(self):
        work = self.root.parent / (self.root.name + "-work")
        work.mkdir()
        self.addCleanup(lambda: __import__("shutil").rmtree(work, ignore_errors=True))
        (work / "a.md").write_text("old\n", encoding="utf8")
        folder = self.web.post("/control", json={"op": "folder_add", "name": "w", "path": str(work)}).json()["id"]
        refused = self.web.post("/control", json={"op": "folder_add", "name": "h", "path": str(self.root)})
        self.assertEqual(refused.status_code, 400)
        settings = {"mode": "ask", "folder": folder, "web": False}
        call = {"id": "c1", "type": "function",
                "function": {"name": "edit_file", "arguments": json.dumps({"path": "a.md", "old": "old", "new": "new"})}}
        body = {"op": "tool", "settings": settings, "answer": "a1", "call": call}
        asked = self.web.post("/control", json=body).json()
        self.assertEqual(asked["status"], "needs_approval")
        self.assertIn("+new", asked["preview"])
        self.assertEqual((work / "a.md").read_text(encoding="utf8"), "old\n")
        done = self.web.post("/control", json=dict(body, approved=True)).json()
        self.assertEqual(done["status"], "ok")
        self.assertEqual((work / "a.md").read_text(encoding="utf8"), "new\n")
        denied = self.web.post("/control", json=dict(body, settings=dict(settings, mode="read"), approved=True)).json()
        self.assertEqual(denied["status"], "denied")
        self.assertEqual(self.web.post("/control", json={"op": "revert", "answer": "a1"}).json()["status"], "reverted")
        # The model is asked with the tools the settings offer, never with tools named by the caller.
        reply = {"choices": [{"message": {"content": None, "tool_calls": [{"id": "x", "type": "function", "function": {
            "name": "run_command", "arguments": "{\"command\": \"ls\"}"}}]}, "finish_reason": "tool_calls"}]}
        with (
            patch("qwen_local_harness.service.context_usage", return_value=(10, 4096)),
            patch.object(runtime, "http", return_value=reply) as upstream,
        ):
            step = self.web.post("/control", json={"op": "agent", "settings": dict(settings, mode="read"),
                                                   "messages": [{"role": "user", "content": "hi"}]}).json()
            self.assertTrue(upstream.called, step)
            offered = [t["function"]["name"] for t in upstream.call_args.args[2]["tools"]]
            self.assertEqual(offered, ["list_files", "read_file", "find_text"])
            both = self.web.post("/control", json={"op": "agent", "settings": dict(settings, web=True),
                                                    "messages": [{"role": "user", "content": "hi"}]}).json()
            names = {t["function"]["name"] for t in upstream.call_args.args[2]["tools"]}
            self.assertTrue({"web_search", "web_fetch", "run_command"} <= names)
            self.assertEqual(both["problems"], [])
        self.assertEqual(step["problems"], ["unknown tool run_command"])
        self.assertEqual(self.web.post("/control", json={"op": "agent", "tools": [], "settings": settings,
                                                         "messages": [{"role": "user", "content": "hi"}]}).status_code, 422)
        _, headers = self.issue("inference")
        app = {"model": "qwen-local", "messages": [{"role": "user", "content": "hi"}], "settings": settings}
        self.assertEqual(self.web.post("/v1/chat/completions", json=app, headers=headers).status_code, 422)
