"""write.patterns: settings, matching, protected files winning over patterns, the file limit, the
gate snapshot and the scope report. Qwen is replaced by scripted replies; nothing here uses a model."""
import json
import tempfile
import unittest
from pathlib import Path

from qwen_local_harness import autogate, behavior, project, scope, tiers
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
        self.start(turns, steps=len(turns), setup=self.setup_config(patterns='["data/new*.json"]', limit=1))
        results = self.results("create_file")
        self.assertEqual(results[0]["path"], "data/new1.json")
        self.assertIn("the operator's limit", results[1]["error"])
        # A file that appears by other means is caught by the guard at the next run.
        (self.workspace / "data" / "new3.json").write_text("{}\n")
        halted = self.resume([read(1)], steps=1)["halted"]
        self.assertEqual((halted["reason"], halted["detail"], halted["files"]), ("needs_operator_config", "pattern_limit", 2))


if __name__ == "__main__":
    unittest.main()
