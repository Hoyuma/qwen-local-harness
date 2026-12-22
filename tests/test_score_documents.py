"""Synthetic score fragments, isolated console and mock converters only."""

import json
import os
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote
from xml.etree import ElementTree as ET

from PIL import Image
from starlette.testclient import TestClient

from qwen_local_harness.console.app import Console, create_app
from qwen_local_harness.console.data import Sources
from qwen_local_harness.scores import (
    adapters,
    assembly,
    batches,
    geometry,
    music,
    pipeline,
    raster,
    review,
)
from qwen_local_harness.service import Service


def fragment(numbers, part="P1"):
    measures = []
    for i, n in enumerate(numbers):
        layout = '<print new-page="yes"/>' if i else ""
        measures.append(
            f'<measure number="{n}">{layout}<attributes><divisions>1</divisions></attributes>'
            "<note><rest/><duration>4</duration><type>whole</type></note></measure>"
        )
    return (
        f'<score-partwise><part-list/><part id="{part}">' + "".join(measures) + "</part></score-partwise>"
    ).encode()


BOOK = b"""<book>
<sheet number="1"><steps>PAGE</steps><page id="1"/><page id="2"/></sheet>
<sheet number="2"><steps>PAGE</steps><page id="1"/></sheet>
<score><page sheet-number="1" sheet-page-id="1"/></score>
<score><page sheet-number="1" sheet-page-id="2"/><page sheet-number="2" sheet-page-id="1"/></score></book>"""


class DocumentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def test_thickening_is_reserved_for_thin_staff_lines(self):
        for thickness in (2, 4):
            image = Image.new("L", (2300, 200), 255)
            for y in range(40, 140, 20):
                image.paste(0, (50, y, 2250, y + thickness))
            result = adapters.prepare_image(image)
            self.assertEqual(result.getpixel((500, 39)), 0 if thickness == 2 else 255)
            self.assertEqual(image.getpixel((500, 39)), 255)

    def test_preserve_rules_only_with_verified_internal_boundaries_on_each_system(self):
        boxes = [{"page": 1, "box": [i*360, top, (i+1)*360, top+240]}
                 for top in (10, 400) for i in range(2)]
        self.assertEqual(adapters.ruled_page(boxes, 1), 2)
        image = Image.new("L", (2400, 480), 250)
        for y in range(40, 140, 20):
            image.paste(10, (100, y, 2300, y+1))
        clean = adapters.prepare_image(image, 1)
        self.assertEqual((clean.getpixel((500, 39)), clean.getpixel((500, 40))), (255, 0))
        for y in range(240, 340, 20):
            image.paste(10, (100, y, 1030, y+1))
        self.assertEqual(adapters.prepare_image(image, 1).getpixel((500, 239)), 0)
        self.assertFalse(adapters.ruled_page(boxes, 2))
        self.assertFalse(adapters.ruled_page(boxes[:-1], 1))
        for edge, value in [(0, 361), (3, 500), (2, 390)]:
            bad = [dict(row, box=list(row["box"])) for row in boxes]
            bad[-1]["box"][edge] = value
            self.assertFalse(adapters.ruled_page(bad, 1))

    def test_movements_sharing_a_sheet(self):
        book = self.home / "book.omr"
        with zipfile.ZipFile(book, "w") as archive:
            archive.writestr("book.xml", BOOK)
        paths = []
        for i, numbers in enumerate(([1], [2, 3]), 1):
            path = self.home / f"book.mvt{i}.mxl"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "META-INF/container.xml", '<container><rootfile full-path="music.xml"/></container>'
                )
                archive.writestr("music.xml", fragment(numbers))
            paths.append(path)
        raw, boundaries = assembly.read_book(book, paths[::-1], 2)
        self.assertEqual(boundaries, [1])
        bars = music.parse(raw).findall("part/measure")
        self.assertEqual([m.get("number") for m in bars], ["1", "2", "3"])
        self.assertEqual(bars[1].find("print").attrib, {"new-system": "yes"})
        self.assertEqual(bars[2].find("print").attrib, {"new-page": "yes"})

    def test_incomplete_or_ambiguous_books_never_silently_drop_music(self):
        paths = [Path(f"book.mvt{i}.mxl") for i in (1, 2)]
        for xml, files in [
            (BOOK, paths[:1]),
            (BOOK, [paths[1]] * 2),
            (BOOK, [paths[0], Path("book.mvt3.mxl")]),
            (BOOK.replace(b"PAGE", b"GRID", 1), paths),
            (BOOK.replace(b'sheet-page-id="2"', b'sheet-page-id="1"'), paths),
        ]:
            with self.assertRaises(music.Problem):
                assembly.exports_in_order(ET.fromstring(xml), files, 2)
        with self.assertRaises(music.Problem):
            assembly.append_score(music.parse(fragment([1])), music.parse(fragment([2], "P2")), True)

    def test_reject_empty_and_truncated_books_and_corrupt_side_entries(self):
        for suffix in ("omr", "mxl"):
            with self.subTest(suffix=suffix):
                path = self.home / ("private." + suffix)
                def read():
                    if suffix == "omr":
                        return assembly.read_book(path, [], 2)
                    return music.read_score(path)
                with zipfile.ZipFile(path, "w"):
                    pass
                self.assertEqual(path.stat().st_size, 22)
                with self.assertRaisesRegex(music.Problem, "ZIP"):
                    read()
                with zipfile.ZipFile(path, "w") as z:
                    if suffix == "omr":
                        z.writestr("book.xml", BOOK)
                    else:
                        z.writestr("META-INF/container.xml", '<container><rootfile full-path="x.xml"/></container>')
                        z.writestr("x.xml", fragment([1]))
                    z.writestr("private.bin", b"test-bits")
                raw = path.read_bytes()
                for damaged in (raw[:-10], raw.replace(b"test-bits", b"tyst-bits")):
                    path.write_bytes(damaged)
                    with self.assertRaisesRegex(music.Problem, "ZIP") as error:
                        read()
                    self.assertNotIn("private", str(error.exception))
                    self.assertEqual(path.read_bytes(), damaged)

    def test_equal_totals_do_not_imply_page_alignment(self):
        root = music.parse(fragment([1, 2]))
        self.assertTrue(batches.aligned_pages(root, [{"page": 1}, {"page": 2}], 2))
        self.assertFalse(batches.aligned_pages(root, [{"page": 1}, {"page": 1}], 2))

    def test_coordinate_fallback_requires_complete_ordered_pages(self):
        image = self.home / "page.png"
        Image.new("L", (320, 250), 255).save(image)
        lines = "".join(f'<line><point x="0" y="{y}"/></line>' for y in range(60, 101, 10))
        (self.home / "omr").mkdir()
        with zipfile.ZipFile(self.home / "omr/book.omr", "w") as z:
            z.writestr(
                "sheet#1/sheet#1.xml",
                f"<sheet><system><part><staff><lines>{lines}</lines></staff></part>"
                '<stack left="30" right="130"/><stack special="CAUTIONARY"/></system></sheet>',
            )
        positions = self.home / "print.mpos"
        positions.write_text(
            '<score><elements><element id="0" page="0" x="360" y="720" sx="1200" sy="480"/></elements></score>'
        )
        for source in (False, True):
            self.assertEqual(geometry.remap(self.home, self.home, [image], 2, source=source), [])
            self.assertFalse((self.home / "bar0.png").exists())
        for source in (False, True):
            self.assertEqual(
                geometry.remap(self.home, self.home, [image], 1, source=source),
                [{"page": 1, "box": [30, 20, 130, 140]}],
            )
        positions.write_text(positions.read_text().replace('page="0"', 'page="1"'))
        self.assertEqual(geometry.remap(self.home, self.home, [image], 1), [])

    def test_compact_busy_progress_and_completed_details(self):
        scores = Service(Sources(self.home), 18787).scores
        state = {
            "busy": True,
            "history": [],
            "holds": [{}] * 101,
            "rejected": [{}],
            "checked": [1, 2, 3],
            "elapsed": 10,
            "started_at": time.time() - 100,
        }
        status = scores.public(state, compact=True)
        self.assertEqual(status["hold_count"], 101)
        self.assertEqual(status["rejected_count"], 1)
        self.assertNotIn("holds", status)
        self.assertGreaterEqual(status["elapsed"], 99)
        state["busy"] = False
        self.assertEqual(len(scores.public(state, compact=True)["holds"]), 101)
        state["holds"] = [{"index": 0, "scope": "score", "reason": "全体"}]
        state["previous_review"] = {"best": "r0", "holds": [{"index": 1, "reason": "旧", "proposal": {}}]}
        status = scores.public(state)
        self.assertEqual(status["review_measures"], 0)
        self.assertEqual(status["previous_review"]["holds"], [{"index": 1, "reason": "旧"}])

    def test_pdf_route_auth_size_and_metadata(self):
        console = Console(8090, Sources(self.home))
        console.service = Service(console.sources, 18787)
        headers = {"Origin": console.origin, "X-Qwen-Console": "login", "Content-Type": "application/json"}
        with TestClient(create_app(console), base_url=console.origin) as client:
            csrf = client.post("/login", json={"key": console.new_key()}, headers=headers).json()["csrf"]
            headers.update(
                {"Content-Type": "application/pdf", "X-Qwen-Score": quote(json.dumps({"action": "start"}))}
            )

            def send():
                return client.post("/api/score-pdf", content=b"%PDF-demo", headers=headers)

            self.assertEqual(send().status_code, 403)
            headers["X-Qwen-Console"] = csrf
            self.assertEqual(client.post("/api/control", content=b"test", headers=headers).status_code, 415)
            with patch("qwen_local_harness.service.PDF_LIMIT", 8):
                self.assertEqual(send().status_code, 413)
            with patch.object(console.service.scores, "control", return_value={}) as control:
                self.assertEqual(send().status_code, 200)
                control.assert_called_once_with(csrf, {"action": "start", "binary": bytearray(b"%PDF-demo")})
                headers["X-Qwen-Score"] = quote(json.dumps({"action": "delete"}))
                self.assertEqual(send().status_code, 422)
                control.assert_called_once()

    def test_failed_page_then_retry_reuses_only_validated_segments(self):
        self.assertEqual(len(raster.selection("", 200)), 200)
        scores = Service(Sources(self.home), 18787).scores
        request = {
            "chat": uuid.uuid4().hex,
            "tab": uuid.uuid4().hex,
            "job": uuid.uuid4().hex,
            "mode": "ask",
            "temporary": True,
        }

        def call(action, **fields):
            return scores.control("session", dict(request, action=action, **fields))

        def finish():
            for _ in range(500):
                state = call("status")
                if not state["busy"]:
                    return state
                time.sleep(0.02)
            self.fail("conversion stalled")

        def decode(folder, kind, span, check, source=None):
            numbers = list(raster.selection(span, 13))
            if kind == "plan":
                return numbers
            for i in range(len(numbers)):
                Image.new("L", (128, 128), 255).save(folder / f"p{i}.png")
            return [{"page": n} for n in numbers]

        visits = []

        def recognize(folder, pages, *args):
            numbers = [p["page"] for p in pages]
            visits.append(numbers)
            if 6 in numbers and not retry:
                raise music.Problem("認識失敗")
            return fragment(numbers)

        retry = False
        with (
            patch.object(adapters, "decode", decode),
            patch.object(adapters, "recognize", recognize),
            patch.object(adapters, "render", return_value=[]),
            patch.object(adapters, "launch") as launch,
        ):
            call("start", prompt="打ち込んで", binary=bytearray(b"%PDF-test"))
            state = finish()
            self.assertIn("p.6", state["reason"])
            self.assertEqual(state["completed_pages"], 5)
            launch.assert_not_called()
            original = scores.root / request["job"] / "original"
            original.write_bytes(b"%PDF-different")
            with self.assertRaises(music.Problem):
                call("retry", serial=state["serial"], best=None)
            original.write_bytes(b"%PDF-test")
            retry = True
            visits.clear()
            call("retry", serial=state["serial"], best=None)
            state = finish()
            self.assertEqual(visits, [[6], [7, 8], [9, 10, 11, 12], [13]])
            self.assertEqual(state["completed_pages"], 13)
            self.assertEqual(state["measures"], 13)
            launch.assert_called_once()
            root = pipeline.score(original.parent / "2" / "r0")
            self.assertEqual([int(m.get("number")) for m in root.findall("part/measure")], list(range(1, 14)))

    def test_review_bisects_context_overflow_and_resumes_without_default_caps(self):
        state = {"choices": {}, "best": "r0", "holds": [], "checked": [1, 2, 3, 4], "calls": 1}
        bars = [{"issues": []} for _ in range(60)]
        visited = []

        def infer(service, pairs, *args):
            indices = [i for i, *_ in pairs]
            if len(indices) > 2:
                return [], "入力枠不足"
            visited.extend(indices)
            return [], ""

        with (
            patch.dict(os.environ, {"QWEN_SCORE_SECONDS": "", "QWEN_SCORE_INFERENCES": ""}),
            patch.object(review, "infer", infer),
            patch.object(pipeline, "crop", return_value=None),
        ):
            p = pipeline.Pipeline(None, self.home, state, state.update, threading.Event(), None)
            self.assertEqual(p.check(), float("inf"))
            p.features = lambda *_: [(1, 1)] * len(bars)
            with patch.object(pipeline.compare, "evidence", return_value=[]):
                with patch.dict(os.environ, {"QWEN_SCORE_INFERENCES": "3"}):
                    p.audit(bars)
                self.assertEqual(state["unchecked"], 52)
                p.audit(bars)
            self.assertEqual(visited, list(range(4, 60)))
            self.assertEqual(state["calls"], 29)
            self.assertEqual(state["unchecked"], 0)
