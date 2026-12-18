import asyncio
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from qwen_local_harness import registry
from qwen_local_harness.console import manage
from qwen_local_harness.console.data import Sources
from test_runtime import PROJECT, RUNTIME


class ManagedProjects(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        (self.workspace / "a.py").touch()
        (self.workspace / "private.py").touch()
        self.c = SimpleNamespace(sources=Sources(self.home))
        self.path = self.c.sources.projects_file
        self.body = dict(action="add", name="example", workspace=str(self.workspace),
                         values=dict(paths=[], patterns=["*.py"], max_pattern_files=1),
                         protected=["private.py"], revision=manage.settings(self.c)["registry_revision"])

    def test_unique_scope_preview_and_removal(self):
        self.assertEqual(manage.change(self.c, dict(self.body, action="check"))["paths"], ["a.py"])
        broad = manage.change(self.c, dict(self.body, action="check", protected=[]))
        self.assertEqual((broad["total"], broad["write_limit"]), (2, 1))
        for bad in (dict(values=dict(self.body["values"], paths=["../outside.py"])),):
            with self.assertRaises(ValueError):
                manage.change(self.c, dict(self.body, **bad))
        manage.change(self.c, self.body)
        rev = manage.settings(self.c)["registry_revision"]
        with self.assertRaises(ValueError):
            manage.change(self.c, dict(self.body, name="different", revision=rev))
        self.assertEqual(registry.binding(self.path, self.workspace)["QWEN_AGENT_WORKSPACE"], str(self.workspace))
        with self.assertRaises(ValueError):
            registry.binding(self.path, self.root)
        with self.assertRaises(ValueError):
            manage.change(self.c, dict(action="remove", revision="", index=0))
        manage.change(self.c, dict(action="remove", revision=rev, index=0))
        with self.assertRaises(ValueError):
            registry.binding(self.path, self.workspace)
        self.assertTrue((self.workspace / "a.py").exists())

    def test_large_project_rejected_only_at_submission(self):
        (self.workspace / "b.py").touch()
        manage.change(self.c, self.body)
        info = manage.settings(self.c)
        spec = json.loads(info["claude"])["mcpServers"]["qwen_local"]
        server = StdioServerParameters(command=sys.executable, args=spec["args"], cwd=self.workspace, env=spec["env"])

        async def exercise():
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    context = (await client.call_tool("project_context", {})).structuredContent
                    self.assertEqual(context["write_limit"], 1)
                    for fields in [{}, {"write_paths":["a.py","new.py"]}]:
                        response = await client.call_tool("run_workspace_task", {"task":"test", **fields})
                        result = response.structuredContent
                        self.assertEqual(result["status"], "write_scope_too_large")
                        self.assertEqual((result["files"], result["limit"], result["retry_with"]), (2,1,"write_paths"))
                    for path in ["private.py", "../escape.py", "bad.txt"]:
                        result = await client.call_tool("run_workspace_task", {"task":"test","write_paths":[path]})
                        self.assertEqual(result.structuredContent["status"], "write_scope_denied")
                    self.assertFalse(list((Path(context["config"]).parent / "sessions").iterdir()))

        asyncio.run(exercise())

    def test_create_client_config_once(self):
        manage.change(self.c, self.body)
        info = manage.settings(self.c)
        for client, name in [("codex", ".codex/config.toml"), ("claude", ".mcp.json")]:
            body = dict(action="connect", client=client, revision=info["registry_revision"], index=0,
                        workspace=str(self.workspace))
            manage.change(self.c, body)
            target = self.workspace / name
            self.assertEqual(target.read_text("utf8"), info[client])
            target.write_text("existing")
            with self.assertRaises(ValueError):
                manage.change(self.c, body)
            self.assertEqual(target.read_text(), "existing")

    def test_shared_stdio_server(self):
        manage.change(self.c, self.body)
        info = manage.settings(self.c)
        claude = json.loads(info["claude"])["mcpServers"]["qwen_local"]
        codex = tomllib.loads(info["codex"])["mcp_servers"]["qwen_local"]
        self.assertEqual(codex["env"], claude["env"])
        # A project-local package must not shadow the harness in either process.
        package = self.workspace / "qwen_local_harness"
        package.mkdir()
        (package / "__init__.py").write_text("raise RuntimeError('shadowed')")
        server = StdioServerParameters(command=sys.executable, args=claude["args"], cwd=self.workspace, env=claude["env"])

        async def exercise():
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    context = (await client.call_tool("project_context", {})).structuredContent
                    self.assertEqual(context["workspace"], str(self.workspace))
                    self.assertEqual(context["protected"], ["private.py"])
                    self.assertTrue(context["managed"])
                    self.assertEqual(context["autonomy"], "manual")
                    self.assertFalse(context["public_search"])
                    policy = Path(context["config"])
                    policy.write_text('autonomy = "auto-until-pr"\n' + policy.read_text("utf8") +
                                      '\ncommand = ["{python}", "-m", "unittest"]\n', encoding="utf8")
                    updated = (await client.call_tool("project_context", {})).structuredContent
                    self.assertEqual(updated["autonomy"], "auto-until-pr")
                    self.assertNotEqual(updated["sha256"], context["sha256"])
                    result = await client.call_tool("project_prepare", {"parent": str(self.root / "unexpected")})
                    self.assertEqual(result.structuredContent["status"], "operator_registration_required")
                    self.path.write_text("", encoding="utf8")
                    result = await client.call_tool("project_context", {})
                    self.assertEqual(result.structuredContent["status"], "project_unavailable")
        asyncio.run(exercise())

    def test_advanced_settings_cannot_replace_server_or_guard(self):
        runtime = self.home / "qwen-runtime.toml"
        runtime.write_text(RUNTIME.format(command='["fake"]', port=8001, owner='"owner"'), encoding="utf8")
        self.c.sources = Sources(self.home)
        self.c.service = SimpleNamespace(policy=None)
        info = manage.settings(self.c)
        body = dict(action="advanced", revision=info["runtime_revision"], content=info["advanced"])
        with self.assertRaises(ValueError):
            manage.change(self.c, dict(body, content=body["content"]+'\n[server]\ncommand=["other"]'))
        manage.change(self.c, dict(body, content=body["content"].replace("16384", "8192")))
        self.assertEqual(self.c.sources.config()[0]["command"], ["fake"])
        self.assertEqual(manage.settings(self.c)["profiles"]["standard"]["ctx"], 8192)

    def test_model_policy_and_profile_are_separate(self):
        runtime = self.home / "qwen-runtime.toml"
        runtime.write_text(RUNTIME.format(command='["fake"]', port=8001, owner='"owner"'), encoding="utf8")
        policy = self.home / "policy.toml"
        policy.write_text(PROJECT, encoding="utf8")
        self.c.sources = Sources(self.home)
        self.c.service = SimpleNamespace(policy=policy)
        info = manage.settings(self.c)
        body = dict(action="policy", values=dict(allowed_profiles=["standard"], ranges={"ctx":[512, 4096]}),
                    revision=info["policy_revision"])
        manage.change(self.c, body)
        self.assertEqual(manage.settings(self.c)["policy"], body["values"])
        with self.assertRaises(ValueError):
            manage.change(self.c, body)
        values = dict(info["profiles"]["standard"])
        del values["extra_args"]
        body = dict(action="profile", values=values, name="standard", revision=info["runtime_revision"])
        values["ubatch"] = 4096
        with self.assertRaises(ValueError):
            manage.change(self.c, body)
        values["ubatch"] = 512
        manage.change(self.c, body)
        self.assertEqual(manage.settings(self.c)["profiles"]["standard"]["ubatch"], 512)
