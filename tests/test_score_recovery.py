"""Synthetic OMR graphs and scores only. No model or desktop tools required."""

import copy
import unittest
from fractions import Fraction as Q
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import compare, music, recognition, recovery, rescan


def score(steps="CDF", beats=4):
    root = ET.fromstring(f"""<score-partwise><part id="solo"><measure number="A">
    <attributes><divisions>12</divisions><time><beats>{beats}</beats><beat-type>4</beat-type></time>
    <clef><sign>G</sign><line>2</line></clef></attributes></measure></part></score-partwise>""")
    m = root.find("part/measure")
    for step in steps:
        m.append(
            ET.fromstring(
                f"<note><pitch><step>{step}</step><octave>5</octave></pitch>"
                "<duration>12</duration><type>quarter</type></note>"
            )
        )
    return root, m, music.inspect(root)[0]


def seq(steps):
    return [(s + "5", Q(1), False) for s in steps]


def head(pos, x):
    return ("head", "NOTEHEAD_BLACK", str(pos), None, x, 96 + 8 * pos, 22)


def native(*bars):
    root = ET.fromstring("<museScore><Score><Staff/></Score></museScore>")
    for pitches in bars:
        m = ET.SubElement(root.find("Score/Staff"), "Measure")
        for p in pitches:
            ET.SubElement(ET.SubElement(m, "Note"), "pitch").text = str(p)
    return root


class GraphTests(unittest.TestCase):
    def test_time_digits_are_not_note_heads_after_reflow(self):
        image = Image.new("L", (96, 192), 255)
        pen = ImageDraw.Draw(image)
        for y in (67, 99):
            pen.rectangle((10, y, 31, y + 26), fill=0)
        self.assertIsNone(compare.glyph(image, 1))
        pen.rectangle((10, 60, 32, 130), fill=255)
        pen.ellipse((10, 110, 31, 126), fill=0)
        pen.line((30, 67, 30, 118), fill=0, width=2)
        self.assertIsNotNone(compare.glyph(image, 1))

    def test_staff_pitches_and_alterations(self):
        self.assertEqual(recovery.staff_pitch(0, "F4"), "D3")
        self.assertEqual(recovery.staff_pitch(-4, "G2"), "F5")
        sheet = ET.fromstring("""<sheet><system><part><staff/></part>
        <stack left="20" right="200"/><sig><inters>
        <head id="9" shape="NOTEHEAD_BLACK" pitch="-1"><bounds x="90" y="80" w="20" h="16"/></head>
        <alter id="7" shape="FLAT"><bounds x="65" y="72" w="15" h="32"/></alter></inters>
        <relation source="7" target="9"><alter-head/></relation></sig></system></sheet>""")
        rows = recovery.graph_rows(sheet, [[20, 0, 200, 192]])
        self.assertEqual(recovery.sequence(rows[0], score()[2]), [("Cb5", 1, 80)])
        with self.assertRaises(music.Problem):
            recovery.graph_rows(sheet, [[40, 0, 220, 192]])
        sheet.find("system/part").append(ET.Element("staff"))
        with self.assertRaises(music.Problem):
            recovery.graph_rows(sheet, [[20, 0, 200, 192]])

    def test_cut_meter_needs_matching_digits_multiple_complete_runs_and_prefix(self):
        root, m, _ = score("CD", 2)
        m.append(ET.fromstring("<backup><duration>24</duration></backup>"))
        second = copy.deepcopy(m)
        second.remove(second.find("attributes"))
        root.find("part").append(second)
        im = Image.new("L", (250, 192), 255)
        draw = ImageDraw.Draw(im)
        draw.rectangle((16, 67, 24, 93), fill=0)
        row = [head(-i, 50 + 32 * i) for i in range(1, 5)]
        rows = [[("time-whole", "TIME_TWO_FOUR", None, None, 24, 96, 24), *row], row]

        def plan():
            return recovery.replacements([m, second], music.inspect(root), 0, rows, lambda _: im)

        self.assertFalse(plan())
        draw.rectangle((16, 99, 24, 125), fill=0)
        changes = plan()
        self.assertEqual(list(changes), [0, 1])
        self.assertEqual(changes[0].findtext("attributes/time/beat-type"), "2")
        self.assertEqual(len(changes[1].findall("note")), 4)
        self.assertEqual(len(m.findall("note")), 2)
        rows[1] = [head(0, 82), *row[1:]]
        self.assertFalse(plan())

    def test_multiple_triplets_require_brackets(self):
        _, m, bar = score("CDEF")
        m.append(ET.fromstring("<backup><duration>48</duration></backup>"))
        row = [head(-k, 45 + 50 * i) for i, k in enumerate([1, 2, 3, 4, 3, 2])]
        im = Image.new("L", (345, 192), 255)
        with self.assertRaises(music.Problem):
            recovery.suffix(m, bar, row, im)
        draw = ImageDraw.Draw(im)
        for x in (45, 195):
            draw.line((x, 46, x, 30, x + 36, 30), fill=0, width=2)
            draw.line((x + 64, 30, x + 100, 30, x + 100, 46), fill=0, width=2)
            draw.rectangle((x + 46, 24, x + 54, 36), fill=0)
        out = recovery.suffix(m, bar, row, im)
        self.assertEqual(len(out.findall(".//tuplet[@type='start']")), 2)
        self.assertEqual(sum(int(n.text) for n in out.findall("note/duration")), 48)
        self.assertIsNone(out.find("backup"))

    def test_discarded_end_stack_and_ledger_head(self):
        sheet = ET.fromstring("""<sheet><system><part><staff/></part><stack left="0" right="140"/>
          <stack left="140" right="300" special="CAUTIONARY" duration="0" expected="1"/></system></sheet>""")
        missing = {}
        recovery.graph_rows(sheet, [[0, 0, 140, 192]], missing)
        self.assertEqual(missing, {0: [140, 0, 300, 192]})
        self.assertEqual(len(recovery.graph_rows(sheet, [[0, 0, 140, 192], missing[0]])), 2)
        im = Image.new("L", (160, 192), 255)
        d = ImageDraw.Draw(im)
        for y in range(64, 129, 16):
            d.line((0, y, 159, y), fill=0, width=2)
        d.line((158, 64, 158, 128), fill=0)
        bar = score()[2]
        self.assertIsNone(recognition.lower_whole(im, bar))
        d.ellipse((35, 136, 65, 152), fill=0)
        d.ellipse((45, 138, 55, 150), fill=255)
        d.line((29, 144, 71, 144), fill=0)
        self.assertEqual(recognition.lower_whole(im, bar), "C4")
        self.assertIsNone(recognition.lower_whole(im, dict(bar, key="1")))


