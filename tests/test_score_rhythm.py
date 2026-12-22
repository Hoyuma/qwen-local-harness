"""Synthetic staves only. Model fixtures test the gates, not inference accuracy."""
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import directed, music, pipeline, proof, reader, review, rhythm, signature
from qwen_local_harness.service import response


def fixture(events):
    score = ET.fromstring(
        '<score-partwise><part id="P"><measure number="1"><attributes><divisions>12</divisions>'
        '<time><beats>4</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef>'
        '</attributes><note><rest measure="yes"/><duration>48</duration><type>whole</type></note>'
        '</measure><measure number="2"/></part></score-partwise>'
    )
    measure = score.findall("part/measure")[1]
    image = Image.new("L", (380, 192), 255)
    draw = ImageDraw.Draw(image)
    for j, (pitch, length) in enumerate(events):
        x = 48 + 86*j
        note = ET.SubElement(measure, "note")
        kind, dots = music.VALUES[length]
        if pitch == "rest":
            ET.SubElement(note, "rest")
            if length == "2":
                draw.rectangle((x-9, 89, x+9, 95), 0)
            else:
                draw.line((x-4, 72, x+4, 84), 0, 2)
                draw.line((x+4, 84, x-4, 94, x+4, 105, x-3, 107), 0, 6)
                draw.line((x-4, 107, x+1, 118), 0, 3)
        else:
            note.append(ET.fromstring(f"<pitch><step>{pitch[0]}</step><octave>{pitch[1]}</octave></pitch>"))
            y = {"G4": 112, "D5": 80, "A4": 104, "B4": 96}[pitch]
            draw.ellipse((x-10, y-8, x+10, y+8), 0)
            if kind == "half":
                draw.ellipse((x-6, y-4, x+6, y+4), 255)
            stem = x-10 if y <= 96 else x+9
            draw.line((stem, y, stem, y + (53 if y <= 96 else -53)), 0, 2)
            if dots:
                pos = y if y % 16 else y-8
                draw.ellipse((x+19, pos-3, x+24, pos+2), 0)
        ET.SubElement(note, "duration").text = str(Fraction(length)*12)
        ET.SubElement(note, "type").text = kind
        if dots:
            ET.SubElement(note, "dot")
    for y in range(64, 129, 16):
        draw.line((0, y, 379, y), 0, 2)
    return score, image


def pair(pitch="D5", before="1", after="2"):
    following = {"1": [("A4", "1"), ("B4", "1")], "2": [("A4", "1")],
                 "3/2": [("A4", "3/2")], "3": []}[after]
    def make(value):
        return fixture([("G4", "1"), (pitch, value), *following])
    root, drawn = make(before)
    return root, make(after)[1], drawn


