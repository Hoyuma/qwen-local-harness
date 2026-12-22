"""Isolated, artificial labels. Never infer a transposition from the scan."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont

from qwen_local_harness.scores import adapters, batches, raster, scan_part, staff_context


def sample(text="Clarinet in B-flat", *, size=36, dy=0, sign=True):
    font = ImageFont.load_default(size=size)
    image = Image.new("L", (1200, 240), 255)
    pen = ImageDraw.Draw(image)
    l, t, r, b = pen.textbbox((0, 0), text, font=font)
    pen.text((575-r, 120+dy-(t+b)/2), text, font=font, fill=0)
    for y in range(80, 161, 20):
        pen.line((600, y, 1199, y), 0, 2)
    if sign:
        pen.ellipse((634, 51, 654, 97), outline=0, width=5)
        pen.line((650, 85, 616, 124), 0, 7)
        pen.ellipse((614, 116, 661, 158), outline=0, width=5)
        pen.arc((629, 125, 655, 153), 90, 270, 0, 4)
        pen.line((636, 86, 651, 185), 0, 4)
        pen.ellipse((623, 172, 639, 192), 0)
        pen.arc((623, 165, 652, 194), 0, 90, 0, 4)
    return image


BOX = [300, 0, 1200, 240]


class ScannedPart(unittest.TestCase):
    def test_only_a_blank_text_layer_enables_the_fallback(self):
        page = Mock()
        page.get_rotation.return_value = 0
        page.get_bbox.return_value = (0, 0, 1200, 240)
        text = page.get_textpage.return_value
        for line in ("", " ", "\r\n\u00a0\u3000", "Clarinet in B-flat", "B-flat Trumpet", "x"*24001):
            row = {}
            text.count_chars.return_value = len(line)
            text.get_text_range.return_value = line
            raster.printed_labels(page, sample(), 240, 1, row)
            self.assertIs(row["image_only"], not line.strip())

    def test_two_keys_and_both_kinds_of_measure_box(self):
        for key, pitch in (("B", 10), ("E", 3)):
            for size, x in ((36, 300), (32, 600)):
                image = sample(f"Clarinet in {key}-flat", size=size)
                original = image.tobytes()
                label = scan_part.locate(image, [x, *BOX[1:]])
                self.assertEqual(label[2], pitch)
                self.assertNotIn("Clarinet", json.dumps(label))
                self.assertEqual(image.tobytes(), original)

    def test_similar_words_supersets_unknown_keys_and_marks(self):
        for text in ("Clarinet", "Clarinet in Bb", "Clarinet in A", "Clarinet in G-flat",
                     "Clarinet in E-sharp", "Bass Clarinet in B-flat", "Clarinet in B-flat concert",
                     "Clarinet in B-flat 2", "Clavinet in B-flat", "Clarinet ln B-flat",
                     "Clarinet in 8-flat", "Clarinet in B-fiat", "Clarinet in B-flat.",
                     "Clarinet in B-tlat", "Clarinet in B-flot", "Clarinet in L-flat",
                     "Clarinet in H-flat", "Clarinet in B-1lat", "Clarinet In B-flat",
                     "ClaPinet in B-flat", "Clarin8t in B-flat", "Clarinet in B+flat"):
            with self.subTest(label=text):
                self.assertIsNone(scan_part.locate(sample(text), BOX))

    def test_staff_geometry_and_isolated_ink_are_required(self):
        image = sample()
        image.paste(0, (80, 34, 84, 38))
        broken = sample()
        broken.paste(255, (600, 78, 614, 85))
        blob = sample(sign=False)
        ImageDraw.Draw(blob).ellipse((614, 51, 661, 193), 0)
        for im in (sample(size=20), sample(dy=-65), sample(sign=False), blob, broken, image):
            self.assertIsNone(scan_part.locate(im, BOX))

    def test_lost_pages_and_cancellation_are_not_a_missing_label(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / "broken.png").write_bytes(b"broken")
        for name in ("broken.png", "missing.png"):
            with self.assertRaises(ValueError):
                scan_part.check_label({"page": 1}, BOX, home / name, lambda: None)
        with self.assertRaises(KeyboardInterrupt):
            scan_part.check_label({"page": 1}, BOX, home / "missing.png", Mock(side_effect=KeyboardInterrupt))

    def test_a_common_book_face_when_installed(self):
        try:
            font = ImageFont.truetype("georgia.ttf", 40)
        except OSError:
            self.skipTest("Georgia is not installed")
        with patch.object(ImageFont, "load_default", return_value=font):
            image = sample()
        self.assertEqual(scan_part.locate(image, BOX)[2], 10)

    def test_image_only_first_page_adds_holds_without_editing_the_raw_score(self):
        xml = (b"<score-partwise><part><measure><attributes><divisions>1</divisions></attributes>"
               b"<note><pitch><step>A</step><octave>4</octave></pitch><duration>1</duration></note>"
               b"</measure></part></score-partwise>")
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        part = home / "part-a"
        (part / "source").mkdir(parents=True)
        sample().save(part / "p0.png")
        sample().save(part / "source/bar0.png")
        for name in ("initial", "recognized"):
            (part / (name+".musicxml")).write_bytes(xml)
        digest = hashlib.sha256(xml).hexdigest()
        for page, enabled in (({"page": 1, "image_only": True}, True),
                              ({"page": 1}, True), ({"page": 1, "image_only": False}, False),
                              ({"page": 2, "image_only": True}, False)):
            dest = Path(self.enterContext(tempfile.TemporaryDirectory(dir=home)))
            record = dict(pages=[page], coords=[{"page": 1, "box": BOX}], total=1, raw_digest=digest,
                          extra=[], boundaries=[])
            with (patch.object(adapters, "decode", return_value=[page["page"]]),
                  patch.object(batches, "batches", return_value=[(part, record)])):
                root, coords, _, _, mapped = batches.prepare(
                    dest, {"kind": "pdf", "pages": "", "choices": {}, "fingerprint": "test"},
                    lambda: None, lambda **kwargs: None)
            self.assertTrue(mapped)
            pages = json.loads((dest / "mapping.json").read_bytes())
            self.assertNotIn("Clarinet", json.dumps(pages))
            findings = list(staff_context.holds(root, pages, coords, None, None, lambda: None))
            self.assertEqual(findings, [(0, staff_context.PART)] if enabled else [])
            self.assertEqual(ET.tostring(root), xml)
            self.assertEqual((part / "recognized.musicxml").read_bytes(), xml)

