"""write.patterns: settings, matching, protected files winning over patterns, the file limit, the
gate snapshot and the scope report. Qwen is replaced by scripted replies; nothing here uses a model."""
import json
import tempfile
import unittest
from pathlib import Path

from qwen_local_harness import autogate, behavior, project, scope, tiers, patch_export, jobs
from unittest.mock import patch
from qwen_local_harness.workspace import Files
from test_progress import CONFIG, read
from test_replies import ReplyHarness

PATTERNS = '["data/new*.json", "**/*.py", "*.toml", "*.json"]'
PROTECTED = '["tests/**", "pyproject.toml", "package.json"]'


def write_config(root, paths='["data/item01.json"]', patterns=PATTERNS, protected=PROTECTED, limit=None, mode="light"):
    text = (f'autonomy = "auto-until-pr"\n[write]\npaths = {paths}\npatterns = {patterns}\n'
            + (f"max_pattern_files = {limit}\n" if limit is not None else "")
            + f'[gate]\ncommand = ["{{python}}", "-c", "pass"]\nresult = "exit_code"\nprotected = {protected}\n'
            + f'[agent]\nmode = "{mode}"\n')
    path = root / "qwen-project.toml"
    path.write_text(text, encoding="utf-8")
    return path


class SettingsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "repo").mkdir()

    def load(self, **changes):
        return project.load(write_config(self.root, **changes), self.root / "repo")

    def test_patterns_and_limits(self):
        settings = self.load()
        self.assertEqual((settings["write_patterns"][0], settings["pattern_limit"]), ("data/new*.json", 50))
        self.assertEqual(self.load(paths="[]", limit=3)["write_paths"], [])
        for label, changes in {"no wildcard": {"patterns": '["src/a.py"]'}, "parent": {"patterns": '["../*.py"]'},
                               "absolute": {"patterns": '["/src/*.py"]'}, "drive": {"patterns": '["C:/x/*.py"]'},
                               "backslash": {"patterns": '["src\\\\*.py"]'}, "limit 0": {"limit": 0},
                               "limit 501": {"limit": 501}, "duplicate": {"patterns": '["*.py", "*.py"]'}}.items():
            with self.subTest(label), self.assertRaises(ValueError):
                self.load(**changes)
        path = self.root / "qwen-project.toml"
        path.write_text('[write]\npaths = []\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            project.load(path, self.root / "repo")

    def test_matching_and_protected_files_win(self):
        patterns, protected = ["src/**/*.py", "**/*.py", "*.toml", "*.json"], ["tests/**", "pyproject.toml", "package.json"]
        cases = {"src/a.py": True, "src/x/y/a.py": True, "tests/test_a.py": False, "pyproject.toml": False,
                 "package.json": False, "other.toml": True, "data/x.json": False, "notes.txt": False}
        for path, expected in cases.items():
            with self.subTest(path):
                self.assertEqual(scope.writable(path, [], patterns, protected), expected)
        self.assertFalse(scope.matches("src/a.py", ["src/*/*.py"]))
        self.assertTrue(scope.could_contain("src/new", ["src/**/*.py"], protected))
        self.assertFalse(scope.could_contain("tests/new", ["**/*.py"], protected))
        self.assertFalse(scope.could_contain("docs", ["src/**/*.py"], protected))

    def test_pattern_files_skip_caches_and_protected_files(self):
        repo = self.root / "repo"
        for name in ("a.py", "tests/test_a.py", "__pycache__/a.py", "src/b.py", "pyproject.toml", "x.toml"):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("")
        self.assertEqual(scope.pattern_files(repo, ["**/*.py", "*.toml"], ["tests/**", "pyproject.toml"]),
                         ["a.py", "src/b.py", "x.toml"])

    def test_snapshot_follows_files_created_through_patterns(self):
        repo = self.root / "repo"
        (repo / "keep.json").write_text("{}")
        files = Files(repo)
        gate = behavior.configure(files, ["keep.json"], 3, ["data/*.json"], ["tests/**"])
        first = behavior.snapshot(files, gate)
        (repo / "data").mkdir()
        (repo / "data" / "new.json").write_text("{}")
        second = behavior.snapshot(files, gate)
        self.assertNotEqual(first, second)
        self.assertEqual(sorted(behavior.manifest(files, gate)), ["data/new.json", "keep.json"])
        (repo / "data" / "new.json").unlink()
        self.assertEqual(behavior.snapshot(files, gate), first)

    def test_explicit_paths_are_counted_without_expanding_the_policy(self):
        files = Files(self.root / "repo")
        policy = self.load(paths="[]",patterns='["**/*.py"]',limit=65)
        names = [f"src/new{i}.py" for i in range(65)]
        with patch.object(scope, "pattern_files", side_effect=AssertionError):
            narrowed = scope.task_settings(files, policy, names)
            self.assertEqual(narrowed["write_paths"], names)
            self.assertFalse(narrowed["write_patterns"])
            self.assertTrue(policy["write_patterns"])
            with self.assertRaises(scope.ScopeLimit):
                scope.task_settings(files, policy, names + ["too_many.py"])
            for invalid in [["tests/new.py"], ["new.py","NEW.py"], ["a.py","a.py/b.py"],
                            ["../escape.py"], ["dir/*.py"], ["__pycache__/new.py"]]:
                with self.assertRaises(ValueError):
                    scope.task_settings(files, policy, invalid)

    def test_implicit_budget_counts_union_and_preserves_old_checkpoint_rules(self):
        files = Files(self.root / "repo")
        policy = self.load(paths='["a.py", "planned.txt"]', patterns='["*.py"]', limit=2)
        (files.root / "a.py").touch()
        self.assertEqual(scope.task_settings(files, policy, None), policy)
        (files.root / "b.py").touch()
        with self.assertRaises(scope.ScopeLimit) as rejected:
            scope.task_settings(files, policy, None)
        self.assertEqual(rejected.exception.count, 3)
        self.assertEqual(scope.task_files(files.root, policy), {"a.py", "b.py"})
        self.assertEqual(scope.task_files(files.root, dict(policy, total_budget=True)),
                         {"a.py", "b.py", "planned.txt"})

    def test_absent_is_not_empty_and_creation_invalidates_approval(self):
        files = Files(self.root / "repo")
        gate = behavior.configure(files, ["new.py"], 4, project_task=True)
        before = behavior.request_check(files, gate)
        self.assertEqual(before["manifest"], {"new.py": None})
        target = files.root / "new.py"
        target.touch()
        self.assertNotEqual(before["sha256"], behavior.snapshot(files,gate))
        def verdict(request):
            return dict(request_id=request["request_id"], sha256=request["sha256"], passed=1, failed=0, failures=[])
        with self.assertRaises(ValueError):
            behavior.record(files, gate, verdict(before))
        current = behavior.refresh_request(files, gate)
        behavior.record(files, gate, verdict(current))
        self.assertTrue(behavior.finish_status(files, gate)["accepted"])
        target.unlink()
        self.assertFalse(behavior.finish_status(files, gate)["accepted"])

    def test_queue_stamp_detects_new_file_appearing(self):
        files = Files(self.root / "repo")
        policy = self.load(patterns='["*.py"]')
        argv = ["--workspace",str(files.root),"--state",str(self.root/"checkpoint.json"),
                "--project-config",policy["path"],"--requested-write-path","new.py"]
        original = jobs.input_stamp(argv)
        (files.root / "other.py").touch()
        self.assertEqual(original, jobs.input_stamp(argv))
        (files.root / "new.py").touch()
        self.assertNotEqual(original, jobs.input_stamp(argv))

    def test_scope_report(self):
        report = autogate.scope_report({"a.py": "1", "tests/t.py": "2", "x.txt": "3"}, {}, [], ["**/*.py"], ["tests/**"])
        self.assertEqual(report["out_of_scope"], ["tests/t.py", "x.txt"])

    def test_patterns_start_deliberate(self):
        self.assertEqual(tiers.initial_tier({"write_paths": ["a"], "write_patterns": ["*.py"]}, None),
                         ("deliberate", "write_patterns"))


def create(path, text="{}\n"):
    return ("create_file", {"path": path, "text": text})


class LoopTests(ReplyHarness):
    def setup_config(self, **changes):
        return ["--project-config", str(write_config(self.root, **changes))]

    def results(self, name):
        return [row["result"] for row in self.events(name)]

    def test_mixed_task_can_create_only_its_new_file_and_ancestors(self):
        existing, new = "data/item01.json", "nested/new.json"
        setup = self.setup_config(paths="[]",patterns='["**/*.json"]',limit=2)
        setup.extend(["--requested-write-path", existing, "--requested-write-path", new])
        turns = [("make_directory", {"path":"other"}), ("make_directory", {"path":"nested"}),
                 create("nested/no.json"), create(new), ("request_behavior", {})]
        with patch.object(autogate, "INLINE_MANIFEST", 2):
            self.start(turns, steps=len(turns), setup=setup)
        state = self.saved()
        files = Files(self.workspace)
        self.assertFalse((files.root / "other").exists())
        self.assertFalse((files.root / "nested/no.json").exists())
        self.assertTrue((files.root / new).is_file())
        self.assertEqual(set(state["behavior"]["pending"]["manifest"]), {existing,new})
        self.assertIsNone(autogate.guard(files,state))
        self.assertIn("+++ b/" + new, autogate.review_diff(files,self.state,state["write_paths"])["diff"])
        result = patch_export.export(files.root,self.state)
        self.assertEqual(result["files_changed"], [new])
        self.assertIn("new file mode", Path(result["path"]).read_text())
        (files.root / "data/item02.json").write_text("changed")
        self.assertEqual(autogate.guard(files,state)["reason"],"out_of_scope_change")
        Path(state["project"]["manifest"]["path"]).write_text("{}")
        self.assertEqual(autogate.guard(files,state)["reason"],"baseline_unavailable")
        self.assertEqual(patch_export.export(files.root,self.state)["status"],"baseline_unavailable")

    def test_project_listed_new_file_gets_its_parent_without_requested_paths(self):
        # No write_paths in the request and no patterns: the project's own listed file is the scope.
        new = "nested/new.json"
        turns = [("make_directory", {"path":"other"}), ("make_directory", {"path":"nested"}),
                 create(new), ("request_behavior", {})]
        self.start(turns, steps=len(turns), setup=self.setup_config(paths=f'["{new}"]', patterns="[]"))
        results = self.results("make_directory")
        self.assertEqual(results[0], {"error": "Write path is outside the operator's allowlist"})
        self.assertNotIn("error", results[1])
        self.assertFalse((self.workspace / "other").exists())
        self.assertTrue((self.workspace / new).is_file())
        self.assertNotIn("narrowed", self.saved())

    def test_qwen_creates_pattern_files_but_not_protected_ones(self):
        # Reads in between keep the refusals from counting as one repeated error.
        turns = [create("data/new1.json"), create("tests/test_new.py", "x = 1\n"), read(1),
                 create("pyproject.toml", "x\n"), read(2), create("notes.txt", "x\n"), read(3)]
        self.start(turns, steps=len(turns), setup=self.setup_config())
        results = self.results("create_file")
        self.assertEqual(results[0]["path"], "data/new1.json")
        self.assertTrue(all(r == {"error": "Write path is outside the operator's allowlist"} for r in results[1:]))
        self.assertFalse((self.workspace / "tests" / "test_new.py").exists())
        first = self.script.sent[0]
        notice = [m["content"] for m in first if m["role"] == "user" and m["content"].startswith("Writable files:")]
        self.assertEqual(len(notice), 1)
        self.assertIn("data/new*.json", notice[0])
        self.assertIn("at most 50 such files", notice[0])
        state = self.saved()
        self.assertNotIn("halted", state)
        self.assertIn("data/new1.json", autogate.review_diff(Files(self.workspace), self.state, state["write_paths"],
                                                              patterns=state["write_patterns"],
                                                              protected=state["project"]["protected_patterns"])["diff"])

    def test_the_file_limit_refuses_new_files_and_halts_beyond_it(self):
        turns = [create("data/new1.json"), create("data/new2.json"), read(1)]
        self.start(turns, steps=len(turns), setup=self.setup_config(paths="[]", patterns='["data/new*.json"]', limit=1))
        results = self.results("create_file")
        self.assertEqual(results[0]["path"], "data/new1.json")
        self.assertIn("the operator's limit", results[1]["error"])
        # A file that appears by other means is caught by the guard at the next run.
        (self.workspace / "data" / "new3.json").write_text("{}\n")
        halted = self.resume([read(1)], steps=1)["halted"]
        self.assertEqual((halted["reason"], halted["detail"], halted["files"]), ("needs_operator_config", "pattern_limit", 2))


if __name__ == "__main__":
    unittest.main()
