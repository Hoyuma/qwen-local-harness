"""Synthetic input only. No personal scores, models or desktop needed."""

import base64
import io
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from qwen_local_harness.console.data import Sources
from qwen_local_harness.service import Service


def ident():
    return uuid.uuid4().hex


def image_url(color="white"):
    stream = io.BytesIO()
    Image.new("L", (640, 480), color).save(stream, "PNG")
    return "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode()


XML = b"""<score-partwise><part-list/><part id="A"><measure number="9">
<attributes><divisions>2</divisions><time><beats>4</beats><beat-type>4</beat-type></time></attributes>
<note><pitch><step>D</step><octave>4</octave></pitch><duration>8</duration><type>whole</type></note>
</measure></part></score-partwise>"""


class ScoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.service = Service(Sources(self.home), 18787)
        self.request = {
            "chat": ident(),
            "tab": ident(),
            "job": ident(),
            "temporary": False,
            "mode": "ask",
            "prompt": "この楽譜を打ち込んで！",
            "url": image_url(),
            "pages": "",
        }

    def test_image_chat_never_offers_tools(self):
        with patch.object(self.service, "generate") as gen:
            self.service.agent_step(
                {},
                {
                    "settings": {"mode": "full", "web": True, "allow": [], "folder": None},
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "image_url", "image_url": {"url": image_url()}}],
                        }
                    ],
                },
            )
            self.assertEqual(gen.call_args.args[5:7], ([], []))

    def call(self, action, **kw):
        return self.service.scores.control("session", dict(self.request, action=action, **kw))

    def finish(self):
        for _ in range(300):
            state = self.call("status")
            if not state["busy"]:
                return state
            time.sleep(0.02)
        self.fail("job did not finish")

    def test_attachment_to_one_open(self):
        from qwen_local_harness.scores import adapters

        def render(folder, *args):
            (folder / "score.mscz").write_bytes(b"mock")
            return [Image.new("L", (640, 480), 255)]

        with (
            patch.object(adapters, "recognize", return_value=XML) as omr,
            patch.object(adapters, "render", side_effect=render) as drawing,
            patch.object(adapters, "launch") as opened,
        ):
            self.call("start")
            self.call("start")
            state = self.finish()
            self.assertEqual(state["best"], "r0", state)
            self.assertEqual(state["measures"], 1)
            self.call("start")
            self.assertEqual((omr.call_count, drawing.call_count, opened.call_count), (1, 1, 1))
            for fields in [
                {"url": image_url("black")},
                {"pages": "2"},
                {"chat": ident()},
                {"tab": ident()},
                {"mode": "off"},
            ]:
                with self.assertRaises(ValueError):
                    self.call("start", **fields)

    def test_narrow_intent_and_modes(self):
        from qwen_local_harness.scores import intent

        for yes in (
            "打ち込んで",
            "MuseScore に 打ち込んで。",
            "この楽譜を打ちこんで！",
            "うちこんでください",
        ):
            self.assertTrue(intent(yes))
        for no in (
            "",
            "この画像は？",
            "打ち込んでほしくない",
            "『打ち込んで』とは？",
            "打ち込み方を教えて",
            "AI:打ち込んで",
        ):
            with self.assertRaises(ValueError):
                self.call("start", prompt=no)
        for mode in ("off", "read", "unknown"):
            with self.assertRaises(ValueError):
                self.call("start", mode=mode)
        self.assertFalse(self.service.scores.root.exists())

    def test_console_origin_session_and_csrf(self):
        from starlette.testclient import TestClient

        from qwen_local_harness.console.app import Console, create_app

        c = Console(8090, self.service.sources)
        c.service = self.service
        web = TestClient(create_app(c), base_url=c.origin)
        headers = {"Origin": c.origin, "X-Qwen-Console": "login"}
        payload = {"op": "score", "action": "diagnose", "mode": "ask"}
        self.assertEqual(web.post("/api/control", headers=headers, json=payload).status_code, 401)
        token = web.post("/login", headers=headers, json={"key": c.new_key()}).json()["csrf"]
        self.assertEqual(web.post("/api/control", headers=headers, json=payload).status_code, 403)
        headers["X-Qwen-Console"] = token
        with patch("qwen_local_harness.scores.adapters.diagnose", return_value={"pdf": True}):
            self.assertTrue(web.post("/api/control", headers=headers, json=payload).json()["pdf"])
            headers["Origin"] = "https://invalid.example"
            self.assertEqual(web.post("/api/control", headers=headers, json=payload).status_code, 403)
        with self.assertRaises(ValueError):
            self.service.agent_step({}, payload)

    def test_cancel_late_omr_retry_and_stale_operation(self):
        from threading import Event

        from qwen_local_harness.scores import adapters

        stop, entered = Event(), Event()

        def delayed(*args):
            entered.set()
            stop.wait(4)
            return XML

        with (
            patch.object(adapters, "recognize", side_effect=delayed),
            patch.object(adapters, "launch") as gui,
        ):
            state = self.call("start", button=True, prompt="")
            self.assertTrue(entered.wait(5))
            self.call("cancel", attempt=state["attempt"], operation=state["operation"])
            stop.set()
            result = self.finish()
            self.assertEqual(result["stage"], "中断")
            self.assertIsNone(result["best"])
            with self.assertRaises(ValueError):
                self.call("cancel", attempt=1, operation=state["operation"])
            gui.assert_not_called()
        with patch.object(adapters, "recognize", side_effect=ValueError("private diagnostic")):
            self.call("retry", serial=result["serial"], best=None)
            result = self.finish()
            self.assertEqual(result["attempt"], 2)
            self.assertNotIn("private", str(result))

    def test_invalid_input_and_ranges(self):
        from qwen_local_harness.scores import raster, upload

        for url in ("", "file:///a", "https://x", "data:image/png;base64,AAAA", "data:image/jpeg;base64,"):
            with self.assertRaises(ValueError):
                upload({"url": url})
        self.assertEqual(list(raster.selection("2", 2)), [2])
        self.assertEqual(list(raster.selection("", 2)), [1, 2])
        for value in ("0", "2-1", "../3", "1-13", "3-4"):
            with self.assertRaises(ValueError):
                raster.selection(value, 3)
        for url in ("data:application/pdf;base64,JVBERi0x", "data:image/png;base64,iVBORw0KGgo="):
            with patch("qwen_local_harness.scores.adapters.launch") as gui:
                self.request.update(job=ident(), url=url)
                self.call("start")
                self.assertEqual(self.finish()["stage"], "失敗")
                gui.assert_not_called()

    def test_restart_does_not_relaunch_or_accept_another_tab(self):
        import json

        from qwen_local_harness.scores import Scores, adapters

        with (
            patch.object(adapters, "recognize", return_value=XML),
            patch.object(adapters, "render", return_value=[]),
            patch.object(adapters, "launch") as gui,
        ):
            self.call("start")
            result = self.finish()
            self.assertEqual(gui.call_count, 1)
            for kw in ({"tab": ident()}, {"chat": ident()}, {"mode": "full"}, {"temporary": True}):
                with self.assertRaises(ValueError):
                    self.call("status", **kw)
            job = self.request["job"]
            self.service.sql(
                "INSERT INTO chats VALUES(?,?,?)",
                self.request["chat"],
                0,
                json.dumps({"turns": [{"score": job}]}),
            )
            self.service.scores = Scores(self.service)
            self.request.update(tab=ident())
            with self.assertRaises(ValueError):
                self.call("status")
            restored = self.call("restore")
            self.assertEqual(restored["best"], "r0")
            with self.assertRaises(ValueError):
                self.call("open", serial=result["serial"], best="r0")
            self.assertEqual(gui.call_count, 1)
            edits = self.home / ".scores/edits"
            edits.mkdir()
            (edits / "saved.mscz").write_bytes(b"mine")
            self.call("delete", serial=restored["serial"], best="r0")
            self.assertFalse((self.home / ".scores" / job).exists())
            self.assertTrue((edits / "saved.mscz").is_file())