class Rhythm(unittest.TestCase):
    def setUp(self):
        self.root, self.left, self.right = pair()
        self.bars = music.inspect(self.root)
        self.bar = self.bars[1]
        self.p = review.propose(self.bar, "r0", self.bar["events"][1], "set_duration", "1", "2", "確認用")

    def test_features_in_both_directions_and_matching_controls(self):
        for pitch, before, after, feature in [
            ("D5", "1", "2", "head"), ("B4", "2", "1", "head"),
            ("D5", "2", "3", "dot"), ("D5", "3", "2", "dot"),
            ("A4", "1", "3/2", "dot"), ("A4", "3/2", "1", "dot"),
            ("rest", "1", "2", "rest"), ("rest", "2", "1", "rest"),
        ]:
            with self.subTest(pitch=pitch, before=before, after=after):
                root, left, right = pair(pitch, before, after)
                bar = music.inspect(root)[1]
                change = rhythm.delta(bar, left, right)
                self.assertTrue(change)
                self.assertEqual(change[:4], (1, before, after, feature))
                self.assertIsNone(rhythm.delta(bar, right, right))
                self.assertIsNone(rhythm.delta(bar, left, left))
                self.assertIsNone(rhythm.delta(bar, right, left))

    def test_independent_rest_shapes_required_on_both_sides(self):
        service = Mock()
        service.sources.config.return_value = ({"host": "127.0.0.1"}, None)
        with patch.object(review.runtime, "props", return_value={"vision": True, "n_ctx": 65536}):
            for before, after, expected, other in (("1", "2", "block", "zigzag"), ("2", "1", "zigzag", "block")):
                root, left, right = pair("rest", before, after)
                bars = music.inspect(root)
                for a, b in ((expected, "unknown"), ("other", other), (other, expected),
                             (expected, expected), (expected, other)):
                    raw = '{"source":"' + a + '","render":"' + b + '"}'
                    service.generate.return_value = response("completed", choices=[{"message": {"content": raw}}])
                    got, why = review.infer(service, [(1, left, right)], bars, "r0", lambda: None)
                    if (a, b) == (expected, other):
                        self.assertFalse(why)
                        self.assertEqual(len(got), 1)
                        self.assertEqual((got[0][0], got[0][1]["event_id"], got[0][1]["after"]), (1, "n2", after))
                    else:
                        self.assertFalse(got)
                        self.assertTrue(why)
        self.assertEqual(service.generate.call_count, 10)

    def test_rests_at_edges_with_missing_ink_and_other_notes(self):
        for pos, before, after in ((0, "2", "1"), (3, "2", "1"), (0, "1", "2"), (2, "1", "2")):
            def notes(length):
                line = [("A4", "1"), ("D5", "1"), ("B4", "1")][:4-int(after)]
                line.insert(pos, ("rest", length))
                return line
            root, right = fixture(notes(before))
            _, left = fixture(notes(after))
            bar = music.inspect(root)[1]
            delta = rhythm.delta(bar, left, right)
            self.assertEqual(delta[:4], (pos, before, after, "rest"))
            a, b = delta[4]
            left.paste(255, (a, 55, b, 144))
            self.assertIsNone(rhythm.delta(bar, left, right))

    def test_reject_wrong_pitch_measure_voice_ink_and_style(self):
        for child in ("<voice>2</voice>", "<tie type='start'/>", "<staff>2</staff>",
                      "<lyric/>", "<dot/>", "<notations/>", "<time-modification/>"):
            root = pair()[0]
            root.findall("./part/measure")[1].find("note").append(ET.fromstring(child))
            self.assertFalse(music.inspect(root)[1].get("rhythm_check"), child)
        for image in (pair("A4")[1], pair("rest")[1], pair("D5", "2", "3")[1], None):
            self.assertIsNone(rhythm.delta(self.bar, image, self.right))
        for y in (94, 101):
            extra = self.left.copy()
            ImageDraw.Draw(extra).ellipse((153, y, 158, y+5), 0)
            self.assertIsNone(rhythm.delta(self.bar, extra, self.right))

    def test_model_must_confirm_feature_without_receiving_target_value(self):
        service = Mock()
        service.sources.config.return_value = ({"host": "127.0.0.1"}, None)
        with patch.object(review.runtime, "props", return_value={"vision": True, "n_ctx": 65536}):
            for raw in ('{"source":"right"}', '{"source":"unknown"}', '{"source":"left","event_id":"n2"}',
                        '{"source":"both"}', '{"source":"left"}'):
                service.generate.return_value = response("completed", choices=[{"message": {"content": raw}}])
                got, why = review.infer(service, [(1, self.left, self.right)], self.bars, "r0", lambda: None)
                if raw == '{"source":"left"}':
                    self.assertFalse(why)
                    self.assertEqual(dict(got[0][1], evidence="確認用"), self.p)
                else:
                    self.assertFalse(got)
                    self.assertTrue(why)
            self.assertEqual(service.generate.call_count, 5)
            prompt = service.generate.call_args.args[2][0]["content"][0]["text"]
            self.assertNotIn("n2", prompt)
            self.assertNotIn("D5", prompt)

    def test_survey_conflict_and_directed_followup_never_auto_apply(self):
        for finding, correction, answer, expected in [
            ("pitch", "n2=B4", "left", 0), ("rhythm", "n1=2", "left", 0),
            ("rhythm", "n2=2", "unknown", 0), ("rhythm", "n2=2", "left", 1),
        ]:
            survey = {"finding": finding, "correction": correction, "missing": []}
            job = Mock(source=Path("source"), folder=Path("render"))
            reviewer = Mock(p=job, s={"best": "r0", "holds": []}, cfg={}, tails={})
            reviewer.heading.return_value = []
            reviewer.ask.side_effect = [survey, {"source": answer}]
            with (patch.object(pipeline, "crop", side_effect=[self.left, self.right]),
                  patch.object(directed, "linked", return_value=False),
                  patch.object(reader, "survey", return_value=()), self.assertRaises(reader.Incomplete)):
                proof.Proof.measure(reviewer, 1, self.bars)
            self.assertEqual(job.offer.call_count, expected)
            job.change.assert_not_called()
            if finding == "rhythm":
                reviewer.answers = {1: survey}
                reviewer.kinds = {"notes"}
                reviewer.ask.side_effect = [{"source": answer}]
                with (patch.object(pipeline, "crop", side_effect=[self.left, self.right]),
                      self.assertRaises(reader.Incomplete)):
                    directed.Directed.proposal(reviewer, 1, self.root, self.bars)
                self.assertEqual(job.offer.call_count, 2*expected)
                job.change.assert_not_called()

    def test_manual_deferred_and_legacy_proposals(self):
        state = dict(choices={}, best="r0", holds=[], history=[])
        job = pipeline.Pipeline(None, Path("sample"), state, state.update, Event(), None)
        for key in (1, "1"):
            state["history"] = [{"index": 0, "proposal": {"directed": {key: ["修正"]}}, "manual": True}]
            self.assertTrue(job.protected_duration(1))
        state["history"] = []
        state["holds"] = [{"index": 1, "proposal": self.p, "reason": "以前の候補", "deferred": True}]
        for manual in (False, True):
            with self.assertRaises(music.Problem):
                job.change(1, self.p, manual)
        state["holds"] = job.clear_offers()
        self.assertTrue(job.protected_duration(1))
        job.offer(1, self.p)
        self.assertFalse(any("proposal" in h for h in state["holds"]))

    def test_score_wide_unit_hold_prevents_range_and_recheck_bypass(self):
        state = dict(choices={}, best="r0", mapped=True, checked=[], holds=[
            {"index": 0, "scope": "score", "deferred": True, "division_repair": 2, "reason": "換算"}
        ])
        job = pipeline.Pipeline(None, Path("sample"), state, state.update, Event(), None)
        with patch.object(reader, "available") as available:
            for op in ("focus", "focus_accept", "apply", "recheck"):
                with self.assertRaisesRegex(music.Problem, "音価"):
                    job.work(op)
            job.audit(self.bars, resumed=True)
            self.assertIsNone(directed.automatic(Mock(p=job), self.bars, 1, {}))
            available.assert_not_called()
        self.assertEqual(state["checked"], [])
        self.assertTrue(state["holds"][0]["deferred"])

    def test_adoption_requires_rechecked_render_native_and_revision(self):
        def native(half):
            length, kind = ("", "half") if half else (' len="3/4"', "quarter")
            return ET.fromstring(
                f"<museScore><Score><Staff><Measure/><Measure{length}><voice>" +
                "".join(f"<Chord><durationType>{k}</durationType><Note><pitch>{v}</pitch></Note></Chord>"
                        for k, v in (("quarter", 67), (kind, 74), ("quarter", 69))) +
                "</voice></Measure></Staff></Score></museScore>"
            )
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d).resolve() / "1"
            for dirname, im in (("source", self.left), ("r0", self.right), ("r1", self.left)):
                path = folder / dirname
                path.mkdir(parents=True)
                im.save(path / "bar1.png")
            (folder/"r0"/"score.musicxml").write_bytes(ET.tostring(self.root))
            (folder/"input").write_bytes(b"sample")
            (folder.parent/"original").write_bytes(b"sample")
            fingerprint = signature("png", "")
            fingerprint.update(b"sample")
            state = dict(choices={}, best="r0", kind="png", pages="", fingerprint=fingerprint.hexdigest(),
                         holds=[], history=[], checked=[], measures=2, unchecked=2)
            job = pipeline.Pipeline(None, folder, state, state.update, Event(), None)
            job.offer(1, self.p)
            item = state["holds"][0]
            def render(root, index):
                (folder/"r1"/"score.musicxml").write_bytes(ET.tostring(root))
                return "r1"
            job.validated_render = render
            with patch.object(proof, "native", side_effect=lambda _: native(False)), self.assertRaises(music.Problem):
                job.work("apply", item)
            with patch.object(proof, "native", side_effect=lambda path: native(path.name == "r1")):
                self.right.save(folder/"r1"/"bar1.png")
                with self.assertRaises(music.Problem):
                    job.work("apply", item)
                self.assertEqual(state["best"], "r0")
                self.left.save(folder/"r1"/"bar1.png")
                for _ in range(2):
                    job.work("apply", item)
                    self.assertEqual(state["best"], "r1")
                    self.assertTrue(job.protected_duration(1))
                    job.work("undo")
                    self.assertEqual(state["best"], "r0")
                (folder/"input").write_bytes(b"changed")
                with self.assertRaises(music.Problem):
                    job.work("apply", item)
