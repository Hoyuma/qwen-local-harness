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

from qwen_local_harness.scores import (
    adapters,
    alignment,
    batches,
    clear_scan,
    clear_score,
    layout,
    music,
    pipeline,
)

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

    def test_a_staff_with_another_signature_is_not_confirmed(self):
        page = Page(3)
        for n in range(3):
            if n == 2:
                for x, step in ((195, 8), (225, 5)):
                    page.sign(n, x, step, "sharp")
            for start in (400, 900, 1400):
                for k in range(4):
                    page.head(n, start + 100 * k, 5)
                page.bar(n, start + 420)
            page.bar(n, 2278)
        data = read(page)
        self.assertEqual(data["key"], 0)
        rows = [b for b in data["bars"] if b["events"]]
        self.assertEqual({b["ok"] for b in rows if b["staff"] < 2}, {True})
        self.assertEqual({b["ok"] for b in rows if b["staff"] == 2}, {False})

    def test_a_clef_that_cannot_be_named_is_not_taken_for_a_treble_clef(self):
        page = Page(2)
        for n in range(2):
            page.pen.rectangle((118, page.top(n) - 100, 190, page.top(n) + 180), 255)
            for k in range(5):
                y = page.top(n) + k * SPACE
                page.pen.line((112, y, 200, y), 0, 3)
            page.pen.rectangle((135, page.top(n), 147, page.top(n) + 80), 0)
            page.pen.rectangle((155, page.top(n), 159, page.top(n) + 80), 0)
            for k in range(8):
                page.head(n, 400 + 150 * k, 5)
                if k in (3, 7):
                    page.bar(n, 480 + 150 * k)
        self.assertFalse(any(b["ok"] for b in read(page)["bars"] if b["events"]))

    def test_small_staves_are_not_a_cover(self):
        page = Page(2)
        small = page.image.resize((page.image.width // 3, page.image.height // 3))
        page.image.paste(255, (0, 0, *page.image.size))
        page.image.paste(small, (100, 100))
        whole = page.image.crop((100, 100, 100 + small.width, 100 + small.height))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "page.png"
            whole.save(path)
            with self.assertRaises(SystemExit):
                clear_scan.export(path)
            Image.new("L", (1200, 1600), 255).save(path)
            self.assertEqual(clear_scan.export(path)["bars"], [])

    def test_two_dots_beside_a_barline_are_a_repeat(self):
        page = Page(1)
        for start in (400, 1100, 1700):
            for k in range(4):
                page.head(0, start + 100 * k, 5)
        page.bar(0, 900)
        page.bar(0, 1600)
        page.bar(0, 2278)
        for y in (-10, 10):
            page.pen.ellipse((1574, 240 + y - 4, 1582, 240 + y + 4), 0)
        self.assertEqual([b["lines"] for b in read(page)["bars"]], [[], ["backward"], []])

    def test_blank_or_dense_pictures_give_no_score(self):
        self.assertFalse(clear_score.readable([read(Page(1))]))
        self.assertFalse(clear_score.readable([None]))


class Print(Page):
    """The same page with engraved signs instead of drawn ones."""

    def __init__(self, systems=1):
        super().__init__(systems)
        for n in range(systems):
            self.pen.rectangle((122, self.top(n) - 100, 200, self.top(n) + 150), 255)
            for k in range(5):
                self.pen.line((120, self.top(n) + 20 * k, 2280, self.top(n) + 20 * k), 0, 3)

    def glyph(self, n, x, name, step):
        im, dx, dy = clear_scan.engraved()[name]
        self.image.paste(0, (x + dx, round(self.y(n, step)) + dy), im)

    def note(self, n, x, step, *, open=False, flag=False):
        for ledger in (*range(-2, step - 1, -2), *range(10, step + 1, 2)):
            self.pen.line((x - 20, self.y(n, ledger), x + 20, self.y(n, ledger)), 0, 4)
        self.glyph(n, x - 12, "halfHead" if open else "blackHead", step)
        y = self.y(n, step)
        if step < 4:
            self.pen.line((x + 11, y - 4, x + 11, y - 72), 0, 3)
        else:
            self.pen.line((x - 11, y + 4, x - 11, y + 72), 0, 3)


def bass(n_flats=2, digits=("t4", "t4")):
    page = Print()
    page.glyph(0, 135, "fClef", 6)
    for k in range(n_flats):
        page.glyph(0, 200 + 22 * k, "flat", clear_scan.FLATS[k] - 2)
    page.glyph(0, 270, digits[0], 6)
    page.glyph(0, 270, digits[1], 2)
    return page


class Printed(unittest.TestCase):
    def test_clef_key_and_metre_come_from_the_staff_itself(self):
        page = bass()
        for x, step in ((400, 6), (500, 5), (600, 4), (700, 2)):
            page.note(0, x, step)
        page.bar(0, 800)
        page.note(0, 900, 6, open=True)
        page.glyph(0, 1050, "restQ", 4)
        page.note(0, 1200, 2)
        page.bar(0, 1300)
        data = read(page)
        self.assertTrue(data["engraved"])
        self.assertEqual({(b["clef"], b["key"]) for b in data["bars"]}, {("F", -2)})
        self.assertEqual(data["bars"][0]["digits"], (4, 4))
        self.assertTrue(all(b["ok"] for b in data["bars"][:2]))
        self.assertEqual(
            sounds(data["bars"][0]), [("0", "1", "F3"), ("1", "1", "E3"), ("2", "1", "D3"), ("3", "1", "B2")]
        )
        self.assertEqual(data["bars"][0]["events"][3]["notes"][0]["alter"], -1)
        self.assertEqual(sounds(data["bars"][1]), [("0", "2", "F3"), ("2", "1", "r"), ("3", "1", "B2")])

    def test_a_key_may_change_after_a_double_barline(self):
        page = bass()
        for x, step in ((400, 6), (500, 5), (600, 4), (700, 2)):
            page.note(0, x, step)
        page.bar(0, 800)
        page.bar(0, 815)
        for k in range(3):
            page.glyph(0, 830 + 22 * k, "flat", clear_scan.FLATS[k] - 2)
        for x in (1000, 1100, 1200, 1300):
            page.note(0, x, 8)
        page.bar(0, 1400)
        data = read(page)
        self.assertEqual([b["key"] for b in data["bars"][:2]], [-2, -3])
        self.assertEqual([n["alter"] for e in data["bars"][1]["events"] for n in e["notes"]], [-1] * 4)

    def test_flats_of_the_first_notes_are_no_new_key(self):
        page = bass()
        for x, step in ((400, 6), (500, 5), (600, 4), (700, 2)):
            page.note(0, x, step)
        page.bar(0, 800)
        for x, step in ((880, 2), (1000, 5), (1100, 5), (1200, 5)):
            page.note(0, x, step)
        page.glyph(0, 840, "flat", 2)
        page.bar(0, 1300)
        self.assertEqual([b["key"] for b in read(page)["bars"][:2]], [-2, -2])

    def test_compound_time_is_read_and_a_stem_is_no_barline(self):
        page = bass(1, ("t9", "t8"))
        for x in (400, 550, 700):
            page.note(0, x, 7)
            # this stem reaches from the top line to the bottom one
            page.pen.line((x - 11, page.y(0, 8), x - 11, page.y(0, 0)), 0, 3)
            page.pen.ellipse((x + 18, page.y(0, 7) - 5, x + 28, page.y(0, 7) + 5), 0)
        page.bar(0, 850)
        data = read(page)
        self.assertEqual((len(data["bars"]), data["bars"][0]["metre"]), (1, "9/2"))
        self.assertEqual([e["length"] for e in data["bars"][0]["events"]], ["3/2"] * 3)

    def test_a_missing_accidental_is_not_confirmed_away(self):
        page = bass()
        for x, step in ((400, 6), (500, 5), (600, 4), (700, 2)):
            page.note(0, x, step)
        page.glyph(0, 465, "sharp", 5)
        page.bar(0, 800)
        note = read(page)["bars"][0]["events"][1]["notes"][0]
        self.assertEqual((note["step"], note["alter"], note["sign"]), ("E", 1, True))

    def test_a_long_rest_of_four_bars_drawn_as_a_block(self):
        page = bass()
        page.pen.rectangle((594, page.y(0, 6), 606, page.y(0, 2)), 0)
        page.glyph(0, 585, "t4", 12)
        page.bar(0, 850)
        for x in (950, 1050, 1150, 1250):
            page.note(0, x, 6)
        page.bar(0, 1350)
        self.assertEqual([b["rests"] for b in read(page)["bars"][:5]], [4, 4, 4, 4, 0])


def reading():
    return [json.loads(json.dumps(read(simple())))]


LINE = (
    [("G", 4, 4), ("F", 4, 4), ("C", 4, 4), ("A", 3, 4)],
    [("A", 4, 8), (None, 0, 4), ("C", 5, 4)],
    [("A", 4, 8), (None, 0, 4), ("C", 5, 4)],
    [("F", 4, 2), ("F", 4, 2), ("F", 4, 2), ("F", 4, 2), (None, 0, 8)],
)


def recognized(change=None, time="4/4"):
    """The same music written independently of the reader, with a dynamic of its own."""
    beats, unit = time.split("/")
    bars = []
    for i, bar in enumerate(LINE * 2):
        head = "<attributes><divisions>4</divisions></attributes>"
        if not i:
            head = (
                "<attributes><divisions>4</divisions><key><fifths>0</fifths></key>"
                f"<time><beats>{beats}</beats><beat-type>{unit}</beat-type></time>"
                "<clef><sign>G</sign><line>2</line></clef></attributes>"
                "<direction><direction-type><dynamics><f/></dynamics></direction-type></direction>"
            )
        notes = "".join(
            "<note>"
            + (f"<pitch><step>{step}</step><octave>{octave}</octave></pitch>" if step else "<rest/>")
            + f"<duration>{length}</duration></note>"
            for step, octave, length in bar
        )
        bars.append(f'<measure number="{i + 1}">{head}{notes}</measure>')
    root = ET.fromstring(
        '<score-partwise><part-list><score-part id="P1"><part-name/></score-part></part-list>'
        '<part id="P1">' + "".join(bars) + "</part></score-partwise>"
    )
    if change:
        change(root.find("part"))
    return root


def doubts(result):
    return {(h["index"], h["reason"]) for h in result["holds"]}


class Combined(unittest.TestCase):
    def test_the_score_is_complete_and_repeats_are_written_out(self):
        result = clear_score.combine(reading(), None)
        bars = music.inspect(result["root"])
        self.assertEqual(len(bars), 8)
        self.assertFalse(any(b["issues"] for b in bars))
        # No time signature is drawn on this page, and nothing else confirms it.
        self.assertEqual(doubts(result), {(0, clear_score.METRE)})
        self.assertEqual(result["checked"], list(range(2, 9)))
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
        # The repeat sign that copies the doubtful bar shares its doubt.
        self.assertEqual(doubts(result), {(1, clear_score.MISMATCH), (2, clear_score.COPIED)})
        self.assertEqual(result["checked"], [1, 4, 5, 6, 7, 8])

    def test_completely_different_readings_are_never_confirmed(self):
        def move(part):
            for step in part[0].iter("step"):
                step.text = "E"

        def silence(part):
            for note in part[3].findall("note")[1:]:
                part[3].remove(note)
            part[3].find("note/duration").text = "16"

        self.assertIn((0, clear_score.MISMATCH), doubts(clear_score.combine(reading(), recognized(move))))
        self.assertIn((3, clear_score.MISMATCH), doubts(clear_score.combine(reading(), recognized(silence))))
        data = reading()
        data[0]["bars"][4].update(how="rest", ok=True)
        self.assertIn((4, clear_score.MISMATCH), doubts(clear_score.combine(data, recognized())))

    def test_the_printed_metre_is_kept(self):
        result = clear_score.combine(reading(), recognized(time="2/2"))
        time = result["root"].find(".//time")
        self.assertEqual((time.findtext("beats"), time.findtext("beat-type")), ("2", "2"))
        self.assertEqual(result["holds"], [])
        data = reading()
        data[0]["bars"][0]["digits"] = [2, 2]
        result = clear_score.combine(data, None)
        self.assertEqual(result["root"].findtext(".//time/beats"), "2")
        self.assertEqual(result["holds"], [])

    def test_a_metre_of_equal_length_still_changes(self):
        data = reading()
        data[0]["bars"][0]["digits"] = [4, 4]
        data[0]["bars"][4]["digits"] = [2, 2]
        result = clear_score.combine(data, None)
        times = [(t.findtext("beats"), t.findtext("beat-type")) for t in result["root"].iter("time")]
        self.assertEqual(times, [("4", "4"), ("2", "2")])
        self.assertEqual(result["holds"], [])

    def test_bars_that_only_the_other_reading_has_are_reported(self):
        def longer(part):
            for k, step in enumerate("DEG"):
                extra = ET.fromstring(
                    f'<measure number="{90 + k}"><attributes><divisions>4</divisions></attributes>'
                    + f"<note><pitch><step>{step}</step><octave>6</octave></pitch><duration>8</duration></note>"
                    * 2
                    + "</measure>"
                )
                part.insert(4 + k, extra)

        found = doubts(clear_score.combine(reading(), recognized(longer)))
        self.assertEqual(found, {(3, clear_score.MISSING), (4, clear_score.MISSING)})
        data = reading()
        data[0]["bars"][4].update(rests=2, how="multi", events=[])
        self.assertIn((4, clear_score.MISMATCH), doubts(clear_score.combine(data, recognized())))

    def test_another_clef_on_the_next_page_is_held(self):
        data = reading() + reading()
        for bar in data[1]["bars"]:
            bar["clef"] = "F"
        self.assertIn((8, clear_score.CLEF), doubts(clear_score.combine(data, None)))

    def test_print_with_few_certain_bars_still_gives_a_score_to_check(self):
        data = reading()
        for bar in data[0]["bars"][2:]:
            bar["ok"] = False
        self.assertIsNone(clear_score.combine(data, None))
        data[0]["engraved"] = True
        result = clear_score.combine(data, None)
        self.assertEqual(len(result["coords"]), 8)
        self.assertLessEqual(set(result["checked"]), {1, 2, 3})  # the third repeats the second

    def test_a_metre_that_print_does_not_announce_settles_no_bar(self):
        data = reading()
        data[0]["engraved"] = True
        for bar in data[0]["bars"][4:]:
            bar["metre"], bar["events"] = "2", [dict(e) for e in bar["events"] if Q(e["at"]) < 2]
        held = {i for i, reason in doubts(clear_score.combine(data, None)) if reason == clear_score.METRE}
        self.assertLessEqual({4, 5, 7}, held)  # the bar between repeats the one before it
        data[0]["bars"][4]["digits"] = [2, 4]
        held = {i for i, reason in doubts(clear_score.combine(data, None)) if reason == clear_score.METRE}
        self.assertFalse({4, 5, 7} & held)

    def test_a_metre_that_many_bars_fill_only_lacks_its_sign(self):
        data = [reading()[0] for _ in range(6)]
        for page in data:
            page["engraved"] = True
        for bar in data[0]["bars"]:
            bar["metre"] = "2"
        result = clear_score.combine(data, None)
        held = {i for i, reason in doubts(result) if reason == clear_score.METRE}
        self.assertEqual(held, {0, 8})

    def test_an_impossible_tuplet_is_not_spelled(self):
        event = dict(length=Q(4, 9), base=Q(1, 4))
        self.assertIsNone(clear_score.spelling(event, Q(4), 9))
        self.assertEqual(clear_score.spelling(dict(length=Q(4, 14), base=Q(1, 4)), Q(4), 14)[2], (14, 16))

    def test_a_torn_tuplet_is_written_in_plain_values_and_held(self):
        data = reading()
        third = dict(data[0]["bars"][0]["events"][0], length="2/3", base="1", dot=False)
        data[0]["bars"][0]["events"] = [
            dict(third, id=900 + k, at=at) for k, at in enumerate(("0", "2/3", "2"))
        ] + [dict(third, id=950, at="8/3", length="4/3", base="1")]
        result = clear_score.combine(data, None)
        bar = result["root"].find("part/measure")
        self.assertNotIn(1, result["checked"])
        self.assertIsNone(bar.find("note/time-modification"))
        self.assertEqual(len(bar.findall("note/pitch")), 4)

    def test_slurs_have_both_ends_and_repeats_one_start_and_stop(self):
        data = reading()
        ids = [[e["id"] for e in b["events"]] for b in data[0]["bars"]]
        data[0]["slurs"] = [[ids[0][0], ids[0][2]], [ids[0][1], ids[0][3]], [ids[1][0], ids[4][1]]]
        data[0]["bars"][3].update(rep=1, events=[], how="rep1", ok=True)
        result = clear_score.combine(data, recognized())
        part = result["root"].find("part")
        marks = [(m.get("type"), m.get("number")) for m in part.iter("slur")]
        self.assertEqual(len(marks), 6)
        self.assertEqual(
            sorted(n for t, n in marks if t == "start"), sorted(n for t, n in marks if t == "stop")
        )
        # Bar 2 carries a slur, so its copies sound the same but are not shown as a repeat sign.
        self.assertIsNone(part[2].find(".//measure-repeat"))
        data = reading()
        data[0]["bars"][3].update(rep=1, events=[], how="rep1", ok=True)
        part = clear_score.combine(data, None)["root"].find("part")
        kinds = [[m.get("type") for m in bar.iter("measure-repeat")] for bar in part]
        self.assertEqual(kinds, [[], [], ["start"], [], ["stop"], [], ["start"], ["stop"]])

    def test_the_first_voice_fills_the_bar(self):
        def two(part):
            for item in part[0].findall("note"):
                part[0].remove(item)
            part[0].extend(
                ET.fromstring(
                    "<x><note><pitch><step>G</step><octave>5</octave></pitch><duration>8</duration><voice>1</voice></note>"
                    "<backup><duration>8</duration></backup>"
                    + "<note><pitch><step>C</step><octave>5</octave></pitch><duration>4</duration><voice>2</voice></note>"
                    * 4
                    + "</x>"
                )
            )

        data = reading()
        data[0]["bars"][0].update(ok=False, how="plain")
        bar = clear_score.combine(data, recognized(two))["root"].find("part")[0]
        lanes = {}
        for note in bar.findall("note"):
            lanes.setdefault(note.findtext("voice"), []).append(int(note.findtext("duration")))
        self.assertEqual({v: sum(d) for v, d in lanes.items()}, {"1": 16, "2": 16})
        self.assertEqual(len(lanes["1"]), 4)

    def test_repeat_lines_are_written_and_held(self):
        data = reading()
        data[0]["bars"][3]["lines"] = ["backward"]
        data[0]["bars"][1]["lines"] = ["forward"]
        result = clear_score.combine(data, recognized())
        part = result["root"].find("part")
        self.assertEqual(part[3].find("barline/repeat").get("direction"), "backward")
        self.assertEqual(part[1].find("barline").get("location"), "left")
        self.assertTrue({(1, clear_score.REPEAT), (3, clear_score.REPEAT)} <= doubts(result))

    def test_no_voice_disappears(self):
        data = reading()
        notes = json.loads(json.dumps(data[0]["bars"][0]["events"][0]["notes"]))
        for k, (at, length, step) in enumerate((("0", "2", "B"), ("1", "2", "D"), ("0", "4", "E"))):
            head = dict(notes[0], step=step, octave=5)
            data[0]["bars"][0]["events"].append(
                dict(id=900 + k, at=at, length=length, base=length, dot=False, x=400, notes=[head])
            )
        result = clear_score.combine(data, None)
        bar = result["root"].find("part")[0]
        self.assertEqual({v.text for v in bar.iter("voice")}, {"1", "2", "3", "4"})
        self.assertEqual(sorted(s.text for s in bar.iter("step")), sorted("GFCABDE"))

    def test_a_tie_seen_once_is_held_and_never_left_open(self):
        data = reading()
        last, first = data[0]["bars"][3]["events"][3], data[0]["bars"][4]["events"][0]
        first["notes"][0].update(step="F", tied=True)
        last["notes"][0]["tie"] = True
        data[0]["bars"][3]["events"].pop()
        last.update(length="5/2", base="2")
        result = clear_score.combine(data, recognized())
        kinds = [t.get("type") for t in result["root"].iter("tie")]
        self.assertEqual(kinds.count("start"), kinds.count("stop"))

    def test_an_unusual_file_only_loses_the_comparison(self):
        def odd(part):
            part[0].find("attributes/divisions").text = "4.0"

        self.assertEqual(clear_score.confirmed(reading(), recognized(odd)), set())
        self.assertIsNotNone(clear_score.combine(reading(), recognized(odd)))

    def test_a_doubtful_bar_uses_the_full_one_but_stays_held(self):
        data = reading()
        bar = data[0]["bars"][0]
        bar.update(ok=False, how="sum", events=bar["events"][:2])
        result = clear_score.combine(data, recognized())
        self.assertEqual(len(result["root"].find("part")[0].findall("note")), 4)
        self.assertEqual({h["index"] for h in result["holds"]}, {0})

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
        self.assertEqual({h["index"] for h in result["holds"]}, {0})

    def test_several_staves_are_left_to_the_ordinary_route(self):
        root = recognized()
        ET.SubElement(root.find("part/measure/attributes"), "staves").text = "2"
        self.assertIsNone(clear_score.combine(reading(), root))
        self.assertEqual(clear_score.confirmed(reading(), root), set())

    def test_confirmed_bars_need_equal_onsets_and_pitches(self):
        def late(part):
            part[0].findall("note")[0].find("duration").text = "2"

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
            kind="png",
            pages="",
            choices={},
            fingerprint="f",
            holds=[],
            checked=[],
            skipped=[],
            page=[],
            calls=0,
        )
        job = pipeline.Pipeline(None, folder, state, state.update, Event(), None)

        def picture(place, *args):
            Image.open(folder / "input").save(place / "p0.png")
            return [{"page": 1, "original": [2400, 1040], "pixels": [2400, 1040], "scanned": scan}]

        def draw(root):
            (folder / "r0").mkdir(exist_ok=True)
            (folder / "r0/score.musicxml").write_bytes(ET.tostring(root))
            return "r0", []

        return (
            job,
            state,
            (
                patch.object(adapters, "decode", side_effect=picture),
                patch.object(clear_score, "read_pages", return_value=data),
                patch.object(job, "draw", side_effect=draw),
            ),
        )

    def test_a_copied_part_skips_audiveris_and_leaves_positions(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder)
            with patches[0], patches[1], patches[2], patch.object(batches, "prepare") as prepare:
                job._prepare()
            prepare.assert_not_called()
            self.assertEqual((state["checked"], state["unchecked"]), (list(range(2, 9)), 1))
            self.assertEqual([h["reason"] for h in state["holds"]], [clear_score.METRE])
            self.assertFalse((job.folder / "scan").exists())
            found = alignment.build(job.folder, state)["intervals"]
            self.assertEqual({p["method"] for p in found[0]["points"]}, {"omr"})
            self.assertEqual(len(found), 8)

    def test_print_is_compared_and_a_failed_audiveris_does_not_stop_the_job(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder, style=0.3)
            failure = music.Problem("Audiveris")
            with (
                patches[0],
                patches[1],
                patches[2],
                patch.object(batches, "prepare", side_effect=failure) as prepare,
            ):
                job._prepare()
            self.assertFalse(prepare.call_args.kwargs["repair"])
            self.assertEqual(state["measures"], 8)

    def test_joined_movements_stay_held(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder, style=0.3)
            warning = {"index": 4, "boundary": True, "reason": batches.MOVEMENT}
            found = (recognized(), [], [], [warning], True)
            with patches[0], patches[1], patches[2], patch.object(batches, "prepare", return_value=found):
                job._prepare()
            self.assertEqual({(h["index"], h["reason"]) for h in state["holds"]}, {(4, batches.MOVEMENT)})
            self.assertNotIn(5, state["checked"])

    def test_a_cover_is_reported_and_the_music_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder)
            page = {"number": 1, "path": job.folder / "none.png", "row": {"page": 1}}
            music_page = job.page_images
            with patches[0], patches[2], patch.object(batches, "prepare") as prepare:
                pages, _ = music_page()
                pages[0]["number"] = 2
                state["page"] = [1, 2]
                data = [{"bars": [], "slurs": []}, dict(reading()[0], style=0.6)]
                with patch.object(clear_score, "read_pages", return_value=data):
                    self.assertTrue(job.second_reading([page, *pages]))
            prepare.assert_not_called()
            self.assertEqual(state["skipped"], [1])

    def test_a_repair_after_the_comparison_is_compared_again(self):
        with tempfile.TemporaryDirectory() as folder:
            job, state, patches = self.job(folder, scan=False)
            root = recognized()
            bars = music.inspect(root)
            (job.folder / "r0").mkdir()
            (job.folder / "r0/score.musicxml").write_bytes(ET.tostring(root))
            state.update(best="r0", measures=8, unchecked=8, rejected=[], history=[], pending=[])

            def repair(old, **_):
                root.find("part")[0].find("note/pitch/step").text = "E"
                (job.folder / "r0/score.musicxml").write_bytes(ET.tostring(root))
                return music.inspect(root)

            with (
                patch.object(job, "recover", side_effect=repair),
                patch.object(clear_score, "confirmed", wraps=clear_score.confirmed) as compare,
                patch.object(job, "features", return_value=[((), ())] * 8),
            ):
                readings = reading()
                readings[0]["bars"][1]["ok"] = False
                job.audit(bars, readings=readings)
            self.assertEqual(compare.call_count, 2)
            self.assertNotIn(1, state["checked"])
            self.assertIn(4, state["checked"])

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
        self.assertEqual(
            clear_score.spelling(dict(length=Q(2, 7), base=Q(1, 4)), Q(4), 14), ("16th", 0, (14, 16))
        )


if __name__ == "__main__":
    unittest.main()
