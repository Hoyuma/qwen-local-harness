"""Synthetic page-turn and voice evidence, without invoking an external process."""

import copy
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import courtesy, music, recovery, review, pipeline
from score_complex import counts, study


def staff(width):
    image = Image.new("L", (width, 192), 255)
    pen = ImageDraw.Draw(image)
    for y in range(64, 129, 16):
        pen.line((0, y, width, y), 0, 2)
    return image


def headers():
    tail, opening = staff(96), staff(320)
    pen = ImageDraw.Draw(tail)
    pen.line((3, 64, 3, 128), 0, 2)
    for x, y in ((14, 83), (34, 60)):
        pen.line((x, y, x, y+40), 0, 2)
        pen.ellipse((x, y+24, x+11, y+40), outline=0, width=3)
    for y in (67, 99):
        pen.rectangle((61, y, 87, y+26), outline=0, width=6)
    pen = ImageDraw.Draw(opening)
    pen.ellipse((5, 67, 43, 120), outline=0, width=5)
    pen.line((6, 53, 6, 110), 0, 4)
    opening.paste(tail.crop((8, 0, 96, 192)), (61, 0))
    pen.ellipse((180, 99, 200, 115), fill=0)
    pen.line((199, 107, 199, 50), 0, 2)
    return tail, opening


def draft():
    root = study()
    part = root.find("part")
    previous = part[7]
    previous.append(ET.fromstring("<attributes><clef><sign>F</sign><line>4</line></clef></attributes>"))
    previous.append(ET.fromstring("<barline><bar-style>light-light</bar-style></barline>"))
    part.insert(8, ET.fromstring('<measure number="9"><attributes><key><fifths>-2</fifths></key></attributes>'
        '<note><pitch><step>A</step><octave>3</octave></pitch><duration>24</duration><type>half</type></note></measure>'))
    for i, measure in enumerate(part, 1):
        measure.set("number", str(i))
    return root


class PageTurn(unittest.TestCase):
    def test_complete_match_including_key_and_no_extra_ink(self):
        tail, opening = headers()
        self.assertTrue(courtesy.same_header(tail, opening))
        for box, color in [((1, 30, 6, 45), 0), ((14, 74, 26, 124), 255),
                           ((52, 71, 54, 89), 0), ((76, 112, 87, 126), 255), ((2, 67, 6, 124), 255)]:
            changed = tail.copy()
            ImageDraw.Draw(changed).rectangle(box, color)
            self.assertFalse(courtesy.same_header(changed, opening))

    def test_key_mismatch_real_music_and_unknown_symbols_are_retained(self):
        for case in ("wrong-key", "unknown", "complete", "pickup", "repeat", "same-page",
                     "two-staves", "backup", "left-barline", "extra-key", "match"):
            root = draft()
            part = root.find("part")
            if case == "wrong-key":
                part[8].find("attributes/key/fifths").text = "-1"
            if case == "unknown":
                ET.SubElement(part[8].find("note"), "notations")
            if case == "complete":
                part[8].find("note/duration").text = "48"
                part[8].find("note/type").text = "whole"
            if case == "pickup":
                part[8].set("implicit", "yes")
            if case == "repeat":
                ET.SubElement(part[7].find("barline"), "repeat", direction="backward")
            if case == "same-page":
                part[9].find("print").set("new-page", "no")
            if case == "two-staves":
                ET.SubElement(part[0].find("attributes"), "staves").text = "2"
            if case == "backup":
                ET.SubElement(ET.SubElement(part[8], "backup"), "duration").text = "48"
            if case == "left-barline":
                part[7].find("barline").set("location", "left")
            if case == "extra-key":
                ET.SubElement(part[8].find("attributes/key"), "fifths").text = "1"
            before = ET.tostring(root)
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                folder = Path(name).resolve()
                source = folder / "source"
                source.mkdir()
                coords = [dict(page=1 if i < 9 else 2, box=[100*i, 0, 100*i+100, 192]) for i in range(17)]
                tail, opening = headers()
                tail.save(source / "bar8.png")
                opening.save(source / "bar9.png")
                for i in range(10, 17):
                    staff(120+i).save(source / f"bar{i}.png")
                got = courtesy.compact(folder, root, coords, lambda: None)
                if case == "match":
                    self.assertEqual(got, [7])
                    self.assertEqual([len(coords), len(part)], [16, 16])
                    self.assertEqual(coords[8]["page"], 2)
                    self.assertIn("courtesy", coords[7])
                    with Image.open(source / "bar8.png") as im:
                        self.assertEqual(im.tobytes(), opening.tobytes())
                    self.assertEqual([b["clef"] for b in music.inspect(root)[7:9]], ["G2", "F4"])
                    self.assertEqual(counts(study(), root)["exact"], 69)
                else:
                    self.assertFalse(got)
                    self.assertEqual(ET.tostring(root), before)
                    self.assertTrue(coords[8]["possible_courtesy"])

    def test_scorer_counts_rests_wrong_missing_extra_and_unread_pages(self):
        ref = study(1)
        self.assertEqual([len(ref.findall(".//"+tag)) for tag in
                          ("rest", "chord", "dot", "time-modification", "tuplet", "backup")], [4, 7, 3, 6, 4, 2])
        self.assertEqual(review.infer(None, [], [], "r0", lambda: None), ([], "モデル未接続"))
        edited = copy.deepcopy(ref)
        m = edited.find("part")[2]
        m.remove(m.findall("note")[0])
        m.insert(0, copy.deepcopy(ref.find("part")[0].find("note")))
        got = counts(ref, edited)
        self.assertEqual((got["wrong"], got["exact"]), (1, 68))
        extra = counts(study(), draft())
        self.assertEqual((extra["extra_measures"], extra["extra"]), (1, 1))
        self.assertEqual(counts(ref, None)["missing"], 69)


