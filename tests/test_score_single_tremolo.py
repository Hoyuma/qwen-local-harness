"""Two printed slashes over one half note. Never erase a disputed chord tone."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import expression, music, pipeline, proof, recovery, single_tremolo


def view(lines=2, *, x=140, y=112, hollow=True, reverse=False, detached=False):
    im = Image.new("L", (210, 192), 255)
    d = ImageDraw.Draw(im)
    d.ellipse((x-19, y-8, x, y+8), 0)
    if hollow:
        d.ellipse((x-16, y-4, x-3, y+4), 255)
    if not detached:
        d.line((x, y-56, x, y), 0, 2)
    for j in range(lines):
        top = y-50 + 13*j
        rise = 8 if not reverse else -8
        d.polygon([(x-9, top+rise), (x+9, top), (x+9, top+7), (x-9, top+7+rise)], 0)
    for rule in range(64, 129, 16):
        d.line((0, rule, 209, rule), 0, 2)
    return im


def graph(*, extra=False):
    root = ET.fromstring("""<sheet><system><part><staff/></part><stack left="0" right="210"/>
    <inters><head-chord id="c"/><head id="h" shape="NOTEHEAD_VOID">
    <bounds x="120" y="104" w="20" h="16"/></head>
    <stem id="s"><bounds x="139" y="56" w="2" h="55"/></stem></inters>
    <relations><relation source="c" target="h"><containment/></relation>
    <relation source="c" target="s"><chord-stem/></relation></relations></system></sheet>""")
    if extra:
        root.find(".//inters").append(ET.fromstring(
            '<head id="x" shape="NOTEHEAD_VOID"><bounds x="123" y="72" w="20" h="16"/></head>'
        ))
        root.find(".//relations").append(ET.fromstring(
            '<relation source="c" target="x"><containment/></relation>'
        ))
    return root


def notes():
    measure = ET.fromstring("""<measure><note><pitch><step>G</step><octave>4</octave></pitch>
    <duration>2</duration><type>half</type><stem>up</stem>
    <notations><ornaments><tremolo type="single">2</tremolo></ornaments></notations></note></measure>""")
    native = ET.fromstring("""<Measure><voice><Chord><durationType>half</durationType>
    <Note><pitch>67</pitch></Note><TremoloSingleChord><subtype>r16</subtype>
    </TremoloSingleChord></Chord></voice></Measure>""")
    return measure, native


class SingleTremolo(unittest.TestCase):
    box = [0, 0, 210, 192]

    def test_stem_two_separate_slashes_and_hollow_head(self):
        for y in (104, 112, 120):
            self.assertEqual(single_tremolo.find(view(y=y)), [(140, y)])
        for im in (view(0), view(1), view(3), view(reverse=True), view(hollow=False), view(detached=True)):
            self.assertFalse(single_tremolo.find(im))
        for area, color in (((137, 75, 139, 84), 0), ((116, 102, 141, 126), 255)):
            im = view()
            im.paste(color, area)
            self.assertFalse(single_tremolo.find(im))

    def test_compare_same_onset_and_never_delete_apparent_chord(self):
        m, n = notes()
        image = view()
        original = (ET.tostring(m), ET.tostring(n), image.tobytes())

        def review(drawing, **kw):
            stems = {}
            expression.graph(graph(**kw), [self.box], stems=stems)
            return list(single_tremolo.inspect(stems[0], image, drawing, m, n))

        self.assertEqual(review(image), [])
        self.assertIn("和音", review(image, extra=True)[0])
        self.assertIn("再描画", review(view(x=80))[0])
        self.assertIn("再描画", review(None)[0])
        self.assertIn("再描画", review(view(1))[0])
        self.assertEqual(original, (ET.tostring(m), ET.tostring(n), image.tobytes()))
        n.find(".//TremoloSingleChord").append(ET.fromstring("<visible>0</visible>"))
        self.assertIn("MuseScore", review(image)[0])
        m, n = notes()
        m.find(".//tremolo").set("type", "start")
        self.assertIn("MusicXML", review(image)[0])
        n.find(".//subtype").text = "r8"
        self.assertIn("MuseScore", review(image)[0])

    def test_third_low_slash_or_invalid_half_note(self):
        im = view()
        ImageDraw.Draw(im).polygon([(131, 99), (149, 93), (149, 98), (131, 104)], 0)
        self.assertFalse(single_tremolo.find(im))
        for path, text in (("note", "<type>quarter</type>"), (".//tremolo", "<other/>")):
            m, n = notes()
            m.find(path).append(ET.fromstring(text))
            self.assertEqual(single_tremolo.represented(m, n, 0, 1), (False, True))
        m, n = notes()
        m.find("note/duration").text = "0"
        self.assertEqual(single_tremolo.represented(m, n, 0, 1), (False, True))
        for path, text in ((".//Chord", "<durationType>quarter</durationType>"),
                           (".//Chord", "<noStem>1</noStem>"), (".//Note", "<TremoloTwoChord/>")):
            m, n = notes()
            n.find(path).append(ET.fromstring(text))
            self.assertEqual(single_tremolo.represented(m, n, 0, 1), (True, False))

    def test_position_and_graph_must_be_unambiguous(self):
        m, n = notes()
        m.insert(0, ET.fromstring("<note><pitch><step>B</step><octave>4</octave></pitch></note>"))
        n[0].insert(0, ET.fromstring("<Chord><Note/></Chord>"))
        point = (1, 2, 1, 140, 112, 50, 250)
        self.assertFalse(list(single_tremolo.inspect([point], view(), view(), m, n)))
        item = m[1].find("notations")
        m[1].remove(item)
        m[0].append(item)
        self.assertIn("MusicXML", list(single_tremolo.inspect([point], view(), view(), m, n))[0])
        self.assertFalse(list(single_tremolo.inspect([point], view(x=110), view(), m, n)))
        sheet = graph()
        sheet.find(".//relations").remove(sheet.find(".//relations")[-1])
        result = {}
        expression.collect(0, sheet, [self.box], {}, result)
        self.assertFalse(result)

    def test_deferral_and_old_offer_guard(self):
        m, n = notes()
        root = ET.fromstring("<score-partwise><part/></score-partwise>")
        root[0].append(m)
        native = ET.fromstring("<museScore><Score><Staff/></Score></museScore>")
        native[0][0].append(n)
        state = {"mapped": True, "best": "r0", "measures": 1, "page": [1], "holds": []}

        def rows(folder, state, check, *, expression_rows):
            expression.collect(0, graph(), [self.box], {}, expression_rows)
            return []

        with (TemporaryDirectory() as d, patch.object(recovery, "pages", side_effect=rows),
              patch.object(pipeline, "score", return_value=root), patch.object(proof, "native", return_value=native)):
            parent = Path(d).resolve()
            (parent/"segments").mkdir()
            f = parent/"1"
            with patch.object(pipeline, "crop", return_value=view()):
                expression.guard(f, state, lambda: None, "r1", {0})
                m.find(".//tremolo").text = "3"
                h = expression.holds(f, state, lambda: None)
                self.assertEqual(len(h), 1)
                self.assertTrue(h[0]["deferred"] and h[0]["expression"])
                with self.assertRaises(music.Problem):
                    expression.guard(f, state, lambda: None, "r1", {0})
                m.find(".//tremolo").text = "2"
            with patch.object(pipeline, "crop", side_effect=[view(), view(), view(), view(0)]):
                with self.assertRaises(music.Problem):
                    expression.guard(f, state, lambda: None, "r1", {0})