class MusicTests(unittest.TestCase):
    def test_container_and_external_references(self):
        import zipfile

        from qwen_local_harness.scores.music import parse, read_score

        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "book.mxl"
            for name in ("nested/part.xml", "../part.xml", "/part.xml", "D:bad"):
                with zipfile.ZipFile(file, "w") as z:
                    z.writestr(
                        "META-INF/container.xml",
                        f'<container><rootfiles><rootfile full-path="{name}"/></rootfiles></container>',
                    )
                    z.writestr(name, XML)
                if name.startswith("nested"):
                    self.assertIn(b"score-partwise", read_score(file))
                else:
                    with self.assertRaises(ValueError):
                        read_score(file)
        for raw in (
            b'<!DOCTYPE foo [<!ENTITY x "123">]><foo/>',
            b"<script/>",
            b'<foo href="http://x"/>',
            b"<score-partwise><credit-image/></score-partwise>",
            b'<!DOCTYPE foo SYSTEM "file:///a"><foo/>',
        ):
            with self.assertRaises(ValueError):
                parse(raw)

    def test_proposals_and_immutable_scope(self):
        import json

        from qwen_local_harness.scores import music, review

        root = music.parse(XML)
        bars = music.inspect(root)
        i, p = review.correction("1小節目はレ♯", bars, "r0")
        new = music.apply(root, bars, i, p)
        self.assertEqual(music.inspect(root), bars)
        self.assertEqual(new.findtext(".//accidental"), "sharp")
        for kw in (
            {"before": "C5"},
            {"after": "../a"},
            {"voice": "2"},
            {"revision": "r1"},
            {"part": "B"},
            {"event_id": "n2"},
            {"action": "run_command"},
            {"extra": "file"},
            {"measure_index": True},
        ):
            with self.assertRaises(ValueError):
                music.proposal(json.dumps(dict(p, **kw)), "r0", bars[0])
        with self.assertRaises(ValueError):
            music.proposal("invalid", "r0", bars[0])
        with self.assertRaises(ValueError):
            music.apply(root, bars, i, dict(p, action="set_duration", before="4", after="2"))

    def test_polyphony_pickup_tuplets_meter_changes_and_ties(self):
        from qwen_local_harness.scores.music import inspect, parse

        raw = (
            b"""<score-partwise><part id="P">
        <measure number="0" implicit="yes"><attributes><divisions>3</divisions><time><beats>4</beats><beat-type>4</beat-type></time></attributes>
        <note><rest/><duration>3</duration></note></measure>
        <measure number="1"><attributes><key><fifths>-2</fifths></key><clef><sign>F</sign><line>4</line></clef>
        <time><beats>6</beats><beat-type>8</beat-type></time></attributes>
        <note><grace/><rest/></note><note><rest/><duration>9</duration><type>half</type><dot/></note>
        <note><chord/><rest/><duration>9</duration><tie type="start"/><notations><slur type="start"/></notations></note>
        <backup><duration>9</duration></backup><forward><duration>6</duration></forward>"""
            + b"""
        <note><rest/><duration>1</duration><voice>2</voice><type>eighth</type>
        <time-modification><actual-notes>3</actual-notes><normal-notes>2</normal-notes></time-modification></note>"""
            * 3
            + b"""
        <barline><repeat direction="backward"/></barline></measure>
        <measure number="2"><attributes><measure-style><multiple-rest>4</multiple-rest></measure-style></attributes>
        <note><rest measure="yes"/><duration>9</duration></note></measure></part></score-partwise>"""
        )
        bars = inspect(parse(raw))
        self.assertFalse(bars[0]["issues"])
        self.assertEqual(bars[1]["events"][-1]["start"], "8/3")
        self.assertTrue(bars[1]["complex"] and bars[2]["complex"])
        self.assertEqual(bars[1]["clef"], "F4")
        self.assertEqual(bars[1]["key"], "-2")
        self.assertFalse(any("拍数" in str(b["issues"]) or "音価" in str(b["issues"]) for b in bars))

    def test_model_unavailable_or_malformed(self):
        from unittest.mock import Mock

        from qwen_local_harness.scores import music, review
        from qwen_local_harness.service import response

        service = Mock()
        service.sources.config.return_value = ({"host": "127.0.0.1"}, None)
        pairs = [(0, Image.new("L", (200, 192)), Image.new("L", (220, 192)))]

        def run():
            return review.infer(service, pairs, music.inspect(music.parse(XML)), "r0", lambda: None)

        with patch.object(review.runtime, "props") as props:
            props.return_value = {"vision": False}
            self.assertEqual(run(), ([], "画像非対応"))
            service.generate.assert_not_called()
            props.return_value = {"vision": True, "n_ctx": 65536}
            service.generate.return_value = response("context_length_exceeded", 413)
            self.assertEqual(run(), ([], "入力枠不足"))
            for bad in (
                "{",
                "{}",
                '{"action":"run_command","path":"x"}',
                '{"decision":"pass","decision":"pass"}',
            ):
                service.generate.return_value = response("completed", choices=[{"message": {"content": bad}}])
                self.assertTrue(run()[1])
            self.assertNotIn("tools", service.generate.call_args.kwargs)

    def test_staff_layout_independent_of_page_break(self):
        from PIL import ImageDraw

        from qwen_local_harness.scores.compare import locate

        def staff(lines):
            page = Image.new("L", (1000, 800), 255)
            pen = ImageDraw.Draw(page)
            for y in lines:
                for n in range(5):
                    pen.line((40, y + n * 16, 960, y + n * 16), 0, 2)
                for x in [40, 500, 960]:
                    pen.line((x, y, x, y + 64), 0, 2)
            return [im.size for _, im in locate(page)]

        self.assertEqual(len(staff([100, 400])), 4)
        self.assertEqual(staff([100, 400]), staff([140]) + staff([280]))

    def test_no_evidence_no_automatic_change(self):
        from qwen_local_harness.scores.compare import evidence

        bar = {
            "key": "0",
            "issues": [],
            "events": [{"pitch": "G4", "accidental": "", "alter": "0", "duration": "1"}],
        }
        a = [(104, "filled", True)]
        b = [(104, "filled", False)]
        self.assertFalse(list(evidence(bar, None, b)))
        self.assertFalse(list(evidence(bar, b, b)))
        self.assertEqual(next(iter(evidence(bar, a, b)))[1], "set_alter")
        bar["events"] *= 2
        self.assertFalse(list(evidence(bar, a, b)))

    def test_no_output_success_multiple_scores_and_missing_page(self):
        import zipfile

        from qwen_local_harness.scores import adapters

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(adapters, "executable", return_value="tool"),
            patch.object(adapters, "run", return_value=0) as run,
        ):
            path = Path(tmp).resolve()
            with self.assertRaises(ValueError):
                adapters.render(path, {}, lambda: None)

            def make(count):
                def fake(*args):
                    output = path / "omr"
                    with zipfile.ZipFile(output / "book.omr", "w") as archive:
                        archive.writestr(
                            "book.xml",
                            '<book><sheet number="1"><steps>PAGE</steps></sheet><score><page sheet-number="1"/></score></book>',
                        )
                    for i in range(count):
                        (output / f"{i}.musicxml").write_bytes(XML)
                    return 0

                return fake

            import shutil

            for i in range(2):
                Image.new("L", (200, 200), 255).save(path / f"p{i}.png")
            for count in (0, 1, 2):
                run.side_effect = make(count)
                with self.assertRaises(ValueError):
                    adapters.recognize(path, [{}, {}], {}, lambda: None)
                shutil.rmtree(path / "omr")

    def test_markup_and_assets_bundled(self):
        from importlib.resources import files

        static = files("qwen_local_harness.console") / "static"
        self.assertTrue((static / "score.js").is_file())
        self.assertIn('from "./score.js"', (static / "app.js").read_text(encoding="utf8"))
        self.assertTrue((files("qwen_local_harness.scores") / "raster.py").is_file())


