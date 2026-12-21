"""All staff ink and XML are generated here, without an external converter."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import adapters, batches, geometry, music, rescan


def exercise():
    root = ET.fromstring('<score-partwise><part id="P"/></score-partwise>')
    for i in range(8):
        measure = ET.SubElement(root.find("part"), "measure", number=str(i + 1))
        if not i:
            measure.append(ET.fromstring("""<attributes><divisions>1</divisions>
                <time><beats>4</beats><beat-type>4</beat-type></time>
                <clef><sign>G</sign><line>2</line></clef></attributes>"""))
        for _ in range(4):
            p = "B" if i < 7 else "D"
            measure.append(ET.fromstring(f"""<note><pitch><step>{p}</step><octave>{4 if p == "B" else 5}</octave>
                </pitch><duration>1</duration><type>quarter</type></note>"""))
    return root


def sheet():
    page = Image.new("L", (1601, 192), 255)
    pen = ImageDraw.Draw(page)
    for y in range(64, 129, 16):
        pen.line((0, y, 1600, y), fill=0)
    for x in range(0, 1601, 200):
        pen.line((x, 64, x, 128), fill=0)
    for x in range(20, 1600, 50):
        y = 96 if x < 1400 else 80
        pen.ellipse((x, y-8, x+20, y+8), fill=0)
        pen.line((x, y, x, y+52), fill=0, width=2)
    return page


class PartitionTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.page = sheet()
        self.full = exercise()
        self.original = copy.deepcopy(self.full)
        part = self.original.find("part")
        del part[-1]
        part[-1].append(ET.fromstring("<backup><duration>4</duration></backup>"))
        boxes = [(i*200, 64, (i+1)*200, 128) for i in range(8)]
        self.stacks = [boxes[:6] + [(1200, 64, 1600, 128)]]
        rows = list(zip(boxes, self.full.find("part"), music.inspect(self.full)))
        self.readings = [rows, copy.deepcopy(rows)]

    def run_batch(self):
        self.page.save(self.folder / "p0.png")
        cache = {}
        with (
            patch.object(adapters, "decode", return_value=[{"page": 1}]),
            patch.object(adapters, "recognize", return_value=ET.tostring(self.original)),
            patch.object(geometry, "source_boxes", return_value=self.stacks),
            patch.object(rescan, "reads", return_value=self.readings) as reads,
        ):
            result = batches.recognize_batch(
                self.folder, None, "png", [1], {}, lambda: None, lambda **kw: None, cache
            )
        reads.assert_called_once()
        self.assertIs(cache[self.folder / "p0.png"], self.readings)
        self.assertEqual((self.folder / "recognized.musicxml").read_bytes(), ET.tostring(self.original))
        self.assertEqual(len(result["coords"]), 8)
        return result, music.parse((self.folder / "initial.musicxml").read_bytes())

    def test_merged_last_pair_is_split_before_remap(self):
        info, root = self.run_batch()
        self.assertEqual(info["repaired"], [6, 7])
        self.assertEqual(info["total"], 8)
        self.assertEqual(music.inspect(root), music.inspect(self.full))
        self.assertEqual(len(root.findall(".//pitch")), 32)

    def test_reproject_the_original_graph_only_at_verified_boundaries(self):
        info, _ = self.run_batch()
        system = ET.fromstring("<system/>")
        for left, _, right, _ in self.stacks[0]:
            ET.SubElement(system, "stack", left=str(left), right=str(right))
        nodes = ET.SubElement(system, "inters")
        for x in (1370, 1397, 1420):
            ET.SubElement(ET.SubElement(nodes, "head"), "bounds", x=str(x), w="20")
        graph = ET.Element("sheet")
        graph.append(system)
        coords = info["coords"]
        counts = {i: c["split_count"] for i, c in enumerate(coords) if "split_count" in c}
        geometry.split_stacks(graph, [c["box"] for c in coords], counts)
        self.assertEqual([int(m.get("left")) for m in system.findall("stack")], list(range(0, 1600, 200)))
        self.assertEqual([b.get("x") for b in nodes.findall("head/bounds")], ["1370", "1420"])

    def test_disagreement_keeps_original_and_the_eight_source_intervals(self):
        self.readings[1][-1][2]["events"][0]["pitch"] = "F5"
        info, root = self.run_batch()
        self.assertEqual(info["conflict"], 6)
        self.assertEqual(music.inspect(root), music.inspect(self.original))
        self.assertFalse(batches.aligned_pages(root, info["coords"], 1))

    def test_ink_must_support_both_reads(self):
        ImageDraw.Draw(self.page).rectangle((1410, 69, 1445, 136), fill=255)
        self.assertEqual(self.run_batch()[0]["conflict"], 6)

    def test_existing_pitch_must_survive(self):
        self.original.find("part")[-1].find("note/pitch/step").text = "A"
        self.assertEqual(self.run_batch()[0]["conflict"], 6)

    def test_ties_are_not_discarded(self):
        ET.SubElement(self.original.find("part")[-1].find("note"), "tie", type="start")
        self.assertEqual(self.run_batch()[0]["conflict"], 6)

    def test_one_scale_cannot_justify_an_extra_measure(self):
        self.readings.pop()
        self.assertEqual(self.run_batch()[0]["conflict"], 6)