class ConsensusTests(unittest.TestCase):
    def test_matching_count_alone_is_not_evidence_and_uncertain_gaps_stay_visible(self):
        _, m, b = score("CE", 2)
        _, n, candidate = score("CDE", 2)
        changes, gaps = {}, {}
        read = [((0, 64, 220, 128), n, candidate)]
        rescan.reconcile(
            [read, read], [[0, 0, 220, 192]], 0, [m], [b], changes, gaps, recovery.note_for, lambda _: False
        )
        self.assertFalse(changes)
        self.assertIn("3 音", gaps[0])
        self.assertIn("2 音", gaps[0])

    def test_mid_measure_and_chord_insertions_preserve_original(self):
        _, m, b = score()
        direction = ET.Element("direction")
        m.insert(1, direction)
        before = ET.tostring(m)
        candidate = seq("CDEF")
        candidate.insert(2, ("F#5", Q(1), True))
        filled = rescan.fill(m, b, candidate, 4, recovery.note_for, None)
        self.assertEqual(rescan.stream(filled, b), candidate)
        self.assertEqual(ET.tostring(m), before)
        self.assertIsNotNone(filled.find("direction"))
        self.assertEqual(filled.findtext(".//accidental"), "sharp")

    def test_ambiguous_position_pitch_change_rhythm_or_real_polyphony_rejected(self):
        _, m, b = score()
        for steps in ("CDDF", "CEGF", "CDEGF"):
            with self.assertRaises(music.Problem):
                rescan.fill(m, b, seq(steps), 4, recovery.note_for, None)
        m.append(ET.fromstring("<backup><duration>36</duration></backup>"))
        with self.assertRaises(music.Problem):
            rescan.fill(m, b, seq("CDEF"), 4, recovery.note_for, None)

    def test_scale_consensus_uses_coordinates_and_durations(self):
        _, m, b = score("CE", 3)
        _, n, bar = score("CDE", 3)
        _, other, wrong = score("CFE", 3)
        box = (0, 64, 220, 128)
        read = (box, n, bar)
        for second, ok in [(read, True), ((box, other, wrong), False), (((0, 164, 220, 228), n, bar), False)]:
            changes = {}
            rescan.reconcile(
                [[read], [second]], [[0, 0, 220, 192]], 0, [m], [b], changes, {}, recovery.note_for, None
            )
            self.assertEqual(bool(changes), ok)

    def test_hidden_onset_requires_triplet_evidence_and_exact_meter(self):
        root, m, b = score("FED", 3)
        for n, value in zip(m.findall("note"), ["begin", "continue", "end"]):
            ET.SubElement(n, "beam").text = value
        with self.assertRaises(music.Problem):
            rescan.fill(m, b, seq("GFED"), 3, recovery.note_for, lambda: False)
        root.find("part")[0] = rescan.fill(m, b, seq("GFED"), 3, recovery.note_for, lambda: True)
        bar = music.inspect(root)[0]
        self.assertEqual(bar["end"], "3")
        self.assertFalse(bar["issues"])
        self.assertEqual(bar["marks"], ["tuplet:2:3:2"])

    def test_native_drops_and_unrelated_pitch_changes_veto_acceptance(self):
        before = native([60, 64], [69])
        recovery.guard(before, native([60, 64, 67], [69]), 0)
        for after in (native([60], [69]), native([60, 64], [70]), native([60, 64])):
            with self.assertRaises(music.Problem):
                recovery.guard(before, after, 0)
        _, m, _ = score("CE")
        with self.assertRaises(music.Problem):
            recovery.verify(before, native([72, 75], [69]), {0: m})
        recovery.verify(before, native([72, 76], [69]), {0: m})
