"""Drawn pages only: straight, slanted and hand-like staves. No received score is used."""

import json
import tempfile
import unittest
from fractions import Fraction as Q
from pathlib import Path
from threading import Event
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import adapters, alignment, batches, clear_scan, clear_score, layout, music, pipeline

SPACE = 20


class Page:
    """Heads, stems and signs placed by staff step, E4 on the bottom line being 0."""

    def __init__(self, systems=2, slope=0.0):
        self.image = Image.new("L", (2400, 420 * systems + 200), 255)
        self.pen = ImageDraw.Draw(self.image)
        self.systems, self.slope = systems, slope
        for n in range(systems):
            for k in range(5):
                y = self.top(n) + k * SPACE
                self.pen.line((120, self.at(120, y), 2280, self.at(2280, y)), 0, 3)
            self.sign(n, 150, 2, "clef")

    def top(self, n):
        return 200 + 420 * n

    def at(self, x, y):
        return round(y + self.slope * (x - 1200))

    def y(self, n, step):
        return self.top(n) + 4 * SPACE - step * SPACE / 2

    def bar(self, n, x):
        self.pen.line((x, self.at(x, self.top(n)), x, self.at(x, self.top(n) + 80)), 0, 5)

    def head(self, n, x, step, *, open=False, stem=True):
        y = self.at(x, self.y(n, step))
        for ledger in range(-2, step - 1, -2):
            line = self.at(x, self.y(n, ledger))
            self.pen.line((x - 26, line, x + 26, line), 0, 6)
        for ledger in range(10, step + 1, 2):
            line = self.at(x, self.y(n, ledger))
            self.pen.line((x - 26, line, x + 26, line), 0, 6)
        self.pen.ellipse((x - 14, y - 10, x + 14, y + 10), 0)
        if open:
            self.pen.ellipse((x - 9, y - 5, x + 9, y + 5), 255)
        if stem and step < 4:
            self.pen.line((x + 12, y, x + 12, y - 70), 0, 4)
        elif stem:
            self.pen.line((x - 12, y, x - 12, y + 70), 0, 4)

    def beam(self, n, xs, step):
        y = self.at(xs[0], self.y(n, step)) - 70
        self.pen.rectangle((xs[0] + 10, y - 2, xs[-1] + 14, y + 7), 0)

    def sign(self, n, x, step, kind):
        if kind == "clef":
            y = self.at(x, self.y(n, 2))
            self.pen.line((x, y - 90, x, y + 55), 0, 6)
            self.pen.ellipse((x - 26, y - 24, x + 26, y + 24), outline=0, width=6)
            return
        width, height, glyph = clear_scan.shapes(kind)[0]
        mask = glyph.resize((width, height)).point(lambda v: 255 if v > 110 else 0)
        y = self.at(x, self.y(n, step) if step is not None else self.top(n) + 40)
        self.image.paste(0, (round(x - width / 2), round(y - height / 2)), mask)

    def block(self, n, x, whole):
        y = self.at(x, self.top(n) + (22 if whole else 31))
        self.pen.rectangle((x - 13, y, x + 13, y + 9), 0)

    def repeat(self, n, x):
        y = self.at(x, self.top(n) + 40)
        self.pen.line((x - 34, y + 18, x + 34, y - 18), 0, 8)
        self.pen.ellipse((x - 24, y - 22, x - 14, y - 12), 0)
        self.pen.ellipse((x + 14, y + 12, x + 24, y + 22), 0)

    def save(self, folder):
        path = Path(folder).resolve() / "page.png"
        self.image.save(path)
        return path


def simple(slope=0.0):
    page = Page(slope=slope)
    for n in range(2):
        for x, step in ((400, 2), (500, 1), (600, -2), (700, -4)):
            page.head(n, x, step)
        page.bar(n, 800)
        page.head(n, 900, 3, open=True)
        page.sign(n, 1050, None, "q")
        page.head(n, 1200, 5)
        page.bar(n, 1300)
        page.repeat(n, 1450)
        page.bar(n, 1600)
        for x in (1700, 1780, 1860, 1940):
            page.head(n, x, 1)
        page.beam(n, (1700, 1780), 1)
        page.beam(n, (1860, 1940), 1)
        page.block(n, 2100, whole=False)
        page.bar(n, 2278)
    return page


def read(page):
    with tempfile.TemporaryDirectory() as folder:
        return clear_scan.export(page.save(folder))


def sounds(bar):
    return [
        (e["at"], e["length"], "+".join(n["step"] + str(n["octave"]) for n in e["notes"]) or "r")
        for e in bar["events"]
    ]


