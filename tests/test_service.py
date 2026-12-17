import json
import time
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from test_runtime import RuntimeFixture

from qwen_local_harness import runtime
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
            patch("qwen_local_harness.service.context_usage", return_value=(512, 1024)),
            patch.object(
                runtime,
                "http",
                return_value={"choices": [{"message": {"content": "回答"}, "finish_reason": "stop"}]},
            ) as upstream,
        ):
            result = self.web.post(url, json=body, headers=headers).json()
            self.assertEqual(result["choices"][0]["message"]["content"], "回答")
            self.assertEqual(upstream.call_args.args[2]["messages"], body["messages"])
        self.assertNotIn("private text", json.dumps(self.service.sql("SELECT * FROM usage")))
        self.web.post("/control", json={"op": "revoke", "id": uid})
        self.assertEqual(self.web.get("/v1/models", headers=headers).status_code, 401)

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
