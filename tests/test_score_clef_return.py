"""Generated staff images, a missed meter and a full rewind in the OMR export."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import clef_return, music, pipeline, recovery


def example():
    root = ET.fromstring(
        '<score-partwise><part id="P"><measure number="1"><attributes><divisions>2</divisions>'
        '<time><beats>3</beats><beat-type>4</beat-type></time><clef><sign>F</sign><line>4</line></clef>'
        '</attributes><note><rest measure="yes"/><duration>6</duration><type>half</type><dot/></note>'
        '</measure></part></score-partwise>'
    )
    rows, images = [], {}
    for i, positions in enumerate(((1, 3, 2), (-1, 1, 2, 1), (1, 2, 3, 2)), 1):
        m = ET.SubElement(root.find("part"), "measure", number=str(i+1))
        image = images[i] = Image.new("L", (320, 192), 255)
        draw = ImageDraw.Draw(image)
        row = []
        if i == 1:
            draw.ellipse((277, 55, 308, 146), 0)
            draw.ellipse((283, 60, 300, 130), 255)
        if i == 2:
            draw.rectangle((12, 65, 38, 126), 0)
        for j, pos in enumerate(positions):
            x, y = 65+65*j, 96+pos*8
            draw.ellipse((x-10, y-8, x+10, y+8), 0)
            draw.line((x+9, y, x+9, y-56), 0, 2)
            row.append(("head", "NOTEHEAD_BLACK", str(pos), None, x, y, 22))
            if j < 3:
                new = ET.SubElement(m, "note")
                p = recovery.staff_pitch(pos, "F4")
                new.append(ET.fromstring(f"<pitch><step>{p[0]}</step><octave>{p[1]}</octave></pitch>"))
                ET.SubElement(new, "duration").text = "2"
                ET.SubElement(new, "voice").text = "1"
                ET.SubElement(new, "type").text = "quarter"
        for y in range(64, 129, 16):
            draw.line((0, y, 319, y), 0, 2)
        m.append(ET.fromstring("<backup><duration>6</duration></backup>"))
        rows.append(row)
    boxes = [[i*320, 0, (i+1)*320, 192] for i in range(3)]
    return root, rows, boxes, images


def native(bar, role):
    m = ET.fromstring("<Measure><voice/></Measure>")
    if role == 1:
        m[0].append(ET.fromstring("<TimeSig><sigN>4</sigN><sigD>4</sigD></TimeSig>"))
    for e in bar["events"]:
        pitch = recovery.midi_pitch(e["pitch"])
        m[0].append(ET.fromstring("<Chord><durationType>quarter</durationType>"
                                  f"<Note><pitch>{pitch}</pitch></Note></Chord>"))
    if role == 0:
        m[0].append(ET.fromstring("<Clef><concertClefType>G</concertClefType>"
                                  "<transposingClefType>G</transposingClefType></Clef>"))
    return m


class ClefReturn(unittest.TestCase):
    def setUp(self):
        self.root, self.rows, self.boxes, self.images = example()
        self.before = music.inspect(self.root)

    def plan(self, holds=()):
        return clef_return.plan(self.root.find("part"), self.before, self.rows,
                                self.boxes, self.images.__getitem__, holds)

    def test_all_written_positions_and_fourth_beats(self):
        original = ET.tostring(self.root)
        changes, evidence = self.plan()
        self.assertEqual(ET.tostring(self.root), original)
        for i, m in changes.items():
            self.root.find("part")[i] = m
        actual = music.inspect(self.root)
        self.assertEqual([e["pitch"] for e in actual[2]["events"]], ["C5", "A4", "G4", "A4"])
        self.assertEqual([b["end"] for b in actual], ["3", "3", "4", "4"])
        for i in (1, 2, 3):
            drawing = self.images[i].copy()
            m = native(actual[i], i-1)

            def verify():
                return clef_return.verify(m, actual[i], self.before[i], self.images[i], drawing, evidence[i])

            self.assertTrue(verify())
            ET.SubElement(m.find("voice/Chord"), "dots").text = "1"
            with self.assertRaises(music.Problem):
                verify()
            m = native(actual[i], i-1)
            if i == 1:
                m.find("voice/Clef/concertClefType").text = "F"
            elif i == 2:
                m.find("voice/TimeSig/sigN").text = "3"
            else:
                m.find("voice/Chord/Note/pitch").text = "36"
            with self.assertRaises(music.Problem):
                verify()
            m = native(actual[i], i-1)
            area = {1:(277, 55, 309, 96), 2:(12, 65, 32, 96), 3:(248, 90, 280, 140)}[i]
            drawing.paste(255, area)
            with self.assertRaises(music.Problem):
                verify()

    def test_hold_note_or_measure_conflicts(self):
        for hold in ({"index": 1, "deferred": True}, {"index": 0, "scope": "score"},
                     {"index": 3, "reason": "保留", "structure": True}):
            with self.assertRaises(music.Problem):
                self.plan([hold])
        for change in (
            lambda: self.boxes[1].__setitem__(0, 0),
            lambda: self.rows[1].pop(),
            lambda: self.rows[2].__setitem__(3, self.rows[2][2]),
            lambda: self.before[2].update(transpose="-2"),
            lambda: self.before[2].update(alternate_staff=True),
            lambda: self.before[1].update(key="1"),
            lambda: self.root.find("part")[2][0].append(ET.Element("dot")),
            lambda: self.root.find("part")[3][0].append(ET.Element("notations")),
            lambda: self.root.find("part")[2][0].find("pitch/step").__setattr__("text", "A"),
            lambda: self.images[1].paste(255, (277, 55, 309, 149)),
            lambda: self.images[2].paste(255, (12, 65, 40, 115)),
            lambda: self.images[3].paste(0, (286, 80, 290, 90)),
        ):
            self.setUp()
            change()
            with self.assertRaises(music.Problem):
                self.plan()

    def test_extra_ink_repeat_and_hidden_or_marked_notes(self):
        changes, evidence = self.plan()
        for i, m in changes.items():
            self.root.find("part")[i] = m
        bar = music.inspect(self.root)[2]
        source = self.images[2]
        for path, node in (
            ("voice", "<BarLine><subtype>end-repeat</subtype></BarLine>"),
            ("voice/Chord/Note", '<Spanner type="Tie"/>'),
            ("voice/Chord/Note", "<Accidental><subtype>sharp</subtype></Accidental>"),
            ("voice/Chord/Note", "<visible>0</visible>"),
            ("voice/Chord/Note", "<tpc>21</tpc>"),
        ):
            m = native(bar, 1)
            m.find(path).append(ET.fromstring(node))
            with self.assertRaises(music.Problem):
                clef_return.verify(m, bar, self.before[2], source, source, evidence[2])
        marked = source.copy()
        marked.paste(0, (62, 40, 67, 45))
        with self.assertRaises(music.Problem):
            clef_return.verify(native(bar, 1), bar, self.before[2], marked, source, evidence[2])

    def test_recovery_only_exposes_the_complete_run_on_initial_import(self):
        path = Path("synthetic")
        state = dict(measures=4, initial="r0", best="r0", holds=[])
        page = (1, self.rows, self.boxes, path, {})

        def read(file):
            return self.images[int(file.stem[3:])]

        with patch.object(recovery, "pages", return_value=[page]), patch.object(recovery.adapters, "load", read):
            def plan(new=True, **changes):
                returns = {}
                proposed, _ = recovery.plan(path, dict(state, **changes), self.root, lambda: None,
                                             new_import=new, returns=returns)
                self.assertEqual(set(proposed), set(returns))
                return set(returns)

            self.assertEqual(plan(), {1, 2, 3})
            self.assertFalse(plan(False))
            self.assertFalse(plan(operation="resume"))
            self.assertFalse(plan(operation="recheck"))
            self.assertFalse(plan(checked=[1]))
            self.assertFalse(plan(history=[{"manual": True, "index": 2}]))
            self.assertFalse(plan(holds=[{"index": 2, "deferred": True}]))
            self.assertFalse(plan(holds=[{"scope": "score", "index": 0}]))
            self.assertFalse(plan(pending=[{"index": 2}]))
            self.assertFalse(plan(best="r1"))

    def test_rendered_candidate_includes_native_and_every_verified_crop(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve()
            job = pipeline.Pipeline(None, folder, {"choices": {}}, lambda **_: None, threading.Event(), None)
            dest = folder/"r1"
            dest.mkdir()
            for i, image in self.images.items():
                image.save(dest/f"bar{i}.png")
            (dest/"score.musicxml").write_bytes(ET.tostring(self.root))
            (dest/"score.mscz").write_bytes(b"synthetic")
            stamp = job.clef_candidate_id("r1", self.images)
            for file in dest.iterdir():
                raw = file.read_bytes()
                file.write_bytes(raw+b"x")
                self.assertNotEqual(stamp, job.clef_candidate_id("r1", self.images))
                file.write_bytes(raw)

    def test_comparison_tracks_every_original_and_redrawn_crop(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve()
            state = dict(choices={}, fingerprint="generated", best="r0", kind="pdf")
            job = pipeline.Pipeline(None, folder, state, state.update, threading.Event(), None)
            for sub in ("source", "r0"):
                (folder/sub).mkdir()
                for i, image in self.images.items():
                    image.save(folder/sub/f"bar{i}.png")
            (folder/"r0"/"score.musicxml").write_bytes(ET.tostring(self.root))
            original = job.comparison_id(1, None, also=self.images)
            for sub in ("source", "r0"):
                for i, image in self.images.items():
                    path = folder/sub/f"bar{i}.png"
                    raw = path.read_bytes()
                    path.write_bytes(raw+b"x")
                    self.assertNotEqual(original, job.comparison_id(1, None, also=self.images))
                    path.write_bytes(raw)
            self.assertEqual(original, job.comparison_id(1, None, also=self.images))
