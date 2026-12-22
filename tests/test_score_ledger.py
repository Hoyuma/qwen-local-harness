"""Synthetic 16px staves. Never depend on private scores or a model."""
import json
import tempfile
import unittest
from threading import Event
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

    def test_pitch_suggestion_requires_matching_clef_neighbours_and_one_displacement(self):
        b = compare.feature(self.right, self.bar)
        for y, pitch in [(32, "C6"), (48, "A5"), (72, "E5"), (88, "C5")]:
            a = [(y, "filled", False)] + b[1:]
            self.assertEqual(compare.advisory_delta(self.bar, a, b)[:4], (0, "set_pitch", "B5", pitch))
            self.assertFalse(list(compare.evidence(self.bar, a, b)))
        for bad in [None, b, b[:2], [(96, "filled", False)] + b[1:], [(72, "filled", True)] + b[1:],
                    [(72, "filled", False), (72, "filled", False)] + b[2:]]:
            self.assertIsNone(compare.advisory_delta(self.bar, bad, b))
        for attrs in [dict(clef="F4"), dict(key="1"), dict(transpose=2), dict(marks=["tempo:quarter=99"]),
                      dict(issues=["不明"]), dict(complex=True)]:
            self.assertIsNone(compare.advisory_delta(dict(self.bar, **attrs), a, b))
        sharp = [(40, "filled", True)] + b[1:]
        self.assertEqual(compare.advisory_delta(self.bar, sharp, b)[:4], (0, "set_alter", "0", "1"))
        dup = dict(self.bar, events=self.bar["events"][:3] + [dict(self.bar["events"][3], pitch="B4")])
        self.assertIsNone(compare.advisory_delta(dup, sharp, b))
        # A geometric sharp is not sufficient for an assisted proposal.
        for decision in ("unknown", "flat", "none", "natural", "sharp"):
            ask = Mock(return_value={"source": decision})
            args = ask, (0, self.right, self.right), self.bar, "r0", sharp, b, compare.advisory_delta(self.bar, sharp, b)
            if decision == "sharp":
                self.assertEqual(review.confirmed_delta(*args)["after"], "1")
            else:
                with self.assertRaises(review.reader.Incomplete):
                    review.confirmed_delta(*args)

    def test_no_model_pitch_for_normal_obscured_or_multiple_changes(self):
        service = Mock()
        service.sources.config.return_value = ({"host": "127.0.0.1"}, None)
        with patch.object(review.runtime, "props", return_value={"vision": True, "n_ctx": 65536}):
            for action, before, after in (("set_pitch", "B5", "A5"), ("set_alter", "0", "1")):
                p = review.propose(self.bar, "r0", self.bar["events"][0], action, before, after, "モデル")
                service.generate.return_value = response("completed", choices=[{"message": {"content": json.dumps(p)}}])
                for im in (self.right, Image.new("L", self.right.size, 255), crop([72, 72, 128, 112])):
                    got, reason = review.infer(service, [(0, im, self.right)], [self.bar], "r0", lambda: None)
                    self.assertFalse(got)
                    self.assertTrue(reason)

    def test_no_staff_pitch_change_with_tuning_hidden_or_unmodelled_marks(self):
        a, b = [compare.feature(im, self.bar) for im in (crop([72, 80, 128, 112]), self.right)]
        p = review.propose(self.bar, "r0", self.bar["events"][0], "set_pitch", "B5", "E5", "画像")
        for extra in [
            '<notations><technical><string>1</string><fret>19</fret></technical></notations>',
            '<notations><articulations><staccato/></articulations></notations>',
            '<notations><fermata/></notations>', '<notations><other-notation/></notations>',
            '<instrument id="P1-I1"/>', '<staff>2</staff>', '<lyric><text>la</text></lyric>',
            '<notehead>x</notehead>', 'hidden', 'tuning',
        ]:
            with self.subTest(extra=extra):
                root = ET.fromstring(ET.tostring(self.root))
                note = root.find(".//note")
                if extra == "hidden":
                    note.set("print-object", "no")
                elif extra == "tuning":
                    root.find(".//attributes").append(ET.fromstring(
                        "<staff-details><staff-tuning line='1'><tuning-step>E</tuning-step>"
                        "<tuning-octave>4</tuning-octave></staff-tuning></staff-details>"))
                    root.find("part").append(ET.fromstring(ET.tostring(self.root.find(".//measure"))))
                else:
                    note.append(ET.fromstring(extra))
                bars = music.inspect(root)
                for bar in bars:
                    self.assertTrue(bar.get("protected_pitch"))
                    self.assertIsNone(compare.advisory_delta(bar, a, b))
                    self.assertIsNone(compare.octave_delta(bar, compare.feature(self.left, self.bar), b))
                with self.assertRaises(music.Problem):
                    music.apply(root, bars, 0, p, unmarked=True)

    def test_custom_barlines_clefs_and_measure_styles_suppress_pitch_evidence(self):
        a = compare.feature(crop([72, 80, 128, 112]), self.bar)
        b = compare.feature(self.right, self.bar)
        sharp = [(40, "filled", True)] + b[1:]
        for tag in ("fermata", "coda", "segno", "clef", "measure-repeat", "slash", "beat-repeat"):
            with self.subTest(tag=tag):
                root = ET.fromstring(ET.tostring(self.root))
                attrs = root.find(".//attributes")
                if tag in ("fermata", "coda", "segno"):
                    ET.SubElement(ET.SubElement(root.find(".//measure"), "barline"), tag)
                elif tag == "clef":
                    attrs.append(ET.fromstring("<clef><sign>TAB</sign><line>5</line></clef>"))
                else:
                    ET.SubElement(ET.SubElement(attrs, "measure-style"), tag, type="start").text = "1"
                    root.find("part").append(ET.fromstring(ET.tostring(self.root.find(".//measure"))))
                for bar in music.inspect(root):
                    self.assertTrue(bar.get("protected_pitch"))
                    self.assertIsNone(compare.advisory_delta(bar, a, b))
                    self.assertFalse(list(compare.evidence(bar, sharp, b)))

    def test_disputed_sharp_never_falls_back_to_a_geometric_edit(self):
        from qwen_local_harness.scores import pipeline
        b = compare.feature(self.right, self.bar)
        sharp = [(40, "filled", True)] + b[1:]
        for style in ("measure-repeat", "slash", "beat-repeat", "plain", "single", "single-resume"):
            with self.subTest(style=style), tempfile.TemporaryDirectory() as d:
                root = ET.fromstring(ET.tostring(self.root))
                if style.startswith("single"):
                    m = root.find(".//measure")
                    for note in m.findall("note")[1:]:
                        m.remove(note)
                    m.find("attributes/time/beats").text = "1"
                elif style != "plain":
                    attrs = root.find(".//attributes")
                    ET.SubElement(ET.SubElement(attrs, "measure-style"), style, type="start").text = "1"
                bar, = music.inspect(root)
                n = len(bar["events"])
                state = dict(choices={}, best="r0", calls=0, holds=[], checked=[], rejected=[], notes_audited=True)
                error = "臨時記号の種類と計測が一致しません"
                if style == "single-resume":
                    old = review.propose(bar, "r0", bar["events"][0], "set_alter", "0", "1", "旧候補")
                    state.update(survey_rev="r0", pending=[[0, old]], operation="resume")
                    error = "モデル未接続"
                job = pipeline.Pipeline(Mock(), Path(d), state, state.update, Event(), None)
                with (patch.object(job, "features", return_value=[(sharp[:n], b[:n])]),
                      patch.object(review, "infer", return_value=([], error)),
                      patch.object(pipeline, "crop", return_value=self.right),
                      patch.object(pipeline, "score", return_value=root),
                      patch.object(job, "change") as change):
                    job.audit([bar])
                    change.assert_not_called()
                    self.assertEqual(state["best"], "r0")
                    self.assertFalse(state["pending"])
                    self.assertFalse(any(h.get("proposal") for h in state["holds"]))

    def test_isolated_sharp_does_not_hide_another_accidental(self):
        im = self.right.copy()
        pen = ImageDraw.Draw(im)
        for x in (95, 103):
            pen.line((x, 61, x, 99), 0, 2)
        for y in (73, 85):
            pen.line((91, y+2, 107, y-2), 0, 3)
        a, b = compare.feature(im, self.bar), compare.feature(self.right, self.bar)
        self.assertEqual(compare.advisory_delta(self.bar, a, b)[:4], (1, "set_alter", "0", "1"))
        pen.line((172, 107, 172, 136), 0, 2)
        pen.ellipse((172, 122, 180, 136), outline=0, width=2)
        self.assertIsNone(compare.feature(im, self.bar))
        split = self.right.copy()
        pen = ImageDraw.Draw(split)
        for x in (96, 105):
            pen.line((x, 61, x, 99), 0, 2)
        pen.rectangle((93, 79, 109, 81), fill=0)
        for x in (93, 103):
            pen.rectangle((x, 74, x+6, 76), fill=0)
        self.assertEqual(len(list(compare.symbols(split))), 6)
        self.assertEqual(compare.feature(split, self.bar), a)

    def test_full_survey_holds_pitch_and_rejects_other_findings(self):
        from qwen_local_harness.scores import pipeline, proof, reader
        near = crop([72, 80, 128, 112])
        for finding, correction, direction, offered in [
            ("pitch", "n1=E5", "lower", True), ("uncertain", "", "lower", True),
            ("pitch", "n1=G5", "lower", False), ("rhythm", "", "lower", False),
            ("notes", "", "lower", False), ("match", "", "higher", False),
        ]:
            p = Mock(source=Path("source"), folder=Path("render"))
            reviewer = Mock(p=p, s={"best": "r0", "holds": []}, cfg={})
            reviewer.heading.return_value = []
            reviewer.ask.side_effect = [{"finding": finding, "missing": [], "correction": correction},
                                        {"source": direction}]
            with (patch.object(pipeline, "crop", side_effect=[near, self.right]),
                  patch("qwen_local_harness.scores.directed.linked", return_value=False),
                  patch.object(reader, "survey", return_value=()), self.assertRaises(reader.Incomplete)):
                proof.Proof.measure(reviewer, 0, [self.bar])
            p.change.assert_not_called()
            self.assertEqual(p.offer.called, offered)
            if offered:
                self.assertEqual(p.offer.call_args.args[1]["after"], "E5")

    def test_sharp_split_into_two_five_pixel_fragments_by_staff_mask(self):
        for center in (72, 88, 104, 120):
            for style in ("valid", "bare", "falling", "one", "extra"):
                im = crop([40, center, 128, 112])
                pen = ImageDraw.Draw(im)
                for x in (97, 104):
                    pen.line((x, center-20, x, center+20), 0, 2)
                for y in (center-8, center+8):
                    if style == "bare" or (style == "one" and y > center):
                        continue
                    left, right = (94, 104) if style != "falling" else (104, 94)
                    pen.rectangle((left, y+2, left+4, y+3), 0)
                    pen.rectangle((right, y-3, right+4, y-2), 0)
                    pen.rectangle((98, y-2, 104, y+2), 0)
                if style == "extra":
                    pen.line((160, 60, 160, 103), 0, 3)
                self.assertEqual(len(list(compare.symbols(im))), 4)
                data = compare.feature(im, self.bar)
                if style == "valid":
                    self.assertEqual(data[1], (center, "filled", True))
                    if center == 88:
                        for offset in (-16, 16):
                            wrong = crop([96, center, 128, 112])
                            wrong.paste(im.crop((94, 66, 109, 111)), (94, 66+offset))
                            self.assertIsNone(compare.feature(wrong, self.bar))
                else:
                    self.assertIsNone(data, (style, center))

    def test_octave_confirmation_needs_explicit_choice_and_unmodified_history(self):
        from qwen_local_harness.scores import pipeline, proof, signature
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "1"
            for name in ("r0", "r1", "source"):
                (folder / name).mkdir(parents=True)
            self.right.save(folder / "r0/bar0.png")
            self.left.save(folder / "source/bar0.png")
            self.left.save(folder / "r1/bar0.png")
            raw = (folder / "source/bar0.png").read_bytes()
            for file in (folder / "input", folder.parent / "original"):
                file.write_bytes(raw)
            (folder / "r0/score.musicxml").write_bytes(ET.tostring(self.root))
            digest = signature("png", "")
            digest.update(raw)
            state = dict(choices={}, best="r0", calls=0, kind="png", pages="", fingerprint=digest.hexdigest(),
                         holds=[], checked=[], measures=1, unchecked=1, history=[], rejected=[])
            job = pipeline.Pipeline(Mock(), folder, state, state.update, Event(), None)
            p = review.propose(self.bar, "r0", self.bar["events"][0], "set_pitch", "B5", "B4", "確認用")
            with patch.object(job, "validated_render") as render:
                job.change(0, p, False)
                render.assert_not_called()
            self.assertEqual(state["best"], "r0")
            item, = state["holds"]
            self.assertIn("advisory", item)
            for manual in ({"index": 0, "proposal": {}}, {"index": 1, "proposal": {"directed": {"0": []}}}):
                state["history"] = [dict(manual, manual=True)]
                with self.assertRaises(music.Problem):
                    job.work("apply", item)
            state["history"] = []
            for altered in (dict(item, advisory=None), dict(item, proposal=dict(p, event_id="n2"))):
                with self.assertRaises(music.Problem):
                    job.work("apply", altered)
            state["holds"] = []
            with self.assertRaises(music.Problem):
                job.work("apply", item)
            state["holds"] = [item]

            def render(new, index):
                (folder / "r1/score.musicxml").write_bytes(ET.tostring(new))
                return "r1"

            def native(path):
                notes = "".join(f"<Note><pitch>{n}</pitch></Note>"
                                for n in (83 if path.name == "r0" else pitch, 74, 64, 67))
                return ET.fromstring(f"<museScore><Score><Staff><Measure>{notes}</Measure></Staff></Score></museScore>")

            with patch.object(job, "validated_render", render), patch.object(proof, "native", native):
                pitch = 72
                with self.assertRaises(music.Problem):
                    job.work("apply", item)
                pitch = 71
                job.work("apply", item)
                self.assertEqual(state["best"], "r1")
                self.assertTrue(state["history"][-1]["manual"])
                job.work("undo")
                self.assertEqual(state["best"], "r0")
                job.work("apply", item)
                self.assertEqual(state["best"], "r1")

    def test_offer_needs_explicit_accept_bound_sources_rerender_and_readback(self):
        from qwen_local_harness.scores import pipeline, proof, signature
        near = crop([72, 80, 128, 112])
        service = Mock()
        service.sources.config.return_value = ({"host": "127.0.0.1"}, None)
        service.generate.return_value = response("completed", choices=[{"message": {"content": '{"source":"lower"}'}}])
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d).resolve() / "1"
            for name in ("r0", "r1", "source"):
                (folder / name).mkdir(parents=True)
            near.save(folder / "source/bar0.png")
            self.right.save(folder / "r0/bar0.png")
            (folder / "r0/score.musicxml").write_bytes(ET.tostring(self.root))
            digest = signature("png", "")
            raw = (folder / "source/bar0.png").read_bytes()
            digest.update(raw)
            for file in (folder / "input", folder.parent / "original"):
                file.write_bytes(raw)
            state = dict(choices={}, best="r0", calls=0, holds=[], checked=[], notes_audited=True,
                         kind="png", pages="", fingerprint=digest.hexdigest(), measures=1, history=[], rejected=[])
            job = pipeline.Pipeline(service, folder, state, state.update, Event(), None)
            with patch.object(review.runtime, "props", return_value={"vision": True, "n_ctx": 65536}):
                job.audit([self.bar])
            item, = [h for h in state["holds"] if h.get("advisory")]
            p = item["proposal"]
            self.assertEqual((p["before"], p["after"], p["revision"]), ("B5", "E5", "r0"))
            explicit = music.apply(self.root, [self.bar], 0, p)
            self.assertEqual(explicit.findtext(".//accidental"), "natural")
            self.assertEqual((state["history"], state["best"], state["unchecked"]), ([], "r0", 1))
            for file in (folder / "input", folder.parent / "original", folder / "source/bar0.png",
                         folder / "r0/bar0.png", folder / "r0/score.musicxml"):
                saved = file.read_bytes()
                file.write_bytes(saved + b" ")
                with self.assertRaises(music.Problem):
                    job.work("apply", item)
                file.write_bytes(saved)
            for change in (dict(after="A5"), dict(revision="r1"), dict(event_id="n2")):
                with self.assertRaises(music.Problem):
                    job.work("apply", dict(item, proposal=dict(p, **change)))
            def render(new, i):
                (folder / "r1/score.musicxml").write_bytes(ET.tostring(new))
                return "r1"
            def native(directory):
                pitches = [83 if directory.name == "r0" else heard, 74, 64, 67]
                notes = "".join(f"<Note><pitch>{pitch}</pitch></Note>" for pitch in pitches)
                return ET.fromstring(f"<museScore><Score><Staff><Measure>{notes}</Measure></Staff></Score></museScore>")
            with patch.object(job, "validated_render", render), patch.object(proof, "native", native):
                for heard, frame in [(77, near), (76, self.right)]:
                    frame.save(folder / "r1/bar0.png")
                    with self.assertRaises(music.Problem):
                        job.work("apply", item)
                    self.assertEqual((state["best"], state["history"]), ("r0", []))
                near.save(folder / "r1/bar0.png")
                for path in (folder / "input", folder.parent / "original"):
                    def swap_during_render(new, i):
                        path.write_bytes(b"different")
                        return render(new, i)
                    with patch.object(job, "validated_render", swap_during_render), self.assertRaises(music.Problem):
                        job.work("apply", item)
                    self.assertEqual((state["best"], state["history"]), ("r0", []))
                    path.write_bytes(raw)
                job.work("apply", item)
                self.assertEqual(state["best"], "r1")
                self.assertIsNone(pipeline.score(folder / "r1").find(".//accidental"))
                self.assertTrue(state["history"][-1]["manual"])
                self.assertEqual(state["unchecked"], 1)
                job.work("undo")
                self.assertEqual(state["best"], "r0")
                self.assertIn(item, state["holds"])
                job.work("apply", item)
                self.assertEqual(state["best"], "r1")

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

    def test_octave_offer_and_apply_require_identical_verified_count_geometry(self):
        from qwen_local_harness.scores import pipeline

        label = ["×8", 230, 39, 323]
        page = dict(page=5, navigation=[label], isolated_counts=[[label, [228, 37, 325, 58]]])
        coords = [dict(page=1, box=b) for b in ([0, 0, 300, 192], [300, 0, 660, 192])]
        root = music.parse(ET.tostring(self.root))
        root.find("part").insert(0, ET.fromstring(
            '<measure number="0"><barline><repeat direction="backward" times="8"/></barline></measure>'))
        im = self.left.copy()
        pen = ImageDraw.Draw(im)
        pen.rectangle((0, 64, 6, 128), 0)
        pen.rectangle((0, 39, 22, 55), 0)
        p = review.propose(dict(self.bar, measure_index=2), "r0", self.bar["events"][0],
                           "set_pitch", "B5", "B4", "確認用")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "1"
            for name in ("r0", "source"):
                (folder / name).mkdir(parents=True)
            im.save(folder / "source/bar1.png")
            self.right.save(folder / "r0/bar1.png")
            (folder / "r0/score.musicxml").write_bytes(ET.tostring(root))
            pipeline.write_json(folder / "mapping.json", [page])
            pipeline.write_json(folder / "source/map.json", coords)
            state = dict(choices={}, best="r0", holds=[], kind="pdf", page=[5], fingerprint="example")
            job = pipeline.Pipeline(Mock(), folder, state, state.update, Event(), None)
            with patch.object(music, "inspect", return_value=[{}, self.bar]):
                job.change(1, p, False)
                item, = state["holds"]
                self.assertEqual(item["proposal"], p)
                self.assertEqual(im.tobytes(), pipeline.crop(folder/"source", 1).tobytes())
                pipeline.write_json(folder / "mapping.json", [dict(page, navigation=[])])
                with self.assertRaisesRegex(music.Problem, "比較対象"):
                    job.change(1, p, True, advisory=item["advisory"])
                with self.assertRaisesRegex(music.Problem, "オクターブ"):
                    job.change(1, p, False)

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

    def test_octave_cannot_override_another_correction_or_skip_height_confirmation(self):
        from qwen_local_harness.scores import pipeline, proof, reader
        for finding, correction, calls in [("pitch", "n1=G5", 1), ("pitch", "n2=E5", 1),
                                            ("rhythm", "", 1), ("notes", "", 1),
                                            ("match", "", 2), ("pitch", "n1=B4", 2)]:
            p = Mock(source=Path("source"), folder=Path("render"))
            reviewer = Mock(p=p, s={"best": "r0", "holds": []}, cfg={})
            reviewer.heading.return_value = []
            reviewer.ask.side_effect = [{"finding": finding, "missing": [], "correction": correction},
                                        {"source": "same"}]
            with (patch.object(pipeline, "crop", side_effect=[self.left, self.right]),
                  patch("qwen_local_harness.scores.directed.linked", return_value=False),
                  patch.object(reader, "survey", return_value=()), self.assertRaises(reader.Incomplete)):
                proof.Proof.measure(reviewer, 0, [self.bar])
            p.change.assert_not_called()
            self.assertEqual(reviewer.ask.call_count, calls)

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

    def test_offline_resume_never_replays_an_octave_even_before_first_model_call(self):
        from qwen_local_harness.scores import pipeline
        state = dict(choices={}, best="r0", calls=0, holds=[], checked=[], notes_audited=True,
                     rejected=[], operation="0123456789abcdef" * 2)
        with tempfile.TemporaryDirectory() as d:
            job = pipeline.Pipeline(None, Path(d), state, state.update, Event(), None)
            with (patch.object(pipeline, "score", return_value=self.root),
                  patch.object(pipeline, "crop", side_effect=[self.left, self.right] * 2),
                  patch.object(job, "change") as change):
                job.work("resume")
                change.assert_not_called()
                self.assertEqual((state["best"], state["unchecked"]), ("r0", 1))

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
