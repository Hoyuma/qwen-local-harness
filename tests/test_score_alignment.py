"""Original-page overlays use synthetic coordinates, never local scores."""

import base64
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from qwen_local_harness.scores import alignment, layout, music, pipeline


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_centers_after_prefix_and_pitch_disagreement(self):
        (self.folder / "omr").mkdir()
        with zipfile.ZipFile(self.folder / "omr/book.omr", "w") as book:
            book.writestr(
                "sheet#1/sheet#1.xml",
                """<sheet><system><part><staff/></part>
              <stack left="40" right="320"/><inters>
              <clef><bounds x="45" y="60" w="30" h="62"/></clef>
              <time-number><bounds x="80" y="60" w="20" h="40"/></time-number>
              <head><bounds x="144" y="70" w="12" h="10"/></head>
              <head><bounds x="194" y="80" w="12" h="10"/></head>
              <dynamics shape="DYNAMICS_F"><bounds x="135" y="115" w="20" h="20"/></dynamics>
              </inters></system></sheet>""",
            )
        box = [10, 20, 320, 140]
        row = alignment.symbols(self.folder, 0, [box])[0]
        root = ET.fromstring("""<score-partwise><part id="A"><measure number="1">
        <attributes><divisions>1</divisions><clef><sign>G</sign><line>2</line></clef></attributes>
        <direction><direction-type><dynamics><f/></dynamics></direction-type></direction>
        <note><pitch><step>C</step><octave>5</octave></pitch><duration>1</duration></note>
        <note><pitch><step>F</step><octave>5</octave></pitch><duration>1</duration></note>
        </measure></part></score-partwise>""")
        result = alignment.interval(
            root.find("part/measure"), music.inspect(root)[0], box, [400, 200], row, True
        )
        r = result["region"]
        self.assertEqual(r, {"x": 0.25, "w": 0.55, "staffTop": 0.3, "staffSpace": 0.05})
        a, b, f = result["points"]
        self.assertAlmostEqual(400 * (r["x"] + a["u"] * r["w"]), 150)
        self.assertEqual((a["v"], b["v"], f["v"]), (1.5, 0, 6.5))
        self.assertEqual((a["method"], b["method"], f["method"]), ("omr", "omr-x", "omr"))
        self.assertEqual(alignment.symbols(self.folder, 0, [[10, 20, 280, 140]]), [[]])

    def test_skipped_cover_expanded_rest_and_supplemental_words(self):
        folder = self.folder
        (folder / "source").mkdir()
        (folder / "r0").mkdir()
        root = ET.fromstring("""<score-partwise><identification><source>private</source></identification>
          <part id="A"><measure number="1"><attributes><divisions>1</divisions>
          <measure-style><multiple-rest>3</multiple-rest></measure-style></attributes>
          <note><rest measure="yes"/><duration>4</duration></note></measure>
          <measure number="4"><note><rest/><duration>4</duration></note></measure></part></score-partwise>""")
        raw = ET.tostring(layout.expand(root, {"0": 3}))
        (folder / "r0/intervals.musicxml").write_bytes(ET.tostring(root))
        (folder / "r0/score.musicxml").write_bytes(raw)
        pipeline.write_json(folder / "mapping.json", [{"page": 8, "pixels": [500, 250]}])
        pipeline.write_json(
            folder / "source/map.json",
            [{"page": 2, "box": [10, 20, 210, 140]}, {"page": 2, "box": [210, 20, 440, 140]}],
        )
        state = {"page": [7, 8], "best": "r0", "measures": 2, "mapped": True, "layout": {"rests": {"0": 3}}}
        doc = alignment.build(folder, state, {8: (folder, 0)})
        first, last = doc["intervals"]
        self.assertEqual(first["region"]["page"], 8)
        self.assertEqual((first["xmlCount"], last["xmlStart"]), (3, 3))
        word = {"id": "x1", "text": "<bad>", "u": 0.5, "v": -2}
        change = dict(last, points=[*last["points"], word])
        with self.assertRaises(ValueError):
            alignment.edit(doc["intervals"], [change])
        word["text"] = "Allegro"
        alignment.edit(doc["intervals"], [change])
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(alignment.export(doc, raw)["zip"]))) as archive:
            xml = archive.read("score.musicxml")
            self.assertNotIn(b"private", xml)
            measures = music.parse(xml).findall("part/measure")
            self.assertEqual(len(measures), 4)
            mark = measures[3].find("direction/direction-type/words")
            self.assertEqual(mark.text, "Allegro")
            self.assertAlmostEqual(float(mark.get("default-x")), 115)
            self.assertEqual(float(mark.get("default-y")), 20)
            self.assertEqual(json.loads(archive.read("alignment.json"))["pages"][0]["page"], 8)