class LowerVoice(unittest.TestCase):
    def setUp(self):
        root = study()
        self.m = root.find("part")[4]
        del self.m[-2:]
        self.row = []
        self.image = staff(440)
        pen = ImageDraw.Draw(self.image)
        for index, n in enumerate(self.m.findall("note")):
            ET.SubElement(n, "stem", {"default-y": "20"}).text = "up"
            x, y = 110+index*78, 72+index*8
            self.row.append(("head", "NOTEHEAD_BLACK", str(index-3), None, x, y, 21))
            pen.ellipse((x-10, y-8, x+10, y+8), fill=0)
            pen.line((x+9, y, x+9, y-50), 0, 2)
        pen.ellipse((98, 120, 122, 136), fill=0)
        pen.ellipse((105, 122, 115, 134), fill=255)
        self.bar = music.inspect(root)[4]

    def test_voice_is_added_only_to_new_import_with_validated_render(self):
        args = [self.m], [self.bar], 0, [self.row], lambda _: self.image
        self.assertFalse(recovery.replacements(*args))
        self.assertFalse(recovery.replacements(*args, new_import=True, held={0}))
        out = recovery.replacements(*args, new_import=True)[0]
        self.assertEqual(len(self.m.findall("note")), 4)
        self.assertEqual(out.findtext("backup/duration"), "48")
        self.assertEqual((out[-1].findtext("voice"), music.pitch(out[-1])), ("2", "E4"))
        upper = "".join(f"<Chord><durationType>quarter</durationType><Note><pitch>{p}</pitch></Note></Chord>"
                        for p in (76, 74, 73, 71))
        native = ET.fromstring(f"<Measure><voice>{upper}</voice><voice><Chord><durationType>whole</durationType>"
                               "<Note><pitch>64</pitch></Note></Chord></voice></Measure>")
        recovery.verify_bass(out, native, self.bar, self.image, self.image)
        with self.assertRaises(music.Problem):
            recovery.verify_bass(out, native, self.bar, self.image, staff(320))
        for voice, tag in [(0, "durationType"), (1, "durationType"), (1, "dots"), (0, "duration"), (0, "Tuplet")]:
            wrong = copy.deepcopy(native)
            chord = wrong.findall("voice")[voice].find("Chord")
            if tag == "durationType":
                chord.find(tag).text = "eighth"
            else:
                ET.SubElement(chord, tag).text = "1"
            with self.assertRaises(music.Problem):
                recovery.verify_bass(out, wrong, self.bar, self.image, self.image)

    def test_resume_has_no_permission_to_insert_a_second_voice(self):
        with tempfile.TemporaryDirectory() as name:
            state = dict(choices={}, best="r0", notes_audited=False, holds=[], calls=0)
            pipe = pipeline.Pipeline(None, Path(name), state, state.update, Event(), None)
            with (patch.object(pipe, "recover", return_value=[]) as recover,
                  patch.object(pipeline, "score", return_value=study())):
                pipe.work("resume")
                self.assertFalse(recover.call_args.kwargs["new_import"])

    def test_no_whole_with_stem_dot_missing_graph_or_protected_pitch(self):
        for case in ("stem", "dot", "filled", "graph", "key", "protected"):
            im = self.image.copy()
            bar = dict(self.bar)
            row = list(self.row)
            pen = ImageDraw.Draw(im)
            if case == "stem":
                pen.line((99, 128, 99, 173), 0, 2)
            elif case == "dot":
                pen.ellipse((129, 118, 133, 122), fill=0)
            elif case == "filled":
                pen.ellipse((101, 122, 119, 134), fill=0)
            elif case == "graph":
                row.pop()
            elif case == "key":
                bar["key"] = "-2"
            else:
                bar["protected_pitch"] = True
            with self.subTest(case=case), self.assertRaises(music.Problem):
                recovery.sustained_bass(self.m, bar, row, im)