def synthetic(sharp):
    from PIL import ImageDraw

    im = Image.new("L", (580, 260), 255)
    pen = ImageDraw.Draw(im)
    for y in range(96, 161, 16):
        pen.line((20, y, 560, y), 0, 2)
    for x in (20, 560):
        pen.line((x, 96, x, 160), 0, 2)
    pen.ellipse((99, 144, 119, 160), fill=0)
    pen.line((118, 98, 118, 152), 0, 2)
    if sharp:
        for x in (84, 92):
            pen.line((x, 133, x, 171), 0, 2)
        for y in (145, 157):
            pen.line((80, y + 2, 96, y - 2), 0, 3)
    return im


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.service = Service(Sources(self.home), 18787)
        self.req = {
            "job": ident(),
            "chat": ident(),
            "tab": ident(),
            "mode": "ask",
            "temporary": False,
            "prompt": "打ち込んで",
        }
        self.raw = (
            XML.replace(b"<beats>4", b"<beats>1")
            .replace(b"<duration>8", b"<duration>2")
            .replace(b"whole", b"quarter")
        )
        self.bad_render = False

    def request(self, action, state=None, **kw):
        payload = dict(self.req, action=action, **kw)
        if state:
            payload.update(best=state["best"], serial=state["serial"])
        return self.service.scores.control("test", payload)

    def finish(self):
        for _ in range(300):
            state = self.request("status")
            if not state["busy"]:
                return state
            time.sleep(0.02)
        self.fail("job did not finish")

    def render(self, folder, *args):
        data = (folder / "score.musicxml").read_bytes()
        if self.bad_render and folder.name != "r0":
            (folder / "score.musicxml").write_bytes(data.replace(b"<octave>4", b"<octave>5"))
        return [synthetic(b"sharp" in data)]

    def start(self, sharp):
        from qwen_local_harness.scores import adapters

        buf = io.BytesIO()
        synthetic(sharp).save(buf, format="PNG")
        self.enterContext(patch.object(adapters, "recognize", return_value=self.raw))
        self.enterContext(patch.object(adapters, "render", side_effect=self.render))
        self.opened = self.enterContext(patch.object(adapters, "launch"))
        self.request("start", url="data:image/png;base64," + base64.b64encode(buf.getvalue()).decode())
        return self.finish()

    def test_independent_library_restore_and_temporary_isolation(self):
        from qwen_local_harness.scores import Scores

        self.req.update(standalone=True, chat=self.req["job"], button=True)
        self.start(False)
        self.assertEqual(self.service.sql("SELECT id FROM chats"), [])
        self.assertEqual(self.request("library")["jobs"][0]["job"], self.req["job"])
        with self.assertRaises(ValueError):
            self.request("status", standalone=False)
        with self.assertRaises(ValueError):
            self.request("restore", tab=ident())
        self.service.scores = Scores(self.service)
        with self.assertRaises(ValueError):
            self.request("status")
        self.assertEqual(self.request("restore")["best"], "r0")
        job = ident()
        self.req.update(temporary=True, job=job, chat=job)
        self.start(False)
        self.assertEqual(len(self.request("library")["jobs"]), 2)
        self.assertEqual(len(self.request("library", tab=ident())["jobs"]), 1)
        self.service.scores = Scores(self.service)
        with self.assertRaises(ValueError):
            self.request("restore")
        self.assertEqual(len(self.request("library")["jobs"]), 1)

    def test_overlay_persists_only_positions_with_revision_and_digest(self):
        import hashlib
        import json
        import zipfile

        self.raw = self.raw.replace(b"<note>", b'<direction placement="above"><direction-type>'
                                    b'<words>Solo</words></direction-type></direction><note>')
        result = self.start(False)
        self.assertFalse(self.request("library")["jobs"])
        overlay = self.request("overlay", result, index=0)
        self.assertTrue(overlay["image"])
        entry = overlay["intervals"][0]
        self.assertEqual(entry["region"]["page"], 1)
        note, mark = entry["points"]
        self.assertEqual(mark["text"], "Solo")
        note.update(u=0.173, text="E3")
        mark.update(v=-3.6)
        entry["region"]["w"] = 0.7
        for key, bad in (("u", -1), ("v", float("nan")), ("id", "n9")):
            with patch.dict(note, {key: bad}), self.assertRaises(ValueError):
                self.request("overlay_save", result, token=overlay["token"], changes=[entry])
        with patch.dict(entry["region"], {"w": 1}), self.assertRaises(ValueError):
            self.request("overlay_save", result, token=overlay["token"], changes=[entry])
        saved = self.request("overlay_save", result, token=overlay["token"], changes=[entry])
        with self.assertRaises(ValueError):
            self.request("overlay_save", result, token=overlay["token"], changes=[entry])
        with self.assertRaises(ValueError):
            self.request("overlay", dict(result, serial=0), index=0)
        with self.assertRaises(ValueError):
            self.request("overlay", result, index=1)
        restored = self.request("overlay", result, index=0)["intervals"][0]
        self.assertEqual(restored["points"][0]["text"], "D4")
        self.assertEqual(restored["points"][0]["u"], 0.173)
        self.assertEqual(restored["points"][1]["v"], -3.6)
        self.assertEqual(restored["region"]["w"], 0.7)
        data = self.request("overlay_export", result, token=saved["token"])
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(data["zip"]))) as archive:
            doc = json.loads(archive.read("alignment.json"))
            self.assertEqual(doc["intervals"], [restored])
            self.assertEqual(doc["musicxmlSha256"], hashlib.sha256(archive.read("score.musicxml")).hexdigest())
        xml = self.home / ".scores" / self.req["job"] / "1/r0/score.musicxml"
        xml.write_bytes(xml.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            self.request("overlay_export", result, token=saved["token"])

    def test_visual_corroboration_and_undo(self):
        result = self.start(True)
        self.assertEqual(result["automatic"], 1, result)
        self.request("undo", result)
        state = self.finish()
        self.assertEqual(state["best"], "r0")
        with self.assertRaises(ValueError):
            self.request("open", result)
        self.assertEqual(self.opened.call_count, 1)

    def test_changed_candidate_never_replaces_good_revision(self):
        self.bad_render = True
        result = self.start(True)
        self.assertEqual(result["best"], "r0")
        self.assertEqual(len(result["rejected"]), 1)
        self.assertEqual(self.opened.call_count, 1)

    def test_model_alone_is_insufficient_then_manual_adoption(self):
        from qwen_local_harness.scores import music, review

        bar = music.inspect(music.parse(self.raw))[0]
        suggestion = review.propose(bar, "r0", bar["events"][0], "set_alter", 0, 1, "テスト")
        with patch.object(review, "infer", return_value=([(0, suggestion)], "")):
            s = self.start(False)
        self.assertEqual(s["best"], "r0")
        self.assertEqual(len(s["rejected"]), 1)
        s = self.request("defer", s, item=0)
        self.assertTrue(s["holds"][0]["deferred"])
        s = self.request("keep", s, item=0)
        self.assertFalse(s["holds"])
        s = self.request("correct", s, text="1小節目の先頭はレ♯")
        self.request("apply", s, item=0)
        result = self.finish()
        self.assertEqual(result["accepted"], 1, result)
        self.assertEqual(result["automatic"], 0)
        self.assertNotIn(1, result["checked"])
        with self.assertRaises(ValueError):
            self.request("apply", s, item=0)
        self.assertEqual(self.opened.call_count, 1)

    def test_process_deadline(self):
        import sys

        from qwen_local_harness.scores import adapters

        with self.assertRaisesRegex(ValueError, "タイムアウト"):
            adapters.run([sys.executable, "-c", "import time; time.sleep(20)"], self.home, lambda: None, 0.1)
