"""Synthetic 16px staves. Never depend on private scores or a model."""
import tempfile
import unittest
from xml.etree import ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from qwen_local_harness.scores import adapters, compare, music, review
from qwen_local_harness.service import response


def crop(centers):
    im = Image.new("L", (360, 192), 255)
    draw = ImageDraw.Draw(im)
    for y in range(64, 129, 16):
        draw.line((0, y, 359, y), 0, 2)
    for x, y in zip((44, 123, 202, 281, 332), centers):
        for line in range(48, y - 1, -16) if y < 64 else range(144, y + 1, 16):
            draw.line((x - 15, line, x + 15, line), 0, 2)
        draw.ellipse((x - 10, y - 8, x + 10, y + 8), 0)
        stem = x - 10 if y <= 96 else x + 9
        draw.line((stem, y, stem, y + (53 if y <= 96 else -53)), 0, 2)
    return im


class Ledger(unittest.TestCase):
    def setUp(self):
        notes = "".join(
            f"<note><pitch><step>{p[0]}</step><octave>{p[1]}</octave></pitch>"
            "<duration>1</duration><type>quarter</type></note>" for p in ("B5", "D5", "E4", "G4")
        )
        self.root = music.parse(('<score-partwise><part id="P1"><measure number="1">'
            '<attributes><divisions>1</divisions><time><beats>4</beats><beat-type>4</beat-type></time>'
            '<clef><sign>G</sign><line>2</line></clef></attributes>'
            + notes + '</measure></part></score-partwise>').encode())
        self.bar = music.inspect(self.root)[0]
        self.left = crop([96, 80, 128, 112])
        self.right = crop([40, 80, 128, 112])

    def test_octave_requires_anchors_and_readback(self):
        a, b = [compare.feature(im, self.bar) for im in (self.left, self.right)]
        self.assertEqual((a[0][0], b[0][0]), (96, 40))
        self.assertEqual(a[1:], b[1:])
        n, action, before, after, why = compare.octave_delta(self.bar, a, b)
        self.assertEqual((n, action, before, after), (0, "set_pitch", "B5", "B4"))
        proposal = review.propose(self.bar, "r0", self.bar["events"][n], action, before, after, why)
        new = music.apply(self.root, [self.bar], 0, proposal)
        self.assertEqual(music.inspect(new)[0]["events"][0]["pitch"], "B4")
        self.assertIsNone(new.find(".//accidental"))
        self.assertEqual(music.inspect(self.root)[0], self.bar)
        for bad in (None, a[1:], [(48, "filled", False)] + a[1:], [a[0]] * 4):
            self.assertIsNone(compare.octave_delta(self.bar, bad, b))
        self.assertIsNone(compare.octave_delta(dict(self.bar, clef="F4"), a, b))
        self.assertIsNone(compare.octave_delta(dict(self.bar, complex=True), a, b))

    def test_extra_note_accidental_chord_beam_and_clipping_are_not_pitch_evidence(self):
        for case in ("extra", "flat", "chord", "beam", "clipped"):
            with self.subTest(case=case):
                im = self.left.copy()
                draw = ImageDraw.Draw(im)
                if case == "extra":
                    im = crop([96, 80, 128, 112, 104])
                elif case == "flat":
                    draw.line((98, 60, 98, 88), 0, 2)
                    draw.ellipse((98, 76, 106, 87), outline=0, width=2)
                elif case == "chord":
                    draw.ellipse((34, 104, 54, 120), 0)
                elif case == "beam":
                    draw.rectangle((34, 130, 114, 137), 0)
                else:
                    im = crop([184, 80, 128, 112])
                self.assertIsNone(compare.feature(im, self.bar))
        half = [(96, "half", False), (88, "half", False)]
        self.assertIsNone(compare.octave_delta(dict(self.bar, events=[
            dict(e, duration="2") for e in self.bar["events"][:2]
        ]), half, [(40, "half", False), half[1]]))

    def test_wide_treble_requires_staff_position_and_an_isolated_loop(self):
        for case in ("standard", "bass", "close", "block", "line", "extra"):
            with self.subTest(case=case):
                im = Image.new("L", (460, 192), 255)
                im.paste(self.left, (30 if case == "close" else 80, 0))
                pen = ImageDraw.Draw(im)
                pen.line((13, 14, 27, 154), 0, 4)
                pen.ellipse((0, 72, 52, 120), outline=0, width=4)
                if case != "line":
                    pen.ellipse((11, 93, 41, 111), fill=0)
                if case == "block":
                    pen.rectangle((0, 14, 52, 154), fill=0)
                if case == "extra":
                    pen.ellipse((72, 75, 80, 102), fill=0)
                bar = dict(self.bar, clef="F4") if case == "bass" else self.bar
                got = compare.feature(im, bar)
                if case == "standard":
                    self.assertEqual(got, compare.feature(self.left, bar))
                else:
                    self.assertIsNone(got)

    def test_joined_note_or_flat_cannot_be_hidden_by_treble(self):
        for extra in ("note", "note_gap", "flat", "flat_short"):
            im = Image.new("L", (460, 192), 255)
            im.paste(self.left, (80, 0))
            pen = ImageDraw.Draw(im)
            for y in range(64, 129, 16):
                pen.line((0, y, 79, y), 0, 2)
            pen.line((12, 14, 22, 154), 0, 4)
            pen.ellipse((0, 72, 32 if extra.startswith("note") else 44, 120), outline=0, width=4)
            pen.ellipse((5, 93, 27, 111), fill=0)
            if extra.startswith("note"):
                pen.ellipse((33, 104, 53, 120), fill=0)
                pen.line((52, 112, 52, 59), 0, 2)
                if extra == "note_gap":
                    pen.line((51, 88, 53, 88), 255, 1)
            else:
                pen.line((45, 75 if extra == "flat_short" else 72, 45, 104), 0, 2)
                pen.ellipse((45, 91, 53, 103), outline=0, width=2)
            self.assertIsNone(compare.feature(im, self.bar))

    def test_focused_comparison_preserves_the_staff_and_both_heights(self):
        for i in range(4):
            for src in (self.left, self.right):
                region = compare.focused_head(src, 4, i)
                self.assertEqual(region.height, 192)
                self.assertEqual(compare.glyph(region, 1), [compare.glyph(src, 4)[i]])
        self.assertIsNone(compare.focused_head(self.left, 5, 3))

    def test_instrument_name_requires_initial_clef_and_visible_meter(self):
        im = Image.new("L", (510, 192), 255)
        im.paste(self.left, (150, 0))
        pen = ImageDraw.Draw(im)
        for x in (1, 20):
            pen.rectangle((x, 89, x+15, 103), fill=0)
        pen.line((70, 40, 90, 154), 0, 3)
        pen.ellipse((59, 76, 100, 116), outline=0, width=3)
        for y in (67, 99):
            pen.rectangle((117, y, 143, y+26), fill=0)
        snapshot = im.tobytes()
        self.assertEqual(compare.feature(im, self.bar), compare.feature(self.left, self.bar))
        self.assertEqual(im.tobytes(), snapshot)
        for change in (dict(key="1"), dict(measure_index=2), dict(clef="F4")):
            self.assertIsNone(compare.feature(im, dict(self.bar, **change)))
        joined = im.copy()
        mark = ImageDraw.Draw(joined)
        mark.rectangle((58, 72, 104, 120), 255)
        mark.ellipse((59, 72, 95, 120), outline=0, width=4)
        mark.line((96, 72, 96, 104), 0, 2)
        mark.ellipse((96, 91, 104, 103), outline=0, width=2)
        self.assertIsNone(compare.feature(joined, self.bar))
        for x in (109, 138):
            mixed = im.copy()
            shape = ImageDraw.Draw(mixed)
            shape.rectangle((117, 65, 145, 127), fill=255)
            for y in (67, 99):
                shape.rectangle((118, y, 137, y+26), fill=0)
            shape.line((x, 72, x, 104), 0, 2)
            shape.ellipse((x, 91, x+8, 103), outline=0, width=2)
            self.assertIsNone(compare.feature(mixed, self.bar))
        pen.line((35, 96, 35, 148), 0, 2)
        self.assertIsNone(compare.feature(im, self.bar))

    def test_bar_fragment_has_to_reach_the_edge_and_be_solid(self):
        for x in (0, self.left.width-7):
            im = self.left.copy()
            pen = ImageDraw.Draw(im)
            pen.rectangle((x, 65, x+6, 127), 0)
            self.assertEqual(compare.feature(im, self.bar), compare.feature(self.left, self.bar))
            pen.point((x+3, 85), 255)
            self.assertIsNone(compare.feature(im, self.bar))
        self.assertFalse(compare.solid_edge(self.left, (13, 67, 20, 126)))

    def test_count_tail_uses_only_a_verified_neighbour_and_keeps_the_original(self):
        from qwen_local_harness.scores import proof
        label = ["×8", 230, 39, 323]
        row = dict(page=5, navigation=[label], isolated_counts=[[label, [228, 37, 325, 58]]])
        coords = [dict(page=1, box=b) for b in ([0, 0, 300, 192], [300, 0, 660, 192])]
        tails = proof.count_tails([row], coords, [5])
        self.assertFalse(proof.count_tails([row], coords, [4, 5]))
        self.assertFalse(proof.count_tails([row], coords, [6]))
        moved = [dict(c, page=2) for c in coords]
        self.assertEqual(proof.count_tails([row], moved, [4, 5]), tails)
        im = self.left.copy()
        pen = ImageDraw.Draw(im)
        pen.rectangle((0, 64, 6, 128), 0)
        pen.rectangle((0, 39, 22, 55), 0)
        original = im.tobytes()
        self.assertIsNone(compare.feature(im, self.bar))
        root = ET.fromstring('<score><part><measure><barline><repeat direction="backward" times="8"/>'
                             '</barline></measure><measure/></part></score>')
        self.assertEqual(compare.feature(proof.reference_image(im, 1, tails, root), self.bar),
                         compare.feature(self.left, self.bar))
        root.find(".//repeat").set("times", "4")
        self.assertIs(im, proof.reference_image(im, 1, tails, root))
        self.assertEqual(compare.feature(proof.proof_image(im, tails[1]), self.bar),
                         compare.feature(self.left, self.bar))
        self.assertEqual(im.tobytes(), original)
        self.assertFalse(proof.count_tails([dict(row, navigation=[])], coords, [5]))
        self.assertFalse(proof.count_tails([dict(row, navigation=[label, label])], coords, [5]))
        coords[1]["page"] = 2
        self.assertFalse(proof.count_tails([row], coords, [5]))

    def test_flat_near_left_edge_cannot_be_ignored(self):
        im = self.left.crop((20, 0, 360, 192))
        draw = ImageDraw.Draw(im)
        draw.line((3, 72, 3, 104), 0, 2)
        draw.ellipse((3, 91, 11, 103), outline=0, width=2)
        self.assertIsNone(compare.feature(im, self.bar))

    def test_recognized_meter_does_not_count_as_extra_head(self):
        im = Image.new("L", (420, 192), 255)
        im.paste(self.left, (50, 0))
        draw = ImageDraw.Draw(im)
        for y in (67, 99):
            draw.rectangle((11, y, 29, y + 26), fill=0)
        self.assertEqual(compare.feature(im, self.bar), compare.feature(self.left, self.bar))

    def test_model_pass_cannot_confirm_conflict_or_missing_heads(self):
        service = Mock()
        service.sources.config.return_value = ({"host": "127.0.0.1"}, None)
        service.generate.return_value = response("completed", choices=[{"message": {"content": '{"decision":"pass"}'}}])
        with patch.object(review.runtime, "props", return_value={"vision": True, "n_ctx": 65536}):
            for im in (self.left, Image.new("L", self.left.size, 255)):
                result, reason = review.infer(service, [(0, im, self.right)], [self.bar], "r0", lambda: None)
                self.assertFalse(result)
                self.assertTrue(reason)
            self.assertEqual(review.infer(service, [(0, self.right, self.right)], [self.bar], "r0", lambda: None), ([], ""))

    def test_height_is_advisory_and_event_is_bound_locally(self):
        service = Mock()
        service.sources.config.return_value = ({"host": "127.0.0.1"}, None)
        with patch.object(review.runtime, "props", return_value={"vision": True, "n_ctx": 65536}):
            for raw in ['{"source":"higher"}', '{"source":"unknown"}', '{"source":"same"}',
                        '{"source":"lower","event_id":"fake"}', '{"source":"higher","source":"lower"}',
                        '{"source":"lower"}']:
                service.generate.return_value = response("completed", choices=[{"message": {"content": raw}}])
                result, reason = review.infer(service, [(0, self.left, self.right)], [self.bar], "r2", lambda: None)
                if raw == '{"source":"lower"}':
                    self.assertFalse(reason)
                    i, change = result[0]
                    self.assertEqual((i, change["revision"], change["before"], change["after"]), (0, "r2", "B5", "B4"))
                    self.assertEqual(change["event_id"], self.bar["events"][0]["event_id"])
                else:
                    self.assertTrue(reason)
                    self.assertFalse(result)
            self.assertEqual(service.generate.call_args.args[3], 512)
            prompt = service.generate.call_args.args[2][0]["content"][0]["text"]
            self.assertNotIn("B4", prompt)
            self.assertNotIn("B5", prompt)

    def test_uncertain_full_measure_requires_new_survey_and_bound_proposal(self):
        from qwen_local_harness.scores import pipeline, proof, reader
        for height in ("same", "lower"):
            p = Mock(source=Path("source"), folder=Path("render"))
            reviewer = Mock(p=p, s={"best": "r0", "holds": []}, cfg={})
            reviewer.heading.return_value = []
            reviewer.ask.side_effect = [{"finding": "uncertain", "missing": [], "correction": ""},
                                        {"source": height}, {"finding": "match", "missing": [], "correction": ""}]
            reviewer.views.source.return_value = self.left
            reviewer.views.render.return_value = self.right
            def adopt(i, proposal, manual):
                self.assertFalse(manual)
                self.assertIn("モデル", proposal["evidence"])
                self.assertEqual((proposal["revision"], proposal["after"]), ("r0", "B4"))
                reviewer.s["best"] = "r1"
            p.change.side_effect = adopt
            corrected = music.parse(ET.tostring(self.root))
            corrected.find(".//octave").text = "4"
            with (patch.object(pipeline, "crop", side_effect=[self.left, self.right, self.left]),
                  patch.object(pipeline, "score", return_value=corrected),
                  patch("qwen_local_harness.scores.directed.linked", return_value=False),
                  patch.object(reader, "survey", return_value=())):
                if height == "same":
                    with self.assertRaises(reader.Incomplete):
                        proof.Proof.measure(reviewer, 0, [self.bar])
                    p.change.assert_not_called()
                else:
                    self.assertEqual(proof.Proof.measure(reviewer, 0, [self.bar])[0]["events"][0]["pitch"], "B4")
                    self.assertEqual(reviewer.ask.call_count, 3)

    def test_rejected_height_cannot_be_replayed_by_geometry_or_resume(self):
        from threading import Event
        from qwen_local_harness.scores import pipeline
        import os
        stale = review.propose(self.bar, "r0", self.bar["events"][0], "set_pitch", "B5", "B4", "旧候補")
        for raw, calls, changes in [('{"source":"lower"}', 0, 1), ('{"source":"same"}', 0, 0),
                                    ('{"source":"unknown"}', 0, 0), ('invalid', 0, 0),
                                    ('{"source":"lower"}', 1, 0)]:
            state = dict(choices={}, best="r0", calls=calls, holds=[], checked=[], notes_audited=True,
                         pending=[[0, stale]], survey_rev="r0", rejected=[])
            service = Mock()
            service.sources.config.return_value = ({"host": "127.0.0.1"}, None)
            service.generate.return_value = response("completed", choices=[{"message": {"content": raw}}])
            with tempfile.TemporaryDirectory() as d:
                job = pipeline.Pipeline(service, Path(d), state, state.update, Event(), None)
                with (patch.object(review.runtime, "props", return_value={"vision": True, "n_ctx": 65536}),
                      patch.dict(os.environ, QWEN_SCORE_INFERENCES="1"),
                      patch.object(pipeline, "score", return_value=self.root),
                      patch.object(pipeline, "crop", side_effect=[self.left, self.right]*2),
                      patch.object(job, "change") as change):
                    job.audit([self.bar])
                    self.assertEqual(change.call_count, changes)
                    self.assertEqual(state["unchecked"], 1)
                    self.assertEqual(state["best"], "r0")
                    self.assertFalse(state["pending"])
                    if changes:
                        self.assertIn("モデル", change.call_args.args[1]["evidence"])

    def test_zip_error_is_actionable_without_exposing_log(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve()
            self.left.save(path / "p0.png")
            def failed(*args):
                (path / "omr/book.log").write_bytes(b"private ReadOnlyFileSystemException ZipFileSystem.checkWritable")
                return 1
            with patch.object(adapters, "run", failed), patch.object(adapters, "executable", return_value="omr"):
                with self.assertRaisesRegex(music.Problem, "ZIP") as error:
                    adapters.recognize(path, [{}], {}, lambda: None)
                self.assertNotIn("private", str(error.exception))
