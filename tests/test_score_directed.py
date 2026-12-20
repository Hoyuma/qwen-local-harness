"""Offline proofing, revision isolation and targeting tests with synthetic measures."""

import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import directed, music, pipeline, proof, reader


def sample():
    xml = ET.fromstring("""<score-partwise><part id="P"><measure number="0">
      <attributes><divisions>12</divisions><time><beats>3</beats><beat-type>4</beat-type></time>
      <clef><sign>G</sign><line>2</line></clef></attributes>
      <note><pitch><step>C</step><octave>5</octave></pitch><duration>36</duration>
      <type>half</type><dot/><stem>down</stem></note></measure></part></score-partwise>""")
    part = xml.find("part")
    for number in range(1, 4):
        m = copy.deepcopy(part[0])
        m.remove(m.find("attributes"))
        m.set("number", str(number))
        part.append(m)
    return xml


def native(expression=False):
    root = ET.fromstring("<museScore><Score><Staff/></Score></museScore>")
    for i in range(4):
        m = ET.SubElement(root.find("Score/Staff"), "Measure")
        ET.SubElement(ET.SubElement(m, "Note"), "pitch").text = "72"
        if expression and i == 1:
            ET.SubElement(ET.SubElement(m, "Expression"), "text").text = "a tempo"
    return root


class TargetTests(unittest.TestCase):
    def test_printed_anchor_interval_not_xml_or_screen_ordinals(self):
        bars = [{"number": str(i - 1), "marks": []} for i in range(33)]
        bars[18]["marks"] = ["rehearsal:18"]
        bars[28]["marks"] = ["rehearsal:28"]
        for text, expected in [
            ("２４〜２７小節はトレモロだよ、原譜と見比べて直して", (25, 28)),
            ("原譜の第24小節から第27小節までを照合して", (25, 28)),
            ("通し番号 24-27小節のタイを確認して", (24, 27)),
            ("XML 24～27小節のa tempoを修正", (26, 29)),
            ("原譜の24小節を見直して", (25, 25)),
        ]:
            result = directed.plan(text, bars)
            self.assertEqual((result["start"], result["end"]), expected)
        for text in ("直して", "通し34小節を修正", "27〜24小節を直して", "3小節と4小節を確認"):
            with self.assertRaises(music.Problem):
                directed.plan(text, bars)
        bars[7]["number"] = "7"
        self.assertIsNone(directed.plan("7小節を直して", bars)["start"])

    def test_invalid_bounds_and_untrusted_instruction(self):
        for a, b in [(True, 2), (0, 1), (1, 5), (3, 2), (1, 1.5)]:
            with self.assertRaises(music.Problem):
                directed.selection({"start": a, "end": b, "text": "確認"}, 4)
        for value in (" ", None, "X" * 601):
            with self.assertRaises(music.Problem):
                directed.instruction(value)

    def test_guards_reject_tampering_even_without_note_count_change(self):
        root = sample()
        for element in ("part/measure/note/pitch/step", "part/measure/attributes/divisions"):
            new = copy.deepcopy(root)
            new.find(element).text = "D" if "step" in element else "6"
            with self.assertRaises(music.Problem):
                directed.unchanged(root, new, {1})
        corrupt = native()
        corrupt.find(".//Note/pitch").text = "74"
        with self.assertRaises(music.Problem):
            directed.validate_native(native(), corrupt, {1: root.find("part")[1]})

    def test_tied_chord_only_with_three_slashes_on_both_stems(self):
        root = sample()
        measures = list(root.find("part"))[:2]
        for m, side in zip(measures, ("start", "stop")):
            low = m.find("note")
            ET.SubElement(low, "tie", type=side)
            high = copy.deepcopy(low)
            high.find("pitch/step").text = "G"
            high.insert(0, ET.Element("chord"))
            m.append(high)
        bars = music.inspect(root)[:2]
        blank = Image.new("L", (170, 192), 255)
        im = blank.copy()
        d = ImageDraw.Draw(im)
        for y in (56, 88):
            d.ellipse((40, y - 8, 61, y + 8), fill=0)
            d.ellipse((47, y - 5, 55, y + 5), fill=255)
            d.ellipse((66, y - 3, 72, y + 3), fill=0)
        d.line((40, 56, 40, 140), fill=0, width=2)
        for y in (110, 122, 134):
            d.line((30, y + 5, 50, y - 5), fill=0, width=7)
        for invalid in (None, blank, im.crop((0, 0, 170, 110))):
            with self.assertRaises(music.Problem):
                directed.tied_pair(measures, bars, [im, invalid])
        pair = directed.tied_pair(measures, bars, [im, im])
        self.assertEqual([m.findtext(".//tremolo") for m in pair], ["3", "3"])
        self.assertIsNone(root.find(".//tremolo"))


class DraftTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = Path(work).resolve()
        self.root = sample()
        self.state = {
            "best": "r0",
            "choices": {},
            "mapped": True,
            "calls": 0,
            "measures": 4,
            "checked": [1, 4],
            "unchecked": 2,
            "history": [],
            "holds": [{"index": 0, "reason": "keep"}],
        }
        self.p = pipeline.Pipeline(
            Mock(), self.folder, self.state, self.state.update, threading.Event(), None
        )
        self.spec = {"text": "1小節の a tempo を原譜と照合して", "start": 2, "end": 2}
        self.original = self.folder / "r0"
        self.original.mkdir()
        (self.original / "score.musicxml").write_bytes(ET.tostring(self.root))
        (self.original / "score.mscz").write_bytes(b"native")
        self.enterContext(patch.object(reader, "available", return_value={"vision": True}))
        self.enterContext(patch.object(proof.detail, "source_views"))
        img = Image.new("L", (150, 192), 255)
        self.source = self.enterContext(patch.object(proof.detail.Views, "source", return_value=img))
        self.enterContext(
            patch.object(
                proof.detail.Views,
                "render",
                side_effect=lambda rev, i: Image.new("L", (150, 192), 0 if rev == "r1" else 255),
            )
        )
        self.enterContext(patch.object(proof, "native", side_effect=lambda path: native(path.name == "r1")))
        self.ask = self.enterContext(
            patch.object(
                reader,
                "ask",
                side_effect=[
                    {"missing": ["words:a tempo", "trill:1"], "finding": "marks", "correction": ""},
                    {"marks": ["trill:1", "words:a tempo"]},
                ],
            )
        )

        def render(root, indices):
            self.assertEqual(indices, {1})
            directory = self.folder / "r1"
            directory.mkdir()
            (directory / "score.musicxml").write_bytes(ET.tostring(root))
            (directory / "score.mscz").write_bytes(b"candidate")
            return "r1"

        self.p.validated_render = render

    def test_only_selected_bars_prompted_and_accept_undo(self):
        self.p.work("focus", self.spec)
        self.source.assert_called()
        self.assertEqual({c.args[0] for c in self.source.call_args_list}, {1})
        self.assertIn(self.spec["text"], self.ask.call_args_list[0].args[4])
        self.assertEqual(self.state["best"], "r0")
        self.assertEqual(self.state["focus"]["changes"][0]["marks"], ["words:a tempo"])
        self.p.work("focus_accept")
        self.assertEqual(self.state["best"], "r1")
        self.assertEqual(self.state["holds"], [{"index": 0, "reason": "keep"}])
        self.assertEqual(music.inspect(pipeline.score(self.folder / "r1"))[1]["marks"], ["words:a tempo"])
        self.p.work("undo")
        self.assertEqual(self.state["best"], "r0")
        self.assertEqual(self.state["checked"], [1, 4])

    def test_approval_bound_to_exact_files(self):
        self.p.work("focus", self.spec)
        self.state["focus"] = json.loads(json.dumps(self.state["focus"]))
        (self.folder / "r1/score.mscz").write_bytes(b"changed")
        with self.assertRaises(music.Problem):
            self.p.work("focus_accept")
        self.assertEqual(self.state["best"], "r0")

    def test_model_error_cannot_publish_a_change(self):
        self.ask.side_effect = reader.Incomplete("照合失敗")
        self.p.work("focus", self.spec)
        self.assertEqual(self.state["focus"]["changes"], [])
        self.assertEqual(self.state["best"], "r0")
        self.assertFalse((self.folder / "r1").exists())

    def test_import_retries_disputed_mark_and_checks_the_new_revision(self):
        self.state.update(rejected=[], checked=[1, 4])
        self.p.source.mkdir()
        for i in (1, 2):
            Image.new("L", (150, 192), 255).save(self.p.source / f"bar{i}.png")
        missing = {"missing": ["words:a tempo"], "finding": "marks", "correction": ""}
        match = {"missing": [], "finding": "match", "correction": ""}
        self.ask.side_effect = [missing, {"marks": []}, missing, {"marks": ["words:a tempo"]}, match, match]
        proof.Proof(self.p, {}).run(music.inspect(self.root))
        self.assertEqual(self.state["focused"], [2])
        self.assertEqual(self.state["unchecked"], 0)
        self.assertEqual(self.state["best"], "r1")
        self.assertTrue(self.state["history"][0]["proposal"]["focused"])
        self.assertIn("重点", self.ask.call_args_list[2].args[4])
        self.assertNotEqual(self.ask.call_args_list[0].args[3], self.ask.call_args_list[4].args[3])
        self.assertEqual(self.state["holds"], [{"index": 0, "reason": "keep"}])

    def test_focus_retry_never_overwrites_deferred_interval(self):
        self.state["holds"].append({"index": 1, "reason": "keep", "deferred": True})
        result = directed.automatic(
            proof.Proof(self.p, {}),
            music.inspect(self.root),
            1,
            {"finding": "marks", "missing": ["words:a tempo"]},
        )
        self.assertIsNone(result)
        self.ask.assert_not_called()