class Measured(unittest.TestCase):
    def check(self, data):
        self.assertEqual((data["clef"], data["key"], len(data["bars"])), ("G", 0, 8))
        for first in (0, 4):
            a, b, c, d = data["bars"][first : first + 4]
            self.assertEqual(
                sounds(a), [("0", "1", "G4"), ("1", "1", "F4"), ("2", "1", "C4"), ("3", "1", "A3")]
            )
            self.assertEqual(sounds(b), [("0", "2", "A4"), ("2", "1", "r"), ("3", "1", "C5")])
            self.assertEqual(c["rep"], 1)
            self.assertEqual([t for t, *_ in sounds(d)], ["0", "1/2", "1", "3/2", "2"])
            self.assertTrue(all(x["ok"] for x in (a, b, c, d)))

    def test_heads_ledgers_beams_rests_and_a_repeat_sign(self):
        self.check(read(simple()))

    def test_a_slanted_page_reads_the_same(self):
        self.check(read(simple(slope=0.006)))

    def test_a_missing_beat_is_never_confirmed(self):
        page = Page(1)
        for x, step in ((400, 2), (500, 2), (600, 2)):
            page.head(0, x, step, open=True)
        page.bar(0, 900)
        for x in (1000, 1100, 1200, 1300):
            page.head(0, x, 0)
        page.bar(0, 1500)
        for x in (1600, 1700, 1800, 1900):
            page.head(0, x, 0)
        page.bar(0, 2278)
        first, *others = read(page)["bars"]
        self.assertFalse(first["ok"])
        self.assertEqual([b["ok"] for b in others], [True, True])

    def test_accidentals_belong_to_the_nearest_head(self):
        page = Page(1)
        for x in (450, 600, 750, 900):
            page.head(0, x, 5)
        page.sign(0, 410, 5, "sharp")
        page.sign(0, 860, 5, "natural")
        page.bar(0, 1100)
        page.head(0, 1250, 5, open=True)
        page.head(0, 1500, 5, open=True)
        page.bar(0, 2278)
        first, second = read(page)["bars"]
        self.assertEqual([e["notes"][0]["alter"] for e in first["events"]], [1, 1, 1, 0])
        self.assertEqual([e["notes"][0]["alter"] for e in second["events"]], [0, 0])

    def test_blank_or_dense_pictures_give_no_score(self):
        self.assertFalse(clear_score.readable([read(Page(1))]))
        self.assertFalse(clear_score.readable([None]))


def reading():
    return [json.loads(json.dumps(read(simple())))]


def recognized(change=None):
    """The same music as another program would write it, with a dynamic of its own."""
    root = clear_score.combine(reading(), None)["root"]
    part = root.find("part")
    mark = ET.fromstring(
        "<direction><direction-type><dynamics><f/></dynamics></direction-type></direction>"
    )
    part[0].insert(1, mark)
    if change:
        change(part)
    return root


