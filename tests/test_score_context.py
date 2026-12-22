import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from qwen_local_harness import score_profile as profile
from qwen_local_harness.scores import context, music, notation


def fixture():
    note = "<note><pitch><step>G</step><octave>4</octave></pitch><duration>1</duration><voice>1</voice><type>quarter</type></note>"
    header = "<attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time></attributes>"
    measures = "".join(f'<measure number="{i}">' + (header if i == 1 else "") + note * 4 +
                       ('<barline><repeat direction="backward" times="8"/></barline>' if i == 16 else "") +
                       "</measure>" for i in range(1, 65))
    return ET.fromstring('<score-partwise><part id="P1">' + measures + '</part></score-partwise>')


class ScoreContextTests(unittest.TestCase):
    def test_budget_increases_with_actual_context(self):
        bars = music.inspect(fixture())
        lengths = []
        for n in (16384, 32768, 65536):
            raw = context.window(bars, {30, 31, 32, 33}, n)
            self.assertLess(len(raw.encode()) + 2080 + context.output_tokens(n), n)
            data = json.loads(raw)
            lengths.append(len(data))
            self.assertTrue(any("repeat:backward:8" in b["marks"] for b in data))
            self.assertTrue(all(any(b["measure_index"] == i for b in data) for i in (31, 32, 33, 34)))
        self.assertTrue(lengths[0] < lengths[1] < lengths[2])
        bars[31]["marks"] = ["x" * 80000]
        self.assertIsNone(context.window(bars, {31}, 65536))

    def test_explicit_settings_and_default_length(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, KANADE_QWEN_PROFILE="", QWEN_SCORE_PROFILE=""):
            path = Path(folder) / "runtime.toml"
            cfg = {"profiles": {key: dict(ctx=n, extra_args=[], ubatch=1, batch=1)
                                for key, n in [("documents", 65536), ("long", 32768)]}, "args": []}
            sources = SimpleNamespace(runtime_config=path, config=lambda: (cfg, None))
            self.assertEqual(profile.settings(sources, {})["profile"], "documents")
            cfg["profiles"]["documents"]["ctx"] = 16384
            with self.assertRaises(profile.Unavailable):
                profile.require_profile(path, cfg, "documents")
            with self.assertRaises(ValueError):
                profile.settings(sources, {"profile": "../unsafe"})
            self.assertEqual(profile.settings(sources, {"profile": "long"})["profile"], "long")
            with patch.dict(os.environ, KANADE_QWEN_PROFILE="documents"):
                self.assertEqual(profile.settings(sources, {})["profile"], "documents")

    def test_repeat_and_ratios(self):
        root = fixture()
        s = notation.apply(root, music.inspect(root), 3, ["repeat:backward:8"])
        self.assertEqual(music.inspect(s)[3]["marks"], ["repeat:backward:8"])
        self.assertEqual(notation.normalize("tuplet:2:17:16"), "tuplet:2:17:16")
        for invalid in ("repeat:backward:1", "repeat:backward:10001", "tuplet:2:0:3"):
            with self.assertRaises(music.Problem):
                notation.normalize(invalid)
