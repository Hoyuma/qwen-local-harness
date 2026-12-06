"""Tools added for Qwen's capability: edit_file_multi (T2) and find_text with regex, glob and offset (T3).

Nothing here uses a model."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from qwen_local_harness import agent, workspace
from qwen_local_harness.workspace import Files, digest
from test_progress import read
from test_replies import ReplyHarness


class EditMultiTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.files = Files(self.root)

    def write(self, name, data):
        (self.root / name).write_bytes(data)
        return digest(data)

    def test_all_edits_are_written_once_with_one_diff(self):
        sha = self.write("a.py", b"x = 1\ny = 2\nz = 3\n")
        result = self.files.edit_file_multi("a.py", sha, [{"old": "z = 3", "new": "z = 30"},
                                                          {"old": "x = 1", "new": "x = 10"}])
        self.assertEqual((self.root / "a.py").read_bytes(), b"x = 10\ny = 2\nz = 30\n")
        self.assertEqual(result["edits"], 2)
        self.assertEqual(result["sha256"], digest(b"x = 10\ny = 2\nz = 30\n"))
        self.assertEqual(result["diff"].count("+++ a.py"), 1)
        self.assertIn("-x = 1\n", result["diff"])
        self.assertIn("+z = 30\n", result["diff"])

    def test_any_bad_edit_writes_nothing(self):
        data = b"a\nb\nb\nc\n"
        sha = self.write("a.txt", data)
        cases = {
            "missing": [{"old": "a", "new": "A"}, {"old": "q", "new": "Q"}],
            "repeated": [{"old": "a", "new": "A"}, {"old": "b\n", "new": "B\n"}],
            "empty": [{"old": "", "new": "x"}],
            "overlap": [{"old": "a\nb", "new": "x"}, {"old": "b\nb", "new": "y"}],
        }
        for label, edits in cases.items():
            with self.subTest(label), self.assertRaisesRegex(ValueError, "nothing was written"):
                self.files.edit_file_multi("a.txt", sha, edits)
        self.assertEqual((self.root / "a.txt").read_bytes(), data)
        with self.assertRaisesRegex(ValueError, "File changed since read"):
            self.files.edit_file_multi("a.txt", "0" * 64, [{"old": "a", "new": "A"}])
        with self.assertRaisesRegex(ValueError, "1 to 8"):
            self.files.edit_file_multi("a.txt", sha, [{"old": "a", "new": "A"}] * 9)

    def test_crlf_and_bom_are_kept(self):
        data = b"\xef\xbb\xbfone\r\ntwo\r\nthree\r\n"
        sha = self.write("c.md", data)
        self.files.edit_file_multi("c.md", sha, [{"old": "one\ntwo", "new": "ONE\nTWO"},
                                                 {"old": "three", "new": "3"}])
        self.assertEqual((self.root / "c.md").read_bytes(), b"\xef\xbb\xbfONE\r\nTWO\r\n3\r\n")

    def test_adjacent_spans_are_not_overlap(self):
        sha = self.write("a.txt", b"abcd\n")
        self.files.edit_file_multi("a.txt", sha, [{"old": "ab", "new": "AB"}, {"old": "cd", "new": "CD"}])
        self.assertEqual((self.root / "a.txt").read_bytes(), b"ABCD\n")


class DispatchTypeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "a.txt").write_bytes(b"one\ntwo\n")
        self.files = Files(self.root)
        self.sha = digest(b"one\ntwo\n")

    def call(self, edits):
        return agent.dispatch("edit_file_multi", {"path": "a.txt", "expected_sha256": self.sha, "edits": edits},
                              self.files, None, {})

    def test_edits_must_be_a_list_of_old_new_strings(self):
        for edits in ("x", [], [{"old": "one"}], [{"old": "one", "new": 2}], [{"old": "one", "new": "1", "x": ""}],
                      ["one"], [{"old": "one", "new": "1"}] * 9):
            with self.subTest(edits=edits), self.assertRaisesRegex(ValueError, "Wrong argument type"):
                self.call(edits)
        self.assertEqual(self.call([{"old": "one", "new": "1"}])["edits"], 1)

    def test_schema_describes_the_array(self):
        tools = {tool["function"]["name"]: tool["function"]["parameters"] for tool in agent.schema(False, False)}
        edits = tools["edit_file_multi"]["properties"]["edits"]
        self.assertEqual(edits["type"], "array")
        self.assertEqual(edits["maxItems"], 8)
        self.assertEqual(edits["items"]["required"], ["old", "new"])
        self.assertEqual(tools["find_text"]["required"], ["query"])
        self.assertEqual(set(tools["find_text"]["properties"]), {"query", "directory", "regex", "glob", "offset"})

    def test_write_allowlist_covers_the_new_tool(self):
        with self.assertRaisesRegex(ValueError, "allowlist"):
            agent.dispatch("edit_file_multi", {"path": "a.txt", "expected_sha256": self.sha,
                                               "edits": [{"old": "one", "new": "1"}]},
                           self.files, None, {"write_paths": ["b.txt"]})

    def test_markup_nested_in_edits_is_misparsed(self):
        call = {"function": {"arguments": json.dumps({"path": "a.txt", "edits": [
            {"old": "one", "new": "</parameter>\n</function>"}]})}}
        self.assertEqual(agent.misparsed_arguments(call), ["edits"])
        clean = {"function": {"arguments": json.dumps({"path": "a.txt", "edits": [{"old": "one", "new": ""}]})}}
        self.assertEqual(agent.misparsed_arguments(clean), [])


class FindTextTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "a.py").write_text("def alpha():\n    return 1\n\ndef beta(x):\n    return x\n")
        (self.root / "pkg" / "b.md").write_text("def alpha is documented here\n")
        self.files = Files(self.root)

    def test_literal_search_is_unchanged(self):
        result = self.files.find_text("def alpha")
        self.assertEqual([(m["path"], m["line"]) for m in result["matches"]], [("pkg/a.py", 1), ("pkg/b.md", 1)])
        self.assertFalse(result["limited"])
        self.assertNotIn("next_offset", result)

    def test_regex_and_glob(self):
        result = self.files.find_text(r"^def \w+\(x\)", regex=True)
        self.assertEqual([(m["path"], m["line"]) for m in result["matches"]], [("pkg/a.py", 4)])
        self.assertEqual(len(self.files.find_text("alpha", glob="*.md")["matches"]), 1)
        self.assertEqual(self.files.find_text("alpha", glob="*.md")["scanned"], 1)
        with self.assertRaisesRegex(ValueError, "Invalid regular expression"):
            self.files.find_text("(", regex=True)
        with self.assertRaisesRegex(ValueError, "file names only"):
            self.files.find_text("x", glob="pkg/*.py")

    def test_offset_pages_through_matches(self):
        (self.root / "many.txt").write_text("".join(f"hit {i}\n" for i in range(45)))
        first = self.files.find_text("hit", glob="many.txt")
        self.assertEqual(len(first["matches"]), 20)
        self.assertEqual(first["next_offset"], 20)
        self.assertTrue(first["limited"])
        second = self.files.find_text("hit", glob="many.txt", offset=first["next_offset"])
        self.assertEqual(second["matches"][0]["text"], "hit 20")
        third = self.files.find_text(r"hit \d+", regex=True, glob="many.txt", offset=40)
        self.assertEqual([m["text"] for m in third["matches"]], [f"hit {i}" for i in range(40, 45)])
        self.assertNotIn("next_offset", third)
        self.assertFalse(third["limited"])
        with self.assertRaisesRegex(ValueError, "offset"):
            self.files.find_text("hit", offset=-1)

    def test_slow_pattern_is_stopped(self):
        (self.root / "slow.txt").write_text("a" * 40 + "!\n")
        original = workspace.REGEX_SECONDS
        workspace.REGEX_SECONDS = 1
        self.addCleanup(setattr, workspace, "REGEX_SECONDS", original)
        start = time.monotonic()
        with self.assertRaisesRegex(ValueError, "took longer than 1 seconds"):
            self.files.find_text(r"(a+)+$", regex=True, glob="slow.txt")
        self.assertLess(time.monotonic() - start, 10)

    def test_long_lines_are_cut_for_the_pattern(self):
        (self.root / "long.txt").write_text("x" * 2500 + "needle\n")
        self.assertEqual(self.files.find_text("needle", regex=True, glob="long.txt")["matches"], [])
        self.assertEqual(len(self.files.find_text("needle", glob="long.txt")["matches"]), 1)


class EditMultiLoopTests(ReplyHarness):
    def test_multi_edit_is_recorded_as_a_change_and_progress(self):
        path = self.workspace / "data" / "item01.json"
        sha = digest(path.read_bytes())
        edit = ("edit_file_multi", {"path": "data/item01.json", "expected_sha256": sha,
                                    "edits": [{"old": '"qty": 1', "new": '"qty": 2'},
                                              {"old": '"item01"', "new": '"item01b"'}]})
        self.start([read(1), edit], steps=2)
        self.assertEqual(json.loads(path.read_bytes()), {"name": "item01b", "qty": 2})
        state = self.saved()
        self.assertEqual(state["changes"][-1]["tool"], "edit_file_multi")
        self.assertIn('"qty": 2', state["changes"][-1]["summary"])
        self.assertIn("data/item01.json", state["progress"]["edits"])
        self.assertEqual(state["files"]["data/item01.json"]["last_write"], "edit_file_multi")


if __name__ == "__main__":
    unittest.main()
