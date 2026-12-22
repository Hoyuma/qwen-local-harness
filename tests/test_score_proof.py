"""Synthetic scores only. No local model, desktop program or personal files required."""

import os
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import (
    compare,
    detail,
    music,
    notation,
    pipeline,
    proof,
    reader,
)
from qwen_local_harness.service import response


def fragment(count=4, kind="quarter", length=4):
    notes = (
        f"<note><pitch><step>D</step><octave>6</octave></pitch><duration>{length}</duration>"
        f"<type>{kind}</type></note>"
    ) * count
    return ET.fromstring(
        '<score-partwise><part-list/><part id="P"><measure number="1"><attributes><divisions>4</divisions>'
        "<time><beats>4</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef>"
        f'</attributes>{notes}</measure><measure number="2"><note><rest/><duration>16</duration>'
        "<type>whole</type></note></measure></part></score-partwise>"
    )


def add(root, *marks):
    return notation.apply(root, music.inspect(root), 0, marks)


class NotationTests(unittest.TestCase):
    def test_ornaments_repeats_tempo_and_number_never_overwrite(self):
        original = fragment()
        before = ET.tostring(original)
        items = [
            "words:poco rit.",
            "words:a tempo",
            "tempo:half.=72",
            "rehearsal:B2",
            "trill:2",
            "tremolo:3:3",
            "repeat:forward",
            "repeat:backward",
            "segno",
            "coda",
        ]
        root = add(original, *items)
        bars = music.inspect(root)
        self.assertCountEqual(bars[0]["marks"], items)
        self.assertEqual(bars[0]["number"], "1")
        self.assertEqual(root.find(".//sound").get("tempo"), "216")
        self.assertEqual(bars[1], music.inspect(original)[1])
        self.assertEqual(ET.tostring(original), before)
        for mark in (
            *items,
            "rehearsal:9",
            "tempo:quarter=100",
            "trill:999",
            "words:<script>",
            "repeat:other",
            "tremolo:4:5",
            "words:run command",
            "tempo:quarter=0",
        ):
            with self.subTest(mark), self.assertRaises(music.Problem):
                add(root, mark)
        self.assertEqual(notation.normalize("rehearsal:★"), "rehearsal:★")

    def test_credits_preserve_existing_fields_and_unicode(self):
        root = fragment()
        credits = {
            "title": "月 & 星",
            "subtitle": "第一楽章",
            "composer": "作曲者",
            "arranger": "編曲者",
            "orchestrator": "管弦楽",
            "lyricist": "作詞者",
        }
        out = notation.add_metadata(root, credits)
        self.assertEqual(notation.metadata(music.parse(ET.tostring(out, encoding="utf-8"))), credits)
        self.assertEqual(notation.metadata(root), {})
        self.assertEqual(music.inspect(out), music.inspect(root))
        for invalid in ({"title": "変更"}, {"unknown": "new"}):
            with self.assertRaises(music.Problem):
                notation.add_metadata(out, invalid)
        with self.assertRaises(music.Problem):
            notation.add_metadata(root, {"composer": "<link>"})

    def test_local_tuplet_divisions_and_time_checks(self):
        for count, kind, length, ratio in (
            (14, "16th", 1, "14:16"),
            (6, "quarter", 4, "3:2"),
        ):
            root = fragment(count, kind, length)
            before = music.inspect(root)
            items = ["tuplet:1:" + ratio]
            if count == 6:
                items.append("tuplet:4:3:2")
            else:
                self.assertEqual(proof.full_group(before[0], "14"), items)
                self.assertFalse(proof.full_group(before[0], "7"))
            out = add(root, *items)
            bars = music.inspect(out)
            self.assertEqual(bars[0]["end"], "4")
            self.assertEqual(bars[0]["issues"], [])
            self.assertEqual(bars[1], before[1])
            self.assertEqual(bars[0]["marks"], items)
            with self.assertRaises(music.Problem):
                add(out, items[0])
        with self.assertRaises(music.Problem):
            add(fragment(), "tuplet:1:3:2")

    def test_complex_not_assumed_wrong_or_available_for_note_rewrite(self):
        root = fragment()
        ET.SubElement(ET.SubElement(root.find(".//note"), "notations"), "slur", type="start")
        bar = music.inspect(add(root, "words:div."))[0]
        self.assertTrue(bar["complex"])
        self.assertFalse(bar["issues"])
        self.assertIsNone(proof.note_delta(bar, "r0", "n1=B3"))
        self.assertIsNone(proof.note_delta(bar, "r0", "n0=C4"))

    def test_ledger_pair_requires_independent_beams_and_heads(self):
        root = fragment(1, "whole", 16)
        bars = music.inspect(root)
        image = Image.new("L", (245, 192), 255)
        pen = ImageDraw.Draw(image)
        for x, y in [(55, 32), (180, 24)]:
            pen.ellipse((x - 15, y - 8, x + 15, y + 8), fill=0)
            pen.ellipse((x - 4, y - 6, x + 4, y + 6), fill=255)
        self.assertIsNone(compare.ledger_pair(image, bars[0]))
        for y in (13, 27, 41):
            pen.rectangle((94, y, 132, y + 7), fill=0)
        pitches = compare.ledger_pair(image, bars[0])
        self.assertEqual(pitches, ["C6", "D6"])
        out = notation.restore_pair(root, bars, 0, pitches)
        result = music.inspect(out)
        self.assertEqual(result[0]["marks"], ["pair:1:3"])
        self.assertEqual(result[0]["end"], "4")
        self.assertEqual(result[1], bars[1])
        with self.assertRaises(music.Problem):
            notation.restore_pair(root, bars, 0, ["A5", "B5"])
        pen.rectangle((94, 41, 132, 48), fill=255)
        self.assertIsNone(compare.ledger_pair(image, bars[0]))

    def test_box_attaches_to_left_boundary(self):
        page = Image.new("L", (950, 430), 255)
        draw = ImageDraw.Draw(page)
        draw.rectangle((440, 55, 506, 109), outline=0, width=4)
        self.assertIsNone(detail.heading(page, [0, 145, 470, 337]))
        self.assertIsNotNone(detail.heading(page, [470, 145, 900, 337]))
        self.assertGreater(detail.view(page, [470, 145, 900, 337]).height, 192)

    def test_repeat_requires_both_dots_near_correct_edge(self):
        crop = Image.new("L", (250, 192), 255)
        draw = ImageDraw.Draw(crop)
        draw.ellipse((227, 85, 233, 91), fill=0)
        self.assertFalse(compare.repeat_dots(crop, "backward"))
        draw.ellipse((227, 101, 233, 107), fill=0)
        self.assertTrue(compare.repeat_dots(crop, "backward"))
        self.assertFalse(compare.repeat_dots(crop, "forward"))

    def test_invalid_model_fields_and_duplicate_keys(self):
        service = Mock()
        spec = reader.read(Image.new("L", (300, 300)))
        for value in (
            '{"marks":[],"marks":[]}',
            '{"marks":[null]}',
            '{"marks":[],"path":""}',
            "not-json",
        ):
            service.generate.return_value = response("completed", choices=[{"message": {"content": value}}])
            with self.assertRaises(ValueError):
                reader.ask(service, {}, lambda: None, *spec)
        self.assertNotIn("tools", service.generate.call_args.kwargs)


class ProofTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name).resolve()
        self.state = {
            "choices": {},
            "best": "r0",
            "checked": [2],
            "unchecked": 1,
            "calls": 0,
            "holds": [],
            "rejected": [],
            "measures": 2,
            "history": [],
            "mapped": True,
        }
        self.pipe = pipeline.Pipeline(
            Mock(), self.folder, self.state, self.state.update, threading.Event(), None
        )
        self.pipe.service.sources.config.return_value = (None, None)
        self.proof = proof.Proof(self.pipe, {})
        self.bars = music.inspect(fragment())
        self.match = {"missing": [], "finding": "match", "correction": ""}
        self.missing = dict(self.match, missing=["words:a tempo"])
        self.source = self.folder / "source"
        self.source.mkdir()
        (self.source / "details.ready").touch()
        (self.source / "map.json").write_text("[{},{}]")
        Image.new("L", (300, 300), 255).save(self.source / "detail0.png")
        self.revision(fragment(), "r0")
        self.notes(self.source)
        self.enterContext(patch.dict(os.environ, {"QWEN_SCORE_PASSES": "3", "QWEN_SCORE_INFERENCES": ""}))
        self.mock = self.enterContext(patch.object(reader, "ask"))
        self.pipe.draw = lambda root: self.revision(root, "r1")

    def notes(self, folder):
        im = Image.new("L", (260, 192), 255)
        pen = ImageDraw.Draw(im)
        for y in range(64, 129, 16):
            pen.line((0, y, 259, y), 0, 2)
        for x in (25, 85, 145, 205):
            for y in (16, 32, 48):
                pen.line((x - 5, y, x + 25, y), 0, 2)
            pen.ellipse((x, 16, x + 20, 32), 0)
            pen.line((x, 24, x, 80), 0, 2)
        im.save(folder / "bar0.png")

    def test_missing_head_overrides_model_match(self):
        self.mock.return_value = self.match
        Image.new("L", (260, 192), 255).save(self.source / "bar0.png")
        self.proof.run(self.bars)
        self.assertEqual(self.state["checked"], [2])
        self.assertTrue(self.state["holds"][0]["retry"])
        self.notes(self.source)
        self.proof.run(self.bars)
        self.assertEqual(self.state["checked"], [1, 2])

    def revision(self, root, name):
        destination = self.folder / name
        destination.mkdir()
        self.notes(destination)
        (destination / "score.musicxml").write_bytes(ET.tostring(root, encoding="utf-8"))
        coords = [
            {"page": 1, "box": [0, 100, 200, 292]},
            {"page": 1, "box": [200, 100, 400, 292]},
        ]
        pipeline.write_json(destination / "map.json", coords)
        Image.new("L", (450, 400), 255 if name == "r0" else 220).save(destination / "print.png")
        with zipfile.ZipFile(destination / "score.mscz", "w") as archive:
            archive.writestr(
                "score.mscx",
                "<museScore><Score><Staff><Measure><voice><Expression>"
                "<text><i>a tempo</i></text></Expression></voice></Measure><Measure/>"
                "</Staff></Score></museScore>",
            )
        return name, coords

    def test_rechecks_new_render_and_undo_keeps_original(self):
        self.mock.side_effect = [self.missing, {"marks": ["words:a tempo"]}, self.match]
        self.proof.run(self.bars)
        self.assertEqual(self.state["calls"], 3)
        self.assertEqual(self.state["best"], "r1")
        self.assertFalse(self.state["holds"])
        self.assertNotEqual(self.mock.call_args_list[0].args[3], self.mock.call_args_list[2].args[3])
        self.assertEqual(pipeline.preview(self.folder, "r1", 0)["bar"]["marks"], ["words:a tempo"])
        self.pipe.work("undo")
        self.assertEqual(self.state["best"], "r0")
        self.assertEqual(self.state["unchecked"], 2)
        self.assertEqual(music.inspect(pipeline.score(self.folder / "r0")), self.bars)

    def test_disagreement_retains_specific_review_and_no_write(self):
        self.mock.side_effect = [self.missing, {"marks": ["words:rit."]}]
        self.enterContext(patch.dict(os.environ, {"QWEN_SCORE_PASSES": "1"}))
        self.proof.run(self.bars)
        self.assertEqual(self.state["best"], "r0")
        self.assertEqual(self.state["checked"], [1, 2])
        self.assertIn("a tempo", self.state["holds"][0]["reason"])
        self.assertFalse((self.folder / "r1").exists())

    def test_inference_budget_preserves_unfinished_measure(self):
        self.mock.return_value = self.missing
        with patch.dict(os.environ, {"QWEN_SCORE_INFERENCES": "1"}):
            self.proof.run(self.bars)
        self.assertEqual(self.state["unchecked"], 1)
        self.assertEqual(self.state["checked"], [2])
        self.assertEqual(self.state["reason"], "推論回数上限")
        self.mock.return_value = self.match
        self.proof.run(self.bars)
        self.assertEqual(self.state["unchecked"], 0)

    def test_unavailable_model_resumes_with_fresh_image_and_no_stale_warning(self):
        self.mock.side_effect = [reader.Incomplete("推論失敗"), self.match]
        self.proof.run(self.bars)
        self.assertEqual(self.state["checked"], [2])
        self.assertTrue(self.state["holds"][0]["retry"])
        self.proof.run(self.bars)
        self.assertEqual(self.state["checked"], [1, 2])
        self.assertEqual(self.state["holds"], [])

    def test_explicit_recheck_revisits_completed_bars_and_keeps_boundaries(self):
        boundary = {"index": 0, "boundary": True, "reason": "接続"}
        self.state.update(holds=[boundary, {"index": 1, "reason": "古い判定"}], checked=[1, 2], unchecked=0)
        self.mock.return_value = self.match
        Image.new("L", (300, 300), 255).save(self.source / "detail1.png")
        with (
            patch.object(reader, "available", return_value={"host": "127.0.0.1"}),
            patch.object(pipeline.adapters, "launch") as launch,
        ):
            self.pipe.work("recheck")
            self.assertEqual(self.mock.call_count, 2)
            self.assertEqual(self.state["holds"], [boundary])
            self.assertEqual(self.state["previous_review"]["holds"][1]["reason"], "古い判定")
            launch.assert_not_called()

    def test_readback_failure_and_cancel_never_publish(self):
        self.mock.side_effect = [self.missing, {"marks": ["words:a tempo"]}]
        with patch.object(proof, "native", return_value=ET.fromstring("<museScore/>")):
            self.proof.run(self.bars)
        self.assertEqual(self.state["best"], "r0")
        self.assertTrue(self.state["rejected"])
        self.pipe.cancelled.set()
        with self.assertRaises(music.Problem):
            self.pipe.accept("r1", 0, {}, False, [])
        self.assertEqual(self.state["best"], "r0")

    def test_failed_comparisons_are_retryable_and_only_count_on_success(self):
        for error in (OSError(), ValueError(), KeyError(), reader.Incomplete("推論失敗")):
            with self.subTest(error=type(error)):
                self.state.update(checked=[], unchecked=2, holds=[], rejected=[])
                with patch.object(self.proof, "measure", side_effect=[error, self.bars]):
                    self.proof.run(self.bars)
                self.assertNotIn(1, self.state["checked"])
                self.assertEqual(self.state["unchecked"], 2 - len(self.state["checked"]))
                self.assertTrue(self.state["holds"][0]["retry"])
                self.assertNotEqual(self.state["reason"], "精密校正終了")
                with patch.object(self.proof, "measure", return_value=self.bars) as compare:
                    missing = self.state["unchecked"]
                    self.proof.run(self.bars)
                self.assertEqual(compare.call_count, missing)
                self.assertEqual(self.state["checked"], [1, 2])
                self.assertEqual(self.state["holds"], [])

    def test_unreadable_answer_is_not_a_confirmed_difference(self):
        self.mock.return_value = dict(self.match, finding="uncertain")
        self.proof.run(self.bars)
        self.assertEqual(self.state["checked"], [2])
        self.assertTrue(self.state["holds"][0]["retry"])

    def test_no_budget_does_not_claim_completion_or_hide_unvisited_ranges(self):
        self.state.update(checked=[], unchecked=2, calls=1)
        with patch.dict(os.environ, {"QWEN_SCORE_INFERENCES": "1"}):
            self.proof.run(self.bars)
        self.assertEqual(self.state["checked"], [])
        self.assertEqual(self.state["unchecked"], 2)
        self.assertEqual(self.state["reason"], "推論回数上限")

    def test_invalid_group_response_does_not_complete_any_interval(self):
        self.state.update(checked=[], unchecked=2)
        self.pipe.service = None
        self.pipe.features = lambda *_: [(None, None)] * 2
        with patch.object(pipeline.review, "infer", return_value=([], "提案の形式・対象・前値が不正")):
            self.pipe.work("resume")
        self.assertEqual(self.state["checked"], [])
        self.assertEqual(self.state["unchecked"], 2)
        self.assertEqual(self.state["stage"], "確認待ち")
        self.assertEqual({h["index"] for h in self.state["holds"] if h.get("retry")}, {0, 1})
        self.pipe.features = lambda *_: [([(24, "filled", False)] * 4,) * 2, (None, None)]
        with patch.object(pipeline.review, "infer", return_value=([], "")):
            self.pipe.work("resume")
        self.assertEqual(self.state["checked"], [1, 2])
        self.assertEqual(self.state["unchecked"], 0)
        self.assertFalse(any(h.get("retry") for h in self.state["holds"]))
