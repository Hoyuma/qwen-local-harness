"""Bounded, synthetic navigation labels. No real PDF or application required."""

import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import printed, raster


def score():
    root = ET.Element("score-partwise")
    part = ET.SubElement(root, "part")
    for n in range(4):
        note = ET.SubElement(ET.SubElement(part, "measure", number=str(n+1)), "note")
        ET.SubElement(note, "duration").text = "24"
    return root


class Printed(unittest.TestCase):
    def setUp(self):
        self.boxes = [{"page": 1, "box": (i*200, 10, i*200+200, 202)} for i in range(4)]
        self.im = Image.new("L", (200, 192), 255)
        for y in (88, 104):
            ImageDraw.Draw(self.im).ellipse((177, y-3, 183, y+3), 0)

    def test_vertical_alignment_reuses_coordinates_only_on_the_correct_page(self):
        root = score()
        ET.SubElement(root.find("part")[2], "print", {"new-page": "yes"})
        coords = [dict(row, page=p) for p in (1, 3) for row in self.boxes[:2]]
        labels = printed.page_labels([
            {"page": 5, "navigation": [["Segno", 20, 40, 55], ["To Coda", 210, 40, 270]]},
            {"page": 7, "navigation": [["D.S. al Coda", 20, 40, 110], ["Coda", 210, 40, 270]]},
        ], [5, 6, 7])
        self.assertEqual([printed.placement(coords, label) for label in labels], list(range(4)))
        self.assertFalse(printed.aligned(score(), coords))
        self.assertTrue(printed.aligned(root, coords))
        printed.recover(root, coords, labels, lambda _: None)
        self.assertEqual([list(node.attrib)[0] for node in root.iter("sound")],
                         ["segno", "tocoda", "dalsegno", "coda"])
        bad = score()
        printed.recover(bad, coords, labels, lambda _: None)
        self.assertIsNone(bad.find(".//sound"))

    def test_scan_needs_both_dots_known_end_and_complete_multiplier(self):
        from PIL import ImageFont
        for label, dots, expected in [("×8", True, "8"), ("×12", True, "12"), ("×8", False, None),
                                      ("8", True, None), ("+8", True, None),
                                      ("×1", True, None), ("×08", True, None), ("×8?", True, None)]:
            with self.subTest(label=label, dots=dots):
                im = self.im.copy() if dots else Image.new("L", self.im.size, 255)
                draw = ImageDraw.Draw(im)
                if label.startswith("×"):
                    draw.line((107, 27, 122, 42), fill=0, width=2)
                    draw.line((107, 42, 122, 27), fill=0, width=2)
                    label = label[1:]
                draw.text((126, 12), label, font=ImageFont.load_default(size=32), fill=0)
                root = score()
                line = ET.SubElement(root.find("part")[2], "barline")
                end = ET.SubElement(line, "repeat", direction="backward")
                notes = printed.recover(root, self.boxes, [], lambda _: im)
                self.assertEqual(end.get("times"), expected)
                if expected:
                    self.assertIn("画像", notes[0][1])
                    del end.attrib["times"]
                    duplicate = im.copy()
                    duplicate.paste(im.crop((100, 0, 160, 60)), (15, 0))
                    self.assertIsNone(printed.scan_total(duplicate))
                    end.set("times", "4")
                    self.assertTrue(printed.recover(root, self.boxes, [], lambda _: im))
                    self.assertEqual(end.get("times"), "4")

    def test_total_requires_unique_label_dots_and_matching_end(self):
        for value, old, duplicate, dots, expected in [
            ("×8", None, False, True, "8"), ("× 10000", None, False, True, "10000"),
            ("×10001", None, False, True, None), ("×8", "4", False, True, "4"),
            ("×8", None, True, True, None), ("×8", None, False, False, None),
        ]:
            root = score()
            end = ET.SubElement(ET.SubElement(root.find("part")[2], "barline"), "repeat", direction="backward")
            if old:
                end.set("times", old)
            holds = printed.recover(root, self.boxes, [[value, 535, 45, 590]]*(1+duplicate),
                                    lambda _: self.im if dots else None)
            self.assertEqual(end.get("times"), expected)
            self.assertEqual(holds[0][0], 2)
        root = score()
        printed.recover(root, self.boxes, [["×8", 535, 45, 590]], lambda _: self.im)
        self.assertIsNone(root.find(".//repeat"))

    def test_jumps_are_all_or_nothing(self):
        labels = [[v, 15+200*i, 45, 70+200*i]
                  for i, v in enumerate(["\ue047", "To Coda", "D.S. al Coda", "\ue048"])]
        root = score()
        holds = printed.recover(root, self.boxes, labels, lambda _: None)
        self.assertEqual([v[0] for v in holds], [0, 1, 2, 3])
        self.assertEqual([e.attrib for e in root.iter("sound")],
                         [{"segno": "1"}, {"tocoda": "1"}, {"dalsegno": "1"}, {"coda": "1"}])
        self.assertEqual([e.text for e in root.iter("offset")], ["24", "24"])
        for bad in (labels[:-1], labels[1:], labels + labels[:1], labels + [["Fine", 30, 50, 60]],
                    labels + [["D.C.", 910, 45, 950]]):
            root = score()
            self.assertTrue(printed.recover(root, self.boxes, bad, lambda _: None))
            self.assertIsNone(root.find(".//sound"))

    def test_do_not_make_dc_point_to_the_wrong_start(self):
        from pathlib import Path
        from threading import Event
        from qwen_local_harness.scores import pipeline
        for page, holds in [([1, 2], [{"index": 2, "boundary": True}]), ([5], [])]:
            state = {"choices": {}, "mapped": True, "page": page, "holds": holds}
            job = pipeline.Pipeline(None, Path("."), state, state.update, Event(), None)
            root = score()
            with patch.object(job, "validated_render") as render:
                job.printed_route(root, self.boxes, [["D.C.", 625, 45, 665]], [], root)
                render.assert_not_called()
                self.assertTrue(state["holds"][-1]["deferred"])

    def test_no_overwrite_or_inference_across_staff_boundaries(self):
        for kind in ("existing", "misaligned", "parts"):
            root = score()
            if kind == "existing":
                ET.SubElement(root.find("part")[0], "sound", fine="yes")
            if kind == "misaligned":
                ET.SubElement(root.find("part")[2], "print", {"new-system": "yes"})
            if kind == "parts":
                ET.SubElement(root, "part")
            snapshot = ET.tostring(root)
            printed.recover(root, self.boxes, [["D.C.", 445, 35, 480]], lambda _: None)
            self.assertEqual(snapshot, ET.tostring(root))

    def test_decoder_never_copies_neighbouring_text_or_empty_glyphs(self):
        page = Mock()
        page.get_rotation.return_value = 0
        page.get_bbox.return_value = (0, 0, 200, 100)
        text = page.get_textpage.return_value
        text.get_text_range.return_value = "private\r\n×8"
        text.count_chars.return_value = 11
        text.get_charbox.side_effect = lambda j: ((j-1)*10, 65, (j-1)*10+8, 80)
        image = Image.new("L", (200, 100), 255)
        api = Mock()
        api.raw.FPDFText_GetTextObject.return_value = 1
        api.raw.FPDFTextObj_GetTextRenderMode.return_value = 0
        other = image.copy()
        page.render.return_value.to_pil.return_value = other
        with patch.dict("sys.modules", {"pypdfium2": api}):
            for x in [82, 92]:
                ImageDraw.Draw(image).line((x, 21, x, 34), 0, 2)
            self.assertEqual(raster.printed_labels(page, image, 100, 1), [["×8", 80, 20, 98]])
            # Nonblank regions can still be an invisible PDF layer over staff lines.
            page.render.return_value.to_pil.return_value = image
            self.assertEqual(raster.printed_labels(page, image, 100, 1)[0][0], "uncertain")
            api.raw.FPDFTextObj_GetTextRenderMode.return_value = 3
            self.assertEqual(raster.printed_labels(page, image, 100, 1)[0][0], "uncertain")
        for raw in ["D.C. al Fine.", "D.C. al Coda2", "D.C. only if needed", "×8 more times", "×8 + 2"]:
            text.count_chars.return_value = len(raw)
            text.get_text_range.return_value = raw
            self.assertEqual(raster.printed_labels(page, image, 100, 1)[0][0], "uncertain")
        text.count_chars.return_value = 5000000
        self.assertFalse(raster.printed_labels(page, image, 100, 1))
        page.get_rotation.return_value = 90
        self.assertFalse(raster.printed_labels(page, image, 100, 1))

    def test_page_number_and_score_glyphs_need_separation_from_visible_count(self):
        import re
        text = Mock()
        def check(raw, digit):
            text.get_charbox.side_effect = lambda j: digit if j == 0 else (110+j*6, 20, 115+j*6, 30)
            line = re.search(r".+", raw)
            return raster.isolated_count(text, line, list(raster._LABEL.finditer(line.group())), raw)
        far = (15, 20, 20, 30)
        self.assertTrue(check("2 \ue044 \ue0a4 \ue050 ×8", far))
        self.assertFalse(check("2 \ue044 \ue0a4 \ue050 ×8", (151, 18, 158, 25)))
        for s in ["2 \ue0a4 ×8 more", "2 \ue0a4 ×8 + 2", "2 \ue0a4 ×8 ×8",
                  "2 \ue0a4 ×8 Fine", "2 \ue0a4 追加 ×8", "2 ×8", "2 \ue0a4 ×8\r\n0", "2 \ue0a4 ×8\r\nmore times"]:
            self.assertFalse(check(s, far))

    def test_right_edge_and_native_readback_are_mandatory(self):
        from qwen_local_harness.scores.music import Problem
        for side in ["middle", "left", "right"]:
            root = score()
            line = ET.SubElement(root.find("part")[2], "barline", location=side)
            end = ET.SubElement(line, "repeat", direction="backward")
            printed.recover(root, self.boxes, [["×8", 535, 45, 590]], lambda _: self.im)
            self.assertEqual(end.get("times"), "8" if side == "right" else None)
        native = ET.fromstring("<r><Score><Staff><Measure/><Measure/><Measure>"
                               "<endRepeat>2</endRepeat></Measure></Staff></Score></r>")
        with self.assertRaises(Problem):
            printed.validate_marks({2: root.find("part")[2]}, native)
        native.find(".//endRepeat").text = "8"
        printed.validate_marks({2: root.find("part")[2]}, native)

    def test_original_is_immutable_and_failed_render_is_held(self):
        from pathlib import Path
        from threading import Event
        from qwen_local_harness.scores import pipeline
        from qwen_local_harness.scores.music import Problem

        root = score()
        ET.SubElement(ET.SubElement(root.find("part")[2], "barline"), "repeat", direction="backward")
        original = ET.tostring(root)
        state = {"choices": {}, "mapped": True, "holds": [], "best": "r0", "initial": "r0"}
        job = pipeline.Pipeline(None, Path("."), state, state.update, Event(), None)
        with (patch.object(pipeline, "crop", return_value=self.im),
              patch.object(job, "validated_render", side_effect=Problem("incomplete"))):
            job.printed_route(root, self.boxes, [["×8", 535, 45, 590]], [], root)
        self.assertEqual(ET.tostring(root), original)
        self.assertEqual(state["best"], "r0")
        self.assertTrue(state["holds"] and all(h["deferred"] for h in state["holds"]))

    def test_reflow_cannot_mask_different_starts_or_damage_history(self):
        from pathlib import Path
        from threading import Event
        from qwen_local_harness.scores import pipeline

        root = score()
        ET.SubElement(ET.SubElement(root.find("part")[2], "barline"), "repeat", direction="backward")
        original = score()
        ET.SubElement(original.find("part")[2], "print", {"new-system": "yes"})
        state = {"choices": {}, "layout": None, "mapped": True, "holds": [], "best": "r0", "initial": "r0"}
        job = pipeline.Pipeline(None, Path("."), state, state.update, Event(), None)
        with (patch.object(pipeline, "crop", return_value=self.im),
              patch.object(job, "validated_render", return_value="r1") as render,
              patch.object(pipeline.proof, "native"),
              patch.object(pipeline.directed, "validate_native"),
              patch.object(printed, "validate_marks"),
              patch.object(pipeline.music, "inspect", return_value=[]),
              patch.object(job, "accept") as accept):
            job.printed_route(root, self.boxes, [["×8", 535, 45, 590]], [], original)
            render.assert_not_called()
            self.assertTrue(state["holds"][0]["deferred"])
            state["holds"] = []
            job.printed_route(root, self.boxes, [["×8", 535, 45, 590]], [], root)
            changes = accept.call_args.args[2]["recovered"]
            self.assertEqual(list(changes.keys()), [2])
            self.assertIn("8回", changes[2][0])
