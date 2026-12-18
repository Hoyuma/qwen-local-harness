"""Stage 4: project_prepare (clone, branch, draft, checks, prepared.json), the settings format
(schema, draft, [project]) and the start check. Uses temporary git repositories; no model."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from qwen_local_harness import project, project_prepare as prep

GIT = shutil.which("git")
TODAY = "20261206"
TEST = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue({ok})\n"
COMMAND = '["{python}", "-I", "-m", "unittest", "discover", "-s", "tests"]'


def git(*args, cwd):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**env, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


def head(repo):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, env=prep.git_env()).stdout.strip()


@unittest.skipUnless(GIT, "git is not installed")
class PrepareTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "source repo"
        (self.source / "tests").mkdir(parents=True)
        (self.source / "src").mkdir()
        (self.source / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.source / "tests" / "test_app.py").write_text(TEST.format(ok="True"), encoding="utf-8")
        git("init", "-q", "-b", "main", cwd=self.source)
        git("add", "-A", cwd=self.source)
        git("commit", "-q", "-m", "first", cwd=self.source)
        git("tag", "v1", cwd=self.source)
        self.parent = self.root / "work" / "inventory"

    def first(self, **changes):
        arguments = {"parent": str(self.parent), "source": str(self.source), "base": "main", "name": "inventory",
                     "today": TODAY, **changes}
        return prep.prepare(**arguments)

    def config(self, paths='["src/app.py"]', protected='["tests/**"]', command=COMMAND, extra=""):
        text = (f'schema = 1\nautonomy = "auto-until-pr"\n{extra}[write]\npaths = {paths}\n'
                f'[gate]\ncommand = {command}\nresult = "unittest"\nprotected = {protected}\n')
        (self.parent / "qwen-project.toml").write_text(text, encoding="utf-8")

    def test_first_call_clones_branches_and_drafts_without_touching_the_source(self):
        before = (head(self.source), sorted(p.name for p in (self.source / ".git" / "refs" / "heads").iterdir()))
        result = self.first()
        self.assertEqual(result["status"], "needs_operator_config", result)
        repo = self.parent / "repo"
        self.assertEqual(result["branch"], "qwen/inventory-20261206")
        result_branch = subprocess.run(["git", "branch", "--show-current"], cwd=repo, capture_output=True, text=True, env=prep.git_env())
        self.assertEqual(result_branch.returncode, 0, result_branch.stderr)
        branch = result_branch.stdout
        self.assertEqual(branch.strip(), "qwen/inventory-20261206")
        self.assertEqual(head(repo), result["fork_point"])
        self.assertEqual((head(self.source), sorted(p.name for p in (self.source / ".git" / "refs" / "heads").iterdir())),
                         before)
        self.assertEqual(result["detected"]["framework"], "unittest")
        draft = (self.parent / "qwen-project.draft.toml").read_text(encoding="utf-8")
        self.assertIn("draft = true", draft)
        self.assertIn('"pyproject.toml"', draft)
        self.assertIn('"package.json"', draft)
        self.assertTrue((self.parent / "sessions").is_dir())
        # The draft is never loaded, and asking again changes nothing.
        with self.assertRaisesRegex(ValueError, "draft"):
            project.load(self.parent / "qwen-project.draft.toml", repo)
        again = prep.prepare(str(self.parent))
        self.assertEqual((again["status"], again["branch"]), ("needs_operator_config", "qwen/inventory-20261206"))

    def test_first_call_refusals(self):
        self.assertEqual(self.first(source="https://example.invalid/x.git")["status"], "invalid_request")
        self.assertEqual(self.first(source="git@example.invalid:x.git")["status"], "invalid_request")
        self.assertEqual(self.first(name="Bad Name")["status"], "invalid_request")
        self.assertEqual(self.first(base="nope")["status"], "unknown_base")
        self.assertEqual(self.first(parent=str(self.source / "inner"))["status"], "parent_inside_repository")
        git("branch", "qwen/inventory-20261206", cwd=self.source)
        self.assertEqual(self.first()["status"], "branch_exists")
        self.parent.mkdir(parents=True)
        (self.parent / "note.txt").write_text("x")
        self.assertEqual(self.first(name="other")["status"], "parent_not_empty")
        self.assertEqual(prep.prepare("relative/path")["status"], "invalid_request")

    def test_a_tag_can_be_the_base(self):
        self.assertEqual(self.first(base="v1")["status"], "needs_operator_config")

    def test_working_changes_snapshot_isolated_from_source(self):
        original_head = head(self.source)
        app = self.source / "src" / "app.py"
        app.write_text("VALUE = 2\n", encoding="utf-8")
        git("add", "src/app.py", cwd=self.source)
        app.write_text("VALUE = 3\n", encoding="utf-8")
        (self.source / "secret.txt").write_text("untracked", encoding="utf-8")
        before = subprocess.run(["git", "status", "--porcelain"], cwd=self.source, capture_output=True, env=prep.git_env()).stdout
        result = self.first(include_working_changes=True)
        self.assertEqual(result["status"], "needs_operator_config")
        self.assertFalse(result["source_snapshot"]["untracked_included"])
        self.assertEqual((self.parent / "repo" / "src" / "app.py").read_text(), "VALUE = 3\n")
        self.assertFalse((self.parent / "repo" / "secret.txt").exists())
        self.assertNotEqual(head(self.parent / "repo"), original_head)
        self.assertEqual(head(self.source), original_head)
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=self.source, capture_output=True, env=prep.git_env()).stdout, before)
        self.config()
        self.assertEqual(prep.prepare(str(self.parent))["status"], "ready")

    def test_selected_untracked_files_only_are_snapshotted(self):
        (self.source / "chosen.txt").write_text("chosen", encoding="utf-8")
        (self.source / "private.txt").write_text("private", encoding="utf-8")
        result = self.first(include_working_changes=True, untracked_paths=["chosen.txt"])
        self.assertEqual(result["source_snapshot"]["untracked_paths"], ["chosen.txt"])
        self.assertEqual((self.parent / "repo" / "chosen.txt").read_text(), "chosen")
        self.assertFalse((self.parent / "repo" / "private.txt").exists())

    def test_capture_ignores_unrelated_injected_git_configuration(self):
        (self.source / "src" / "app.py").write_text("VALUE = 9\n", encoding="utf-8")
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "invalid"}):
            os.environ.pop("GIT_CONFIG_VALUE_0", None)
            result = self.first(include_working_changes=True)
        self.assertEqual(result["status"], "needs_operator_config")
        self.assertEqual((self.parent / "repo" / "src" / "app.py").read_text(), "VALUE = 9\n")

    def test_second_call_is_ready_idempotent_and_notices_changes(self):
        self.first()
        self.config()
        ready = prep.prepare(str(self.parent))
        self.assertEqual(ready["status"], "ready", ready)
        record = json.loads((self.parent / "prepared.json").read_text(encoding="utf-8"))
        self.assertEqual(record["repo"]["branch"], "qwen/inventory-20261206")
        self.assertEqual(list(record["protected"]), ["tests/test_app.py"])
        self.assertEqual((record["baseline"]["passed"], record["baseline"]["failed"]), (1, 0))
        self.assertTrue(Path(record["baseline"]["log"]).is_file())
        self.assertEqual(record["actor"], "operator")
        again = prep.prepare(str(self.parent))
        self.assertTrue(again["reused"])
        self.assertIsNone(prep.check_prepared(self.parent / "qwen-project.toml", self.parent / "repo"))
        self.config(extra="[review]\nmax_rejects = 1\n")
        refused = prep.check_prepared(self.parent / "qwen-project.toml", self.parent / "repo")
        self.assertEqual((refused["status"], refused["reason"]), ("prepared_mismatch", "config_changed"))
        rebuilt = prep.prepare(str(self.parent))
        self.assertEqual((rebuilt["status"], rebuilt["replaced"]), ("ready", "config_changed"))

    def test_broad_permissions_can_be_prepared_before_task_selection(self):
        self.first()
        self.config(paths='["src/new.py"]\npatterns = ["src/**/*.py", "*.md"]\nmax_pattern_files = 1')
        self.assertEqual(prep.prepare(str(self.parent))["status"], "ready")

    def test_second_call_refusals(self):
        self.first()
        repo = self.parent / "repo"
        cases = [
            ("protected matches nothing", {"protected": '["docs/**"]'}, "needs_operator_config"),
            ("parent path", {"paths": '["../outside.py"]'}, "needs_operator_config"),
            ("absolute path", {"paths": '["C:/x.py"]' if os.name == "nt" else '["/x.py"]'}, "needs_operator_config"),
            ("missing folder", {"paths": '["lib/new.py"]'}, "needs_operator_config"),
            ("no command", {"command": '["no-such-command-qwen"]'}, "needs_operator_config"),
        ]
        for label, changes, status in cases:
            with self.subTest(label):
                self.config(**changes)
                self.assertEqual(prep.prepare(str(self.parent))["status"], status)
        self.config(extra='[project]\nname = "other"\n')
        self.assertEqual(prep.prepare(str(self.parent))["differences"]["name"]["config"], "other")
        self.config()
        (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(prep.prepare(str(self.parent))["status"], "uncommitted_changes")
        git("checkout", "-q", "--", "src/app.py", cwd=repo)
        git("switch", "-q", "-c", "elsewhere", cwd=repo)
        self.assertEqual(prep.prepare(str(self.parent))["status"], "wrong_branch")
        git("switch", "-q", "qwen/inventory-20261206", cwd=repo)
        (repo / "tests" / "test_app.py").write_text(TEST.format(ok="False"), encoding="utf-8")
        git("commit", "-q", "-am", "break", cwd=repo)
        failed = prep.prepare(str(self.parent))
        self.assertEqual(failed["status"], "baseline_failed")
        self.assertEqual(failed["baseline"]["failed"], 1)
        self.assertFalse((self.parent / "prepared.json").exists())

    def test_branch_change_after_prepare_blocks_the_start(self):
        self.first()
        self.config()
        self.assertEqual(prep.prepare(str(self.parent))["status"], "ready")
        git("switch", "-q", "-c", "elsewhere", cwd=self.parent / "repo")
        refused = prep.check_prepared(self.parent / "qwen-project.toml", self.parent / "repo")
        self.assertEqual(refused["reason"], "branch")

    def test_remove_is_for_people_and_only_for_prepared_folders(self):
        self.first()
        self.assertEqual(prep.remove(self.parent, "x", "claude")["status"], "needs_operator_approval")
        self.assertEqual(prep.remove(self.source, "x", "operator")["status"], "not_prepared")
        self.assertEqual(prep.cli(["--parent", str(self.parent), "--remove", "--reason", "done"])["status"], "removed")
        self.assertFalse(self.parent.exists())
        self.assertTrue((self.source / ".git").is_dir())


class FormatTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "repo").mkdir()

    def load(self, text):
        path = self.root / "qwen-project.toml"
        path.write_text('autonomy = "manual"\n' + text + '[write]\npaths = ["a.py"]\n', encoding="utf-8")
        return project.load(path, self.root / "repo")

    def test_schema_draft_and_project_table(self):
        self.assertEqual(self.load("")["schema"], 1)
        self.assertEqual(self.load("schema = 1\n")["schema"], 1)
        settings = self.load('[project]\nname = "x"\nsource = "C:/src/x"\nbase = "main"\n')
        self.assertEqual(settings["project"]["branch_prefix"], "qwen/")
        bad = {"schema 2": "schema = 2\n", "draft": "draft = true\n", "prefix main": '[project]\nbranch_prefix = "main"\n',
               "prefix base": '[project]\nbase = "dev"\nbranch_prefix = "dev/"\n',
               "url": '[project]\nsource = "https://example.invalid/x.git"\n', "unknown": '[project]\nowner = "x"\n'}
        for label, text in bad.items():
            with self.subTest(label), self.assertRaises(ValueError):
                self.load(text)
        path = self.root / "qwen-project.toml"
        path.write_text('[write]\npatterns = ["src/**"]\n', encoding="utf-8")
        self.assertEqual(project.load(path, self.root / "repo")["write_patterns"], ["src/**"])

    def test_detection(self):
        repo = self.root / "repo"
        self.assertEqual(prep.detect(repo)["framework"], "unknown")
        (repo / "package.json").write_text('{"scripts": {"test": "jest"}}')
        self.assertEqual(prep.detect(repo)["command"], ["npm", "test", "--silent"])
        (repo / "tests").mkdir()
        (repo / "tests" / "test_x.py").write_text("")
        self.assertEqual(prep.detect(repo)["framework"], "unittest")
        (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
        found = prep.detect(repo)
        self.assertEqual((found["framework"], found["command"][-1]), ("pytest", "tests"))
        self.assertIn("pyproject.toml [tool.pytest]", found["evidence"])


@unittest.skipUnless(GIT, "git is not installed")
class PrepareMcpTests(PrepareTests):
    """One round trip through the MCP tool, as a background job, with spaces in the paths."""

    def test_mcp_round_trip(self):
        env = {**os.environ, "QWEN_PREPARE_JOBS": str(self.root / "prepare jobs"),
               "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        server = StdioServerParameters(command=sys.executable, args=["-X", "utf8", "-m", "qwen_local_harness.mcp_workspace"],
                                       env=env)

        async def main():
            async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                first = (await session.call_tool("project_prepare", {
                    "parent": str(self.parent), "source": str(self.source), "base": "main", "name": "inventory"})).structuredContent
                self.assertEqual(first["status"], "needs_operator_config", first)
                self.assertEqual(first["kind"], "prepare")
                self.config()
                ready = (await session.call_tool("project_prepare", {"parent": str(self.parent)})).structuredContent
                self.assertEqual(ready["status"], "ready", ready)
                self.assertEqual(ready["actor"], "claude")

        anyio.run(main)

    # The inherited tests already ran in PrepareTests.
    for name in [name for name in dir(PrepareTests) if name.startswith("test_")]:
        locals()[name] = None
    del name


if __name__ == "__main__":
    unittest.main()
