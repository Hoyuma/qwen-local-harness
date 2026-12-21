"""Offline round trips for visible intervals, native silent bars and printed systems."""

import copy
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont

from qwen_local_harness.scores import (
    adapters,
    assessment,
    pipeline,
    batches,
    directed,
    layout,
    music,
    paper,
    raster,
    recognition,
    recovery,
)


def hbar():
    image = Image.new("L", (220, 192), 255)
    draw = ImageDraw.Draw(image)
    for y in range(64, 129, 16):
        draw.line((0, y, 219, y), fill=0, width=2)
    draw.rectangle((24, 92, 196, 99), fill=0)
    for x in (24, 196):
        draw.line((x, 80, x, 112), fill=0, width=2)
    draw.line([(101, 32), (105, 27), (114, 27), (119, 32), (118, 37), (101, 55), (119, 55)], fill=0, width=6)
    return image


def rests():
    r = ET.fromstring("""<score-partwise><part id="P"><measure number="1"><attributes><divisions>4</divisions>
    <time><beats>3</beats><beat-type>4</beat-type></time>
    <measure-style><multiple-rest>1</multiple-rest></measure-style></attributes>
    <note print-object="no"><rest measure="yes"/><duration>12</duration></note></measure></part></score-partwise>""")
    part = r.find("part")
    for i in range(2, 5):
        m = ET.SubElement(part, "measure", number=str(i))
        m.append(copy.deepcopy(part[0].find("note")))
    return r


def boxes():
    return [
        {"page": p, "box": [x, y, x + 220, y + 192]}
        for p, x, y in [(1, 0, 100), (1, 220, 102), (1, 0, 420), (2, 0, 50)]
    ]


