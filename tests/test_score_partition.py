"""All staff ink and XML are generated here, without an external converter."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import adapters, batches, geometry, music, partition, rescan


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

    def test_single_page_retry_separates_archive_and_uses_undilated_input(self):
        self.page.save(self.folder / "p0.png")
        failed = self.folder / "omr"
        failed.mkdir()
        (failed / "book.omr").write_bytes(b"broken")
        def write(cmd, folder, check, timeout):
            self.assertNotIn("-save", cmd)
            self.assertEqual(adapters.load(cmd[-1]).tobytes(), self.page.tobytes())
            (folder / "export-only/book.musicxml").write_bytes(ET.tostring(self.full))
            return 0
        with (
            patch.object(adapters, "decode", return_value=[{"page": 1}]),
            patch.object(adapters, "recognize", side_effect=adapters.ReadOnlyBook("ZIP")),
            patch.object(adapters, "executable", return_value="omr"),
            patch.object(adapters, "run", write),
        ):
            result = batches.recognize_batch(self.folder, None, "png", [1], {}, lambda: None, lambda **kw: None)
        self.assertTrue(result["export_only"])
        self.assertEqual(result["total"], 8)
        self.assertFalse(list(self.folder.glob("omr/**/*.omr")))

    def test_retry_rejects_different_count_system_split_and_multiple_exports(self):
        for case in ("short", "break", "duplicate", "error", "truncated"):
            folder = self.folder / case
            folder.mkdir()
            self.page.save(folder / "p0.png")
            coords = [{"page": 1, "box": box} for box, *_ in self.readings[0]]
            root = copy.deepcopy(self.full)
            if case == "short":
                del root.find("part")[-1]
            if case == "break":
                root.find("part")[4].insert(0, ET.Element("print", {"new-system": "yes"}))
            def write(*args):
                out = folder / "export-only"
                (out / "book.musicxml").write_bytes(ET.tostring(root))
                if case == "duplicate":
                    (out / "second.musicxml").write_bytes(ET.tostring(root))
                if case == "truncated":
                    (out / "book.musicxml").write_bytes(b"")
                return int(case == "error")
            with self.subTest(case=case), patch.object(adapters, "executable", return_value="omr"), \
                    patch.object(adapters, "run", write), self.assertRaises(music.Problem):
                adapters.export_page(folder, {}, lambda: None, coords, {})

    def test_generic_failure_does_not_retry(self):
        self.page.save(self.folder / "p0.png")
        with (
            patch.object(adapters, "decode", return_value=[{"page": 1}]),
            patch.object(adapters, "recognize", side_effect=music.Problem("no export")),
            patch.object(adapters, "export_page") as retry,
            self.assertRaisesRegex(music.Problem, "no export"),
        ):
            batches.recognize_batch(self.folder, None, "png", [1], {}, lambda: None, lambda **kw: None)
        retry.assert_not_called()

    def merge_opening(self):
        part = self.original.find("part")
        part[0].insert(0, ET.fromstring('<print><measure-numbering>system</measure-numbering></print>'))
        part[0].find("attributes").append(ET.fromstring('<staff-details print-object="yes"/>'))
        part[0].extend(part[1].findall("note"))
        del part[1]
        for i, m in enumerate(part, 1):
            m.set("number", str(i))
        self.stacks[0][:2] = [(0, 64, 400, 128)]

    def test_first_and_last_pair_preserve_the_original_header_once(self):
        self.merge_opening()
        info, root = self.run_batch()
        self.assertEqual(info["repaired"], [0, 1, 6, 7])
        self.assertEqual(music.inspect(root), music.inspect(self.full))
        self.assertEqual(len(root.findall(".//attributes")), 1)
        self.assertEqual(len(root.findall(".//print")), 1)
        self.assertEqual(root.findtext("part/measure/print/measure-numbering"), "system")
        self.assertEqual(root.find(".//staff-details").get("print-object"), "yes")

    def test_second_page_preserves_layout_without_importing_a_new_initial_header(self):
        part = self.original.find("part")
        # The two independent reads of page two each start a new document.
        page_two = copy.deepcopy(part[0])
        page_two.remove(page_two.find("attributes"))
        page_two.insert(0, ET.fromstring('<print new-page="yes" page-number="2"/>'))
        page_two.insert(1, ET.fromstring('<attributes><staff-details print-object="yes"/></attributes>'))
        page_two.set("number", "8")
        part.append(page_two)
        for i in range(2, 8):
            m = copy.deepcopy(self.full.find("part")[i])
            m.set("number", str(i + 7))
            part.append(m)
        self.stacks.append([(0, 64, 400, 128)] + [row[0] for row in self.readings[0][2:]])
        for i in range(2):
            self.page.save(self.folder / f"p{i}.png")
        with (
            patch.object(adapters, "decode", return_value=[{"page": 1}, {"page": 2}]),
            patch.object(adapters, "recognize", return_value=ET.tostring(self.original)),
            patch.object(geometry, "source_boxes", return_value=self.stacks),
            patch.object(rescan, "reads", return_value=self.readings),
        ):
            info = batches.recognize_batch(self.folder, None, "png", [1, 2], {}, lambda: None, lambda **kw: None)
        root = music.parse((self.folder / "initial.musicxml").read_bytes())
        self.assertEqual(info["repaired"], [6, 7, 8, 9])
        self.assertTrue(batches.aligned_pages(root, info["coords"], 2))
        self.assertEqual(len(root.findall(".//divisions")), 1)
        self.assertEqual(len(root.findall(".//print")), 1)
        self.assertEqual(root.find("part")[8].find("print").get("page-number"), "2")
        self.assertEqual(len(root.findall(".//pitch")), 64)

    def test_mid_measure_change_cancels_all_splits(self):
        self.merge_opening()
        self.original.find("part")[0].insert(6, ET.fromstring("<attributes><divisions>2</divisions></attributes>"))
        info, root = self.run_batch()
        self.assertEqual(info["conflict"], 0)
        self.assertEqual(music.inspect(root), music.inspect(self.original))

    def test_new_print_in_second_piece_is_not_imported(self):
        self.readings[1][-1][1].insert(0, ET.fromstring('<print new-page="yes"/>'))
        self.assertEqual(self.run_batch()[0]["conflict"], 6)

    def test_opening_ink_accounts_for_clef_and_meter_but_not_an_extra_note(self):
        for clef in ("G2", "F4"):
            with self.subTest(clef=clef):
                image = Image.new("L", (320, 192), 255)
                image.paste(sheet().crop((0, 0, 200, 192)), (120, 0))
                draw = ImageDraw.Draw(image)
                if clef == "G2":
                    draw.ellipse((12, 42, 51, 154), fill=0)
                else:
                    draw.ellipse((12, 67, 45, 119), fill=0)
                    for y in (70, 86):
                        draw.ellipse((48, y, 54, y + 6), fill=0)
                for y in (67, 99):
                    draw.rectangle((70, y, 95, y + 26), fill=0)
                partition.check_symbols(image, 4, clef, True)
                with self.assertRaises(music.Problem):
                    partition.check_symbols(image, 4, clef, False)
                draw.ellipse((105, 88, 125, 104), fill=0)
                with self.assertRaises(music.Problem):
                    partition.check_symbols(image, 4, clef, True)

    def test_key_signature_and_beams_still_need_manual_review(self):
        self.merge_opening()
        opening = self.original.find("part")[0]
        attr = opening.find("attributes")
        key = ET.fromstring("<key><fifths>1</fifths></key>")
        attr.insert(1, key)
        for rows in self.readings:
            for _, _, bar in rows:
                bar["key"] = "1"
        self.assertEqual(self.run_batch()[0]["conflict"], 0)
        attr.remove(key)
        for rows in self.readings:
            for _, _, bar in rows:
                bar["key"] = "0"
        ET.SubElement(opening.find("note"), "beam").text = "begin"
        self.assertEqual(self.run_batch()[0]["conflict"], 0)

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
