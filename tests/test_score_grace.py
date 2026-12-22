"""Synthetic acciaccaturas. The grace is never supplied by a model."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import grace, music, recovery


def study(*, missing=False):
    root = ET.fromstring(
        '<score-partwise><part id="P"><measure number="1"><attributes><divisions>2</divisions>'
        '<time><beats>4</beats><beat-type>4</beat-type></time><clef><sign>G</sign><line>2</line></clef>'
        '</attributes><note><rest measure="yes"/><duration>8</duration><type>whole</type></note>'
        '</measure><measure number="2"/></part></score-partwise>'
    )
    m = root.find("part")[1]
    for i, (p, duration) in enumerate([("C5", 1), ("B4", 4), ("G4", 2), ("A4", 2)]):
        if i == 0 and missing:
            continue
        n = ET.SubElement(m, "note")
        n.append(ET.fromstring(f"<pitch><step>{p[0]}</step><octave>{p[1]}</octave></pitch>"))
        ET.SubElement(n, "duration").text = str(duration)
        ET.SubElement(n, "type").text = {1:"eighth", 2:"quarter", 4:"half"}[duration]
        ET.SubElement(n, "stem").text = "down" if i == 1 else "up"
        if i == 1:
            n.append(ET.fromstring("<notations><ornaments><trill-mark/></ornaments></notations>"))
    row = [
        ("head", "NOTEHEAD_BLACK", "-1", None, 26, 88, 15),
        ("flag", "FLAG_1", None, None, 40, 72, 12),
        ("head", "NOTEHEAD_VOID", "0", None, 60, 97, 20),
        ("head", "NOTEHEAD_BLACK", "2", None, 144, 113, 20),
        ("head", "NOTEHEAD_BLACK", "1", None, 200, 105, 20),
    ]
    return root, row[2:] if missing else row


def staff(*, slash=True, stem=36, size=7):
    image = Image.new("L", (247, 192), 255)
    d = ImageDraw.Draw(image)
    d.ellipse((25-size, 83, 25+size, 94), 0)
    d.line((32, 88, 32, 88-stem), 0, 2)
    d.line((32, 53, 43, 74, 42, 87), 0, 2)
    if slash:
        d.line((25, 74, 44, 58), 0, 2)
    for x, y in ((60, 96), (144, 112), (200, 104)):
        d.ellipse((x-10, y-8, x+10, y+8), 0)
        if y == 96:
            d.ellipse((x-6, y-4, x+6, y+4), 255)
            d.line((x-10, y, x-10, y+48), 0, 2)
        else:
            d.line((x+9, y, x+9, y-48), 0, 2)
    for y in range(64, 129, 16):
        d.line((0, y, image.width-1, y), 0, 2)
    return image


def native(restored):
    measure = ET.fromstring("<Measure><voice/></Measure>")
    for i, (pitch, kind) in enumerate([(72, "eighth"), (71, "half"), (67, "quarter"), (69, "quarter")]):
        chord = ET.SubElement(measure.find("voice"), "Chord")
        ET.SubElement(chord, "durationType").text = kind
        if i == 0 and restored:
            ET.SubElement(chord, "acciaccatura")
        if i == 1:
            ET.SubElement(ET.SubElement(chord, "Ornament"), "subtype").text = "ornamentTrill"
        ET.SubElement(ET.SubElement(chord, "Note"), "pitch").text = str(pitch)
    return measure


class Grace(unittest.TestCase):
    def test_half_beat_surplus_or_missing_attack_preserves_all_original_notes(self):
        for missing in (False, True):
            root, row = study(missing=missing)
            original = ET.tostring(root)
            before = music.inspect(root)[1]
            out = grace.candidate(root.find("part")[1], before, row, staff())
            self.assertEqual(ET.tostring(root), original)
            root.find("part")[1] = out
            after = music.inspect(root)[1]
            self.assertEqual((after["end"], after["issues"], after["marks"]), ("4", [], ["trill:2"]))
            self.assertEqual(after["events"][0]["pitch"], "C5")
            self.assertIsNone(out.find("note").find("duration"))
            self.assertEqual(out.find("note/grace").get("slash"), "yes")
            old = native(False)
            if missing:
                del old[0][0]
            grace.verify(old, native(True), before, after, staff(), staff())

    def test_normal_head_long_stem_no_slash_and_extra_graph_marks(self):
        root, row = study()
        bar = music.inspect(root)[1]
        for image in (staff(slash=False), staff(stem=55), staff(size=10), None):
            self.assertIsNone(grace.detect(image))
        for change in (row[2:], row + row[-1:], [(*row[0][:6], 20), *row[1:]],
                       [row[0], ("flag", "FLAG_1_DOWN", None, None, 40, 72, 12), *row[2:]],
                       [*row[:-1], ("head", "NOTEHEAD_BLACK", "2", None, 200, 112, 20)]):
            with self.assertRaises(music.Problem):
                grace.candidate(root.find("part")[1], bar, change, staff())

    def test_structural_context_and_other_markings_are_protected(self):
        for tag in ("<grace/>", "<staff>2</staff>", "<notations/>", "<tie/>", "<dot/>", "<voice>2</voice>"):
            root, _ = study()
            root.find("part")[1].find("note").append(ET.fromstring(tag))
            self.assertFalse(music.inspect(root)[1].get("grace_check"))
        for tag in ("<staves>2</staves>", "<key><fifths>1</fifths></key>", "<transpose/>",
                    "<measure-style><slash type='start'/></measure-style>"):
            root, _ = study()
            root.find(".//attributes").append(ET.fromstring(tag))
            self.assertFalse(music.inspect(root)[1].get("grace_check"))

    def test_grace_is_not_enough_without_a_matching_principal_and_all_other_heads(self):
        for missing in (True, False):
            root, row = study(missing=missing)
            bar = music.inspect(root)[1]
            measure = root.find("part")[1]
            root.find("part")[1] = grace.candidate(measure, bar, row, staff())
            updated = music.inspect(root)[1]
            old = native(False)
            if missing:
                del old[0][0]
            for case in ("principal", "extra", "duplicate", "blank", "hollow"):
                wrong = staff()
                pen = ImageDraw.Draw(wrong)
                if case in ("principal", "blank"):
                    pen.rectangle((47, 0, 78 if case == "principal" else 246, 191), 255)
                    for y in range(64, 129, 16):
                        pen.line((47, y, 246, y), 0, 2)
                elif case == "extra":
                    pen.ellipse((213, 87, 234, 103), 0)
                    pen.line((214, 97, 214, 155), 0, 2)
                elif case == "hollow":
                    pen.ellipse((50, 112, 70, 128), 0)
                    pen.ellipse((54, 116, 66, 124), 255)
                else:
                    wrong.paste(staff().crop((14, 0, 46, 192)), (89, 0))
                with self.subTest(case=case, missing=missing):
                    with self.assertRaises(music.Problem):
                        grace.candidate(measure, bar, row, wrong)
                    with self.assertRaises(music.Problem):
                        grace.verify(old, native(True), bar, updated, staff(), wrong)
            measure[-1].find("pitch/step").text = "G"
            row[-1] = row[-2]
            with self.assertRaises(music.Problem):
                grace.candidate(measure, bar, row, staff())

    def test_recheck_and_prior_edits_cannot_insert_a_grace(self):
        root, row = study()
        with tempfile.TemporaryDirectory() as name:
            path = Path(name).resolve()
            (path/"source").mkdir()
            staff().save(path/"source"/"bar0.png")
            staff().save(path/"source"/"bar1.png")
            state = dict(measures=2, initial="r0", best="r0",
                         holds=[dict(index=1, reason="拍数 9/2 / 4", structure=True)])
            with patch.object(recovery, "pages", return_value=[(0, [[], row], [], path, {})]):
                def plan(fresh=True, **changes):
                    return recovery.plan(path, dict(state, **changes), root, lambda: None, new_import=fresh)[0]
                self.assertEqual(list(plan()), [1])
                self.assertFalse(plan(False))
                self.assertFalse(plan(operation="resume"))
                self.assertFalse(plan(operation="recheck"))
                self.assertFalse(plan(history=[{"index": 1, "manual": True}]))
                self.assertFalse(plan(holds=[dict(state["holds"][0], deferred=True)]))
                self.assertFalse(plan(holds=[dict(index=0, scope="score")]))

    def test_readback_requires_exact_notes_grace_type_and_trill(self):
        root, row = study()
        bar = music.inspect(root)[1]
        root.find("part")[1] = grace.candidate(root.find("part")[1], bar, row, staff())
        after = music.inspect(root)[1]
        for name in ("pitch", "durationType", "subtype", "acciaccatura", "dots", "voice"):
            wrong = native(True)
            if name == "acciaccatura":
                wrong[0][0].remove(wrong.find(".//acciaccatura"))
            elif name == "dots":
                ET.SubElement(wrong[0][1], "dots").text = "1"
            elif name == "voice":
                ET.SubElement(wrong, "voice")
            else:
                wrong.find(".//"+name).text = "wrong"
            with self.assertRaises(music.Problem):
                grace.verify(native(False), wrong, bar, after, staff(), staff())
        with self.assertRaises(music.Problem):
            grace.verify(native(False), native(True), bar, after, staff(), staff(slash=False))