class LayoutTests(unittest.TestCase):
    def test_interval_assessment_uses_final_xml_without_geometry(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target = folder / "r1"
        target.mkdir()
        root = rests()
        root.find("part")[1].set("number", "29a")
        original = copy.deepcopy(root)
        plan, _ = layout.prepare(root, boxes(), lambda i: hbar() if not i else None, lambda *_: None)
        self.assertEqual(root.find("part")[1].get("number"), "29a")
        pipeline.write_json(target / "layout.json", plan)
        (target / "intervals.musicxml").write_bytes(ET.tostring(root))
        (target / "score.musicxml").write_bytes(ET.tostring(layout.expand(root, plan["rests"])))
        holds = [{"index": i % 3, "reason": f"理由{i}"} for i in range(42)]
        holds += [{"index": 0, "scope": "score", "reason": "全体"},
                  {"index": 1, "reason": "理由0", "retry": True}]
        state = dict(best="r1", measures=4, mapped=True, checked=[1, 3], unchecked=2, holds=holds)
        report = assessment.build(folder, state)
        self.assertEqual(report["intervals"], [
            [0, 2, "checked"], [2, 1, "failed"], [3, 1, "checked"], [4, 1, "pending"],
        ])
        self.assertEqual(len(report["findings"]), 44)
        self.assertEqual(report["findings"][-3:], [[2, 41], [None, 42], [1, 0]])
        self.assertIsNone(report["uncertainFrom"])
        state["mapped"] = False
        other = assessment.build(folder, state)
        self.assertEqual(other["intervals"], report["intervals"])
        self.assertEqual(other["uncertainFrom"], 0)
        (target / "score.musicxml").write_bytes(ET.tostring(original))
        with self.assertRaises(music.Problem):
            assessment.build(folder, state)
        (target / "intervals.musicxml").unlink()
        with self.assertRaises(music.Problem):
            assessment.build(folder, state)
        # A rollback must not reuse the rejected expansion or infer a missing printed count.
        (folder / "r0").mkdir()
        (folder / "r0/score.musicxml").write_bytes(ET.tostring(original))
        state.update(best="r0", layout=plan, mapped=True, checked=[], unchecked=4, holds=[])
        report = assessment.build(folder, state)
        self.assertEqual(report["intervals"], [[i, 1, "pending"] for i in range(4)])
        self.assertEqual(report["uncertainFrom"], 0)

    def test_full_duration_silent_bar_without_measure_flag(self):
        root = rests()
        rest = root.find("part")[1].find("note/rest")
        del rest.attrib["measure"]
        plan, _ = layout.prepare(root, boxes(), lambda i: hbar() if i == 1 else None, lambda *_: 2)
        self.assertEqual(rest.get("measure"), "yes")
        self.assertEqual(layout.spans(4, plan["rests"])[2], (3, 1))

    def test_conflicting_digit_readers_do_not_shift_later_measures(self):
        root = rests()
        with patch.object(layout, "numeral", return_value=3), patch.object(layout, "digit", return_value=2):
            plan, issues = layout.prepare(root, boxes(), lambda i: hbar() if not i else None, lambda *_: 3)
        self.assertEqual(plan["rests"], {})
        self.assertTrue(issues[0]["layout"])

    def test_printed_counts_cross_staff_and_advance_xml_indices(self):
        def printed(count):
            image = hbar()
            draw = ImageDraw.Draw(image)
            draw.rectangle((0, 0, 219, 60), fill=255)
            draw.text((110, 76), str(count), fill=0, anchor="ms", font=ImageFont.load_default(size=38))
            return image

        root = rests()
        images = [printed(n) for n in (2, 4, 8, 12)]
        info, issues = layout.prepare(root, boxes(), images.__getitem__, Mock(return_value=None))
        self.assertEqual(issues, [])
        self.assertEqual(info["rests"], {"0": 2, "1": 4, "2": 8, "3": 12})
        self.assertEqual([m.get("number") for m in root.find("part")], ["1", "3", "7", "15"])
        self.assertEqual(info["total"], 26)

    def test_unreadable_h_bar_requires_confirmation_even_without_xml_mark(self):
        root = rests()
        image = hbar()
        ImageDraw.Draw(image).rectangle((0, 0, 219, 60), fill=255)
        info, issues = layout.prepare(root, boxes(), lambda i: image if i == 1 else hbar(), lambda *_: 2)
        self.assertEqual([issue["index"] for issue in issues], [1])
        self.assertNotIn("1", info["rests"])

    def test_reversed_cross_voice_tuplet_fallback_retains_notes_and_full_rewind(self):
        root = rests()
        part = root.find("part")
        m = part[1]
        m.clear()
        m.set("number", "2")
        part[0].find("attributes/divisions").text = "3"
        for i, side in enumerate(("stop", "start"), 1):
            note = ET.SubElement(m, "note")
            pitch = ET.SubElement(note, "pitch")
            ET.SubElement(pitch, "step").text = "C" if i == 1 else "F"
            ET.SubElement(pitch, "octave").text = "4"
            ET.SubElement(note, "duration").text = "2"
            ET.SubElement(note, "voice").text = str(i)
            ET.SubElement(note, "type").text = "quarter"
            ratio = ET.SubElement(note, "time-modification")
            ET.SubElement(ratio, "actual-notes").text = "3"
            ET.SubElement(ratio, "normal-notes").text = "2"
            ET.SubElement(ET.SubElement(note, "notations"), "tuplet", type=side)
            if i == 1:
                ET.SubElement(ET.SubElement(m, "backup"), "duration").text = "2"
        restored = recovery.disconnected_tuplets(root)[1]
        self.assertEqual([music.pitch(n) for n in restored.findall("note")], ["C4", "F4"])
        self.assertEqual(restored.findtext("backup/duration"), "3")
        self.assertIsNone(restored.find(".//tuplet"))
        self.assertEqual(m.findtext("backup/duration"), "2")
        m.find("backup/duration").text = "1"
        self.assertFalse(recovery.disconnected_tuplets(root))
        m.find("backup/duration").text = "2"
        m.find("note[2]/voice").text = "1"
        self.assertFalse(recovery.disconnected_tuplets(root))

    def test_two_rests_followed_by_single_and_page_break(self):
        root = rests()
        part = root.find("part")
        part[1].insert(0, ET.Element("print", {"new-system": "yes"}))
        part[1].append(ET.Element("barline", location="right"))
        im = hbar()
        read = Mock(return_value=2)
        plan, issues = layout.prepare(root, boxes(), lambda i: im if i < 2 else None, read)
        self.assertEqual(issues, [])
        read.assert_not_called()
        self.assertEqual(plan, {"rows": [2, 1, 1], "rests": {"0": 2, "1": 2}, "total": 6})
        self.assertNotIn("new-system", part[1].find("print").attrib)
        self.assertEqual(part[2].find("print").get("new-system"), "yes")
        self.assertEqual(part[3].find("print").get("new-page"), "yes")
        expanded = layout.expand(root, plan["rests"])
        bars = music.inspect(expanded)
        self.assertEqual([b["number"] for b in bars], list("123456"))
        self.assertTrue(all(b["end"] == "3" for b in bars))
        self.assertIsNone(expanded.find("part")[2].find("barline"))
        self.assertIsNotNone(expanded.find("part")[3].find("barline"))
        self.assertEqual(len(part), 4)
        self.assertEqual(directed.plan("2〜5小節を照合", music.inspect(root))["end"], 3)
        self.assertEqual(directed.plan("2小節の指示を確認", music.inspect(root))["start"], 1)
        self.assertEqual(directed.plan("通し2小節を確認", music.inspect(root))["start"], 2)

    def test_missing_cap_conflict_and_mixed_notes_do_not_extend(self):
        image = hbar()
        self.assertIsNotNone(layout.rest_number(image))
        image.paste(255, (188, 75, 201, 115))
        self.assertIsNone(layout.rest_number(image))
        root = rests()
        root.find(".//multiple-rest").text = "7"
        root.find("part")[1].append(
            ET.fromstring(
                "<note><pitch><step>F</step><octave>4</octave></pitch><duration>4</duration></note>"
            )
        )
        plan, issues = layout.prepare(root, boxes(), lambda i: hbar() if i < 2 else None, lambda *_: 2)
        self.assertFalse(plan["rests"])
        self.assertEqual(issues[0]["index"], 0)

    def test_narrow_empty_interval_requires_a_stem_not_a_barline(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (folder / "source").mkdir()
        page = Image.new("L", (440, 192), 255)
        draw = ImageDraw.Draw(page)
        draw.rectangle((141, 73, 143, 126), fill=0)
        draw.rectangle((122, 121, 140, 125), fill=0)
        draw.line((216, 64, 216, 128), fill=0, width=2)
        path = folder / "p0.png"
        hbar().save(folder / "source/bar2.png")
        for full in (False, True):
            if full:
                draw.rectangle((141, 64, 143, 75), fill=0)
            page.save(path)
            root = rests()
            part = root.find("part")
            part[0].find("note/rest").tag = "pitch"
            part[1].clear()
            part.remove(part[3])
            coords = [{"page": 1, "box": [a, 0, b, 192]} for a, b in [(0, 142), (142, 218), (218, 438)]]
            recognition.join_stems(folder, root, coords, [path], [], lambda: None)
            self.assertEqual(len(part), 3 if full else 2)
            self.assertEqual(len(coords), len(part))

    def test_native_projection_rejects_missing_or_sounding_continuation(self):
        native = ET.fromstring("""<museScore><Score><Staff><Measure><Rest><durationType>measure</durationType></Rest></Measure>
        <Measure><multiMeasureRest>2</multiMeasureRest></Measure>
        <Measure><Rest><durationType>measure</durationType></Rest></Measure>
        <Measure><Note><pitch>62</pitch></Note></Measure></Staff></Score></museScore>""")
        projected = layout.project(copy.deepcopy(native), {"0": 2}, 2)
        self.assertEqual(projected.find("Score/Staff")[1].findtext(".//pitch"), "62")
        with self.assertRaises(music.Problem):
            layout.project(native, {"0": 3}, 2)
        ET.SubElement(native.find("Score/Staff")[2], "Note")
        with self.assertRaises(music.Problem):
            layout.project(native, {"0": 2}, 2)

    def test_dense_system_is_scaled_only_after_position_mismatch(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        with zipfile.ZipFile(folder / "score.mscz", "w") as archive:
            archive.writestr("score_style.mss", b"<Style><spatium>2</spatium></Style>")
            archive.writestr("score.mscx", b"unchanged")

        def render():
            with zipfile.ZipFile(folder / "score.mscz") as archive:
                self.assertEqual(archive.read("score.mscx"), b"unchanged")
                y = 10 if b">2<" in archive.read("score_style.mss") else 1
            (folder / "print.mpos").write_text(
                f'<score><elements><element page="0" y="1"/><element page="0" y="{y}"/></elements></score>'
            )
            return True

        self.assertTrue(layout.fit(folder, {"rows": [2], "rests": {}}, render))
        self.assertEqual(layout.rows(folder / "print.mpos"), [2])


class PaperTests(unittest.TestCase):
    def test_cancelled_page_and_one_real_staff(self):
        im = Image.new("L", (1400, 1960), 255)
        draw = ImageDraw.Draw(im)
        for y in range(130, 1840, 180):
            for k in range(5):
                draw.line((70, y + 12 * k, 1340, y + 12 * k), fill=0, width=2)
        draw.line((70, 1795, 1200, 210), fill=0, width=2)
        self.assertTrue(paper.inspect(im)[0])
        draw.ellipse((92, 855, 115, 887), fill=0)
        draw.rectangle((250, 864, 266, 871), fill=0)
        self.assertFalse(paper.inspect(im)[0])
        self.assertEqual(raster.pdf_scale(600, 850), 4)
        self.assertLessEqual(raster.pdf_scale(5000, 7200) * 7200, 5600)
        with self.assertRaises(ValueError):
            raster.pdf_scale(500, 15000)

    def test_omitted_pages_do_not_shift_the_music_or_retry(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        state = {"kind": "pdf", "pages": "", "fingerprint": "test", "choices": {}}

        def decode(folder, kind, *args):
            if kind == "plan":
                return [1, 2, 3, 4]
            for i in range(4):
                Image.new("L", (200, 200), i + 10).save(folder / f"p{i}.png")
            return [{"page": i} for i in range(1, 5)]

        def recognize(folder, pages, *args):
            self.assertEqual([p["page"] for p in pages], [2, 4])
            self.assertEqual(
                [adapters.load(folder / f"p{i}.png").getpixel((0, 0)) for i in range(2)], [11, 13]
            )
            r = rests()
            r.find("part")[2].insert(0, ET.Element("print", {"new-page": "yes"}))
            return ET.tostring(r)

        def mapped(images, dest, check):
            dest.mkdir()
            for i in range(4):
                Image.new("L", (150, 192), 255).save(dest / f"bar{i}.png")
            return [{"page": i // 2 + 1, "box": [0, 10, 200, 202]} for i in range(4)]

        with (
            patch.object(adapters, "decode", decode),
            patch.object(adapters, "recognize", side_effect=recognize) as calls,
            patch.object(paper, "inspect", side_effect=[(True, []), (False, [])] * 2),
            patch.object(batches.compare, "map_pages", mapped),
        ):
            for n in (1, 2):
                folder = parent / str(n)
                folder.mkdir()
                _, coords, _, _, aligned = batches.prepare(folder, state, lambda: None, state.update)
                self.assertTrue(aligned)
                self.assertEqual(state["skipped"], [1, 3])
                self.assertEqual(state["completed_pages"], 4)
                self.assertEqual([c["page"] for c in coords], [2, 2, 4, 4])
            self.assertEqual(calls.call_count, 1)
