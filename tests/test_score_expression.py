"""Synthetic, independently generated expression controls. No user score or model."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import directed, expression, music, pipeline, proof, raster, reader, recovery


def attached(mark="bow", shape="BOW_UP"):
    system = ET.fromstring("""<sheet><system><part><staff/></part><stack left="0" right="204"/>
      <inters/><relations/></system></sheet>""")
    nodes, links = system.find(".//inters"), system.find(".//relations")
    for i, x in enumerate((48, 98, 148)):
        ET.SubElement(nodes, "head-chord", id=f"c{i}")
        h = ET.SubElement(nodes, "head", id=str(i))
        ET.SubElement(h, "bounds", x=str(x-10), y="88", w="20", h="16")
        ET.SubElement(ET.SubElement(links, "relation", source=f"c{i}", target=str(i)), "containment")
    n = ET.SubElement(nodes, mark, id="mark", shape=shape)
    ET.SubElement(n, "bounds", x="90", y="32", w="16", h="22")
    for i in range(3) if mark == "tuplet" else (1,):
        ET.SubElement(ET.SubElement(links, "relation", source=f"c{i}", target="mark"), "chord-"+mark)
    return system


def measure():
    m = ET.fromstring("<measure>"+("<note><pitch><step>B</step><octave>4</octave></pitch>"
                      "<duration>1</duration><notations/></note>")*3+"</measure>")
    native = ET.fromstring("<Measure><voice>"+"<Chord><Note/></Chord>"*3+"</voice></Measure>")
    return m, native


def blank():
    return Image.new("L", (204, 192), 255)


class Expressions(TestCase):
    box = [0, 0, 204, 192]

    def test_visible_only_and_bounded_vocabulary(self):
        page, api = Mock(), Mock()
        page.get_rotation.return_value = 0
        page.get_bbox.return_value = (0, 0, 204, 192)
        txt = page.get_textpage.return_value
        txt.get_charbox.side_effect = lambda j: (j*10+3, 144, j*10+11, 160)
        api.raw.FPDFText_GetTextObject.return_value = 1
        api.raw.FPDFTextObj_GetTextRenderMode.return_value = 0
        original = blank()
        for i in range(12):
            ImageDraw.Draw(original).rectangle((i*10+5, 34, i*10+8, 46), 0)
        page.render.return_value.to_pil.return_value = blank()
        prior = original.tobytes()

        def read(value):
            txt.get_text_range.return_value = value
            txt.count_chars.return_value = len(value)
            data = {}
            self.assertEqual(raster.printed_labels(page, original, 192, 1, data),[])
            return data.get("expressions",[])

        with patch.dict("sys.modules", {"pypdfium2":api}):
            self.assertEqual(read("\ueca5 = 95"),[["quarter=95", 3, 32, 61, 48]])
            self.assertEqual(read("arco"),[["arco", 3, 32, 41, 48]])
            for text in ("private", "non arco", "pizz. meno", "\ueca5 = 98.5", "\ueca5 = 315", "\ue520 \ue522"):
                self.assertFalse(read(text), text)
            page.render.return_value.to_pil.return_value = original
            self.assertFalse(read("arco"))
            page.render.return_value.to_pil.return_value = blank()
            api.raw.FPDFTextObj_GetTextRenderMode.return_value = 3
            self.assertFalse(read("arco"))
        self.assertEqual(original.tobytes(), prior)

    def test_separate_xml_native_and_image_failures_and_wrong_note(self):
        row = expression.graph(attached(),[self.box])[0]
        m, n = measure()
        im = blank()
        ImageDraw.Draw(im).line([(91, 33), (98, 52), (104, 33)], 0, 3)

        def review(render):
            return list(expression.inspect(self.box, row,[], im, render, m, n))

        self.assertIn("上げ弓", review(im)[0])
        tech = ET.SubElement(m[0].find("notations"), "technical")
        ET.SubElement(tech, "up-bow")
        art = ET.SubElement(n[0][1], "Articulation")
        ET.SubElement(art, "subtype").text = "stringsUpBow"
        self.assertIn("MusicXML", review(im)[0])
        m[0].find("notations").remove(tech)
        m[1].find("notations").append(tech)
        self.assertFalse(review(im))
        out = blank()
        out.paste(im.crop((90, 32, 106, 54)), (140, 32))
        self.assertIn("再描画", review(out)[0])
        for top in (-11, 194):
            labels = [["accent", 42, top, 54, top+7]]
            self.assertIn("再描画", list(expression.inspect(self.box, row, labels, im, out, m, n))[0])
        self.assertIn("再描画", review(blank())[0])
        art.find("subtype").text = "stringsDownBow"
        self.assertIn("MuseScore", review(im)[0])

    def test_scanned_arch_not_an_isolated_staccato_or_slur(self):
        sheet = attached("articulation", "STACCATO")
        sheet.find(".//articulation/bounds").attrib.update(x="93", y="43", w="10", h="10")
        row = expression.graph(sheet,[self.box])[0]
        im = blank()
        pen = ImageDraw.Draw(im)
        pen.ellipse((93, 43, 102, 52), 0)
        self.assertFalse(list(expression.signs(self.box, row,[], im)))
        pen.arc((78, 28, 118, 66), 180, 360, 0, 6)
        self.assertEqual([s[0] for s in expression.signs(self.box, row,[], im)],["fermata"])
        pen.rectangle((93, 43, 102, 52), 255)
        self.assertFalse(list(expression.signs(self.box, row,[], im)))

    def test_triplet_requires_three_linked_chords_and_ratio(self):
        sheet = attached("tuplet", "TUPLET_THREE")
        self.assertEqual(expression.graph(sheet,[self.box])[0][1][0][0], "triplet")
        m, n = measure()
        for note in m:
            note.append(ET.fromstring("<time-modification><actual-notes>3</actual-notes>"
                                     "<normal-notes>2</normal-notes></time-modification>"))
        ET.SubElement(m[0].find("notations"), "tuplet", type="start")
        ET.SubElement(m[-1].find("notations"), "tuplet", type="stop")
        n[0].insert(0, ET.fromstring("<Tuplet><actualNotes>3</actualNotes><normalNotes>2</normalNotes>"
                                   "<Number><text>3</text></Number></Tuplet>"))
        self.assertEqual(expression.represented("triplet", m, n, 1), (True, True))
        m[1].find("time-modification/normal-notes").text = "4"
        n.find(".//Number/text").text = "5"
        self.assertEqual(expression.represented("triplet", m, n, 1), (False, False))
        rel = sheet.find(".//relations")
        rel.remove(rel[-1])
        self.assertFalse(expression.graph(sheet,[self.box])[0][1])
        ET.SubElement(sheet.find(".//part"), "staff")
        with self.assertRaises(music.Problem):
            expression.graph(sheet,[self.box])

    def test_dynamic_and_tempo_contradictions_are_not_repaired(self):
        m, n = measure()
        m.insert(0, ET.fromstring("<direction><direction-type><dynamics><mp/></dynamics></direction-type>"
                               "<direction-type><metronome><beat-unit>quarter</beat-unit>"
                               "<per-minute>96</per-minute></metronome></direction-type></direction>"))
        n[0].insert(0, ET.fromstring("<Dynamic><subtype>mp</subtype></Dynamic>"))
        n[0].insert(0, ET.fromstring("<Tempo><tempo>1.6</tempo></Tempo>"))
        prior = ET.tostring(m), ET.tostring(n)
        self.assertEqual(expression.represented("mp", m, n, 0), (True, True))
        self.assertEqual(expression.represented("mf", m, n, 0), (False, False))
        self.assertEqual(expression.represented("quarter=96", m, n, 0), (True, True))
        self.assertEqual(expression.represented("quarter=94", m, n, 0), (False, False))
        self.assertEqual(expression.represented("quarter=96", m, n, 1), (False, False))
        self.assertEqual(expression.represented("mp", m, n, 1), (False, False))
        self.assertEqual(prior, (ET.tostring(m), ET.tostring(n)))

    def test_resume_keeps_deferrals_and_blocks_confirmation_and_focus(self):
        prior = dict(index=0, reason="本人の保留", deferred=True)
        state = dict(choices={}, holds=[prior], best="r0", checked=[1], unchecked=0, measures=1)
        job = pipeline.Pipeline(None, Path.cwd(), state, state.update, Event(), None)
        hold = dict(index=0, reason="上げ弓を確認", expression=True, deferred=True)
        with patch.object(expression, "holds", return_value=[hold]):
            job.recheck_expressions()
            job.recheck_expressions()
        self.assertEqual(state["checked"], [])
        self.assertEqual(state["unchecked"], 1)
        self.assertEqual(state["holds"], [prior, hold])
        for manual in (True, False):
            with self.assertRaisesRegex(music.Problem, "原譜の記号"):
                job.change(0, dict(revision="r0", action="set_pitch"), manual)
        with self.assertRaisesRegex(reader.Incomplete, "原譜の記号"):
            proof.Proof(job, {}).measure(0, [{}])
        focus = directed.Directed(job, {}, dict(start=1, end=1, text="上げ弓を確認"))
        with patch.object(music, "inspect", return_value=[{}]), patch.object(focus, "examine") as examine:
            _, changes, messages = focus.build(ET.Element("score-partwise"))
        examine.assert_not_called()
        self.assertEqual(changes, {})
        self.assertIn("原譜の記号", messages[0])

    def test_legacy_focus_and_new_discrepancy_elsewhere_are_held(self):
        state = dict(choices={}, best="r0", measures=2, checked=[1, 2], holds=[])
        job = pipeline.Pipeline(None, Path.cwd(), state, state.update, Event(), None)
        hold = dict(index=0, reason="上げ弓を確認", expression=True, deferred=True)
        with patch.object(expression, "holds", return_value=[hold]):
            state["focus"] = dict(base="r0", rev="r1", start=1, end=1, changes=[dict(index=0)],
                                  original="original", candidate="candidate")
            with patch.object(directed, "digest", side_effect=["original", "candidate"]):
                with self.assertRaisesRegex(music.Problem, "保留中"):
                    job.work("focus_accept")
            self.assertEqual(state["checked"], [2])
            self.assertEqual(state["unchecked"], 1)
            with self.assertRaises(music.Problem):
                job.work("apply", dict(index=0, proposal=dict(revision="r0", action="set_pitch")))
        with patch.object(expression, "holds", side_effect=[[],[hold]]):
            with self.assertRaisesRegex(music.Problem, "再描画後"):
                expression.guard(job.folder, state, job.check, "r1", {1})
        with patch.object(expression, "holds", return_value=[hold]):
            expression.guard(job.folder, state, job.check, "r1", {1})
            with self.assertRaises(music.Problem):
                expression.guard(job.folder, state, job.check, "r1", {0})

    def test_redraw_must_keep_the_originally_comparable_signs(self):
        sheet = attached()
        im = blank()
        ImageDraw.Draw(im).line([(91, 33), (98, 52), (104, 33)], 0, 3)
        m, native = measure()
        m[1].find("notations").append(ET.fromstring("<technical><up-bow/></technical>"))
        native[0][1].append(ET.fromstring("<Articulation><subtype>stringsUpBow</subtype></Articulation>"))
        root = ET.fromstring("<score-partwise><part/></score-partwise>")
        root.find("part").append(m)
        edition = ET.fromstring("<museScore><Score><Staff/></Score></museScore>")
        edition.find(".//Staff").append(native)
        missing = ET.fromstring(ET.tostring(edition))
        voice = missing.find(".//voice")
        voice.remove(voice[-1])
        state = dict(holds=[], mapped=True, page=[1], best="r0", measures=1)

        def pages(*args, expression_rows):
            expression.collect(0, sheet, [self.box], {}, expression_rows)
            return []

        with (TemporaryDirectory() as d, patch.object(recovery, "pages", side_effect=pages),
              patch.object(pipeline, "score", return_value=root), patch.object(pipeline, "crop", return_value=im)):
            parent = Path(d).resolve()
            (parent/"segments").mkdir()
            for bad in (FileNotFoundError(), ET.ParseError(), ET.Element("museScore"), missing):
                with patch.object(proof, "native", side_effect=[edition, bad]):
                    with self.assertRaisesRegex(music.Problem, "再照合"):
                        expression.guard(parent/"1", state, lambda: None, "r1", {0})
            with patch.object(proof, "native", return_value=edition):
                expression.guard(parent/"1", state, lambda: None, "r1", {0})