class Combined(unittest.TestCase):
    def test_the_score_is_complete_and_repeats_are_written_out(self):
        result = clear_score.combine(reading(), None)
        bars = music.inspect(result["root"])
        self.assertEqual(len(bars), 8)
        self.assertFalse(any(b["issues"] for b in bars))
        self.assertEqual(result["checked"], list(range(1, 9)))
        part = result["root"].find("part")
        self.assertEqual(part[2].findtext(".//measure-repeat"), "1")
        self.assertEqual(
            [n.findtext("pitch/step") for n in part[2].iter("note")],
            [n.findtext("pitch/step") for n in part[1].iter("note")],
        )
        self.assertEqual([c["page"] for c in result["coords"]], [1] * 8)

    def test_agreement_keeps_dynamics_and_a_different_pitch_is_named(self):
        def sharpen(part):
            pitch = part[1].find("note/pitch")
            ET.SubElement(pitch, "alter").text = "1"
            pitch[:] = [pitch.find("step"), pitch.find("alter"), pitch.find("octave")]

        result = clear_score.combine(reading(), recognized(sharpen))
        self.assertIsNotNone(result["root"].find("part")[0].find(".//dynamics/f"))
        self.assertEqual([(h["index"], h["reason"]) for h in result["holds"]], [(1, clear_score.MISMATCH)])
        self.assertNotIn(2, result["checked"])

    def test_a_doubtful_bar_uses_the_full_one_but_stays_held(self):
        data = reading()
        bar = data[0]["bars"][0]
        bar.update(ok=False, how="sum", events=bar["events"][:2])
        result = clear_score.combine(data, recognized())
        self.assertEqual(len(result["root"].find("part")[0].findall("note")), 4)
        self.assertEqual([h["index"] for h in result["holds"]], [0])

    def test_values_that_do_not_fit_keep_every_pitch(self):
        data = reading()
        bar = data[0]["bars"][0]
        for e in bar["events"]:
            e["length"] = "2"
        bar.update(ok=False, how="sum")
        result = clear_score.combine(data, None)
        first = result["root"].find("part")[0]
        self.assertEqual([p.text for p in first.iter("step")], ["G", "F", "C", "A"])
        self.assertFalse(music.inspect(result["root"])[0]["issues"])
        self.assertEqual([h["index"] for h in result["holds"]], [0])

    def test_several_staves_are_left_to_the_ordinary_route(self):
        root = recognized()
        ET.SubElement(root.find("part/measure/attributes"), "staves").text = "2"
        self.assertIsNone(clear_score.combine(reading(), root))
        self.assertEqual(clear_score.confirmed(reading(), root), set())

    def test_confirmed_bars_need_equal_onsets_and_pitches(self):
        def late(part):
            part[0].findall("note")[0].find("duration").text = str(clear_score.DIVISIONS // 2)

        root = recognized()
        self.assertEqual(clear_score.confirmed(reading(), root), set(range(8)))
        self.assertNotIn(0, clear_score.confirmed(reading(), recognized(late)))

    def test_neighbouring_rests_may_be_drawn_as_one(self):
        def staff(marks):
            root = ET.Element("museScore")
            lane = ET.SubElement(ET.SubElement(root, "Score"), "Staff")
            for silent, shown in marks:
                m = ET.SubElement(lane, "Measure")
                if silent:
                    ET.SubElement(ET.SubElement(m, "Rest"), "durationType").text = "measure"
                else:
                    ET.SubElement(m, "Note")
                if shown:
                    ET.SubElement(ET.SubElement(lane, "Measure"), "multiMeasureRest").text = str(shown)
            return root

        merged = [(True, 5)] + [(True, None)] * 4 + [(False, None)]
        self.assertEqual(len(layout.project(staff(merged), {"0": 2, "1": 3}, 3).find("Score/Staff")), 3)
        broken = [(True, 5)] + [(True, None)] * 3 + [(False, None)] * 2
        with self.assertRaises(music.Problem):
            layout.project(staff(broken), {"0": 2, "1": 3}, 3)


class Route(unittest.TestCase):
    def job(self, folder, scan=True, style=0.6):
        folder = Path(folder).resolve() / "1"
        folder.mkdir()
        page = simple().save(folder)
        page.rename(folder / "input")
        data = reading()
        data[0]["style"] = style
        state = dict(
            kind="png", pages="", choices={}, fingerprint="f", holds=[], checked=[], skipped=[], page=[], calls=0
        )
        job = pipeline.Pipeline(None, folder, state, state.update, Event(), None)

        def picture(place, *args):
            Image.open(folder / "input").save(place / "p0.png")
            return [{"page": 1, "original": [2400, 1040], "pixels": [2400, 1040], "scanned": scan}]

        def draw(root):
            (folder / "r0").mkdir(exist_ok=True)
            (folder / "r0/score.musicxml").write_bytes(ET.tostring(root))
            return "r0", []

        return job, state, (
            patch.object(adapters, "decode", side_effect=picture),
            patch.object(clear_score, "read_pages", return_value=data),
            patch.object(job, "draw", side_effect=draw),
        )

    def test_a_copied_part_skips_audiveris_and_leaves_positions(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder)
            with patches[0], patches[1], patches[2], patch.object(batches, "prepare") as prepare:
                job._prepare()
            prepare.assert_not_called()
            self.assertEqual((state["checked"], state["unchecked"], state["holds"]), (list(range(1, 9)), 0, []))
            self.assertFalse((job.folder / "scan").exists())
            found = alignment.build(job.folder, state)["intervals"]
            self.assertEqual({p["method"] for p in found[0]["points"]}, {"omr"})
            self.assertEqual(len(found), 8)

    def test_print_is_compared_and_a_failed_audiveris_does_not_stop_the_job(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder, style=0.3)
            failure = music.Problem("Audiveris")
            with patches[0], patches[1], patches[2], patch.object(batches, "prepare", side_effect=failure) as prepare:
                job._prepare()
            self.assertFalse(prepare.call_args.kwargs["repair"])
            self.assertEqual(state["measures"], 8)

    def test_unreadable_scans_keep_the_reason_of_the_ordinary_route(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder)
            with (
                patches[0],
                patch.object(clear_score, "read_pages", return_value=[None]),
                patch.object(batches, "prepare", side_effect=music.Problem("空")),
                self.assertRaisesRegex(music.Problem, "空"),
            ):
                job._prepare()

    def test_cancelling_stops_the_reader(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder)
            job.cancelled.set()
            with patches[0], patches[1], patches[2], self.assertRaises(music.Problem):
                job._prepare()

    def test_values_have_printed_spellings(self):
        event = dict(length=Q(2, 3), base=Q(1))
        self.assertEqual(clear_score.spelling(event, Q(4), 6), ("quarter", 0, (3, 2)))
        self.assertEqual(clear_score.spelling(dict(length=Q(2, 7), base=Q(1, 4)), Q(4), 14), ("16th", 0, (14, 16)))


if __name__ == "__main__":
    unittest.main()
