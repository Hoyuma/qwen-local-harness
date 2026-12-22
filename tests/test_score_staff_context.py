"""Synthetic transposing labels and adjacent staves. No inference of sounding pitch."""

import ctypes
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw

from qwen_local_harness.scores import expression, music, pipeline, raster, staff_context as context


def first(*, lower=True):
    note = "<note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration></note>"
    clef = "<attributes><clef><sign>F</sign><line>4</line></clef></attributes>" if lower else ""
    return ET.fromstring(
        "<score-partwise><part><measure><attributes><clef><sign>G</sign><line>2</line></clef></attributes>"
        + note + clef + "</measure><measure>" + note + "</measure></part></score-partwise>"
    )


def staff(sign="", *, small=False):
    image = Image.new("L", (300, 192), 255)
    pen = ImageDraw.Draw(image)
    for y in range(64, 129, 16):
        pen.line((0, y, 299, y), 0, 2)
    if sign == "G":
        pen.ellipse((249, 54, 281, 145) if small else (10, 40, 50, 154), 0)
    if sign == "F":
        pen.ellipse((250, 65, 275, 110) if small else (11, 64, 50, 120), 0)
        x = 279 if small else 54
        for y in (72, 87):
            pen.ellipse((x, y-2, x+4, y+2), 0)
    return image


class StaffContext(unittest.TestCase):
    coords = [{"page": 1, "box": [400, 100, 700, 292]}, {"page": 1, "box": [100, 500, 400, 692]}]
    label = [[130, 180, 380, 204], [415, 140, 455, 254], 10]

    def test_instrument_and_key_required_with_no_free_text(self):
        for text, pitch in (("Clarinet in B-ﬂat \ue0a4", 10), ("F Horn", 5), ("B♭ Trumpet", 10),
                            ("Alto Saxophone in E-flat", 3), ("Clarinet in A", 9), ("クラリネット（B♭）", 10)):
            self.assertEqual(raster.part_span(text)[2], pitch)
        for text in ("Clarinet", "A Clarinet", "Flute in C", "Horn in F concert", "Trumpet solo in B-flat",
                     "B♭", "in A", "private B♭ Trumpet", "B♭ Trumpet 2", "B♭ Trumpet\nnote"):
            self.assertIsNone(raster.part_span(text))

    def test_rendered_text_and_clef_required_with_decoder_restored(self):
        api, page = Mock(), Mock()
        page.get_rotation.return_value = 0
        page.get_bbox.return_value = (0, 0, 360, 192)
        text = page.get_textpage.return_value
        value = "Clarinet in B-flat \ue0a4\r\n\ue050"
        text.count_chars.return_value = len(value)
        text.get_text_range.return_value = value

        def box(i):
            if value[i] == "\ue050":
                return 225, 40, 265, 152
            j = i-1 if i >= value.index("flat")+1 else i
            return j*10+10, 86, j*10+18, 105

        text.get_charbox.side_effect = box
        api.raw.FPDF_BOOL = lambda: ctypes.c_long(1)
        api.raw.FPDFText_GetTextObject.side_effect = lambda _, i: 2 if value[i] == "\ue050" else 1
        api.raw.FPDFTextObj_GetTextRenderMode.return_value = 0
        api.raw.FPDFPageObj_GetIsActive.return_value = True
        art = Image.new("L", (360, 192), 255)
        for j, c in enumerate(value):
            if not c.isspace():
                l, b, r, t = box(j)
                art.paste(0, (l, 192-t, r, 192-b))
        clear = Image.new("L", art.size, 255)
        page.render.return_value.to_pil.return_value = clear

        def run():
            row = {}
            raster.printed_labels(page, art, 192, 1, row)
            self.assertNotIn("Clarinet", json.dumps(row))
            return row.get("transposing_label")

        with patch.dict("sys.modules", {"pypdfium2": api}):
            self.assertEqual(run()[2], 10)
            self.assertEqual([c.args[1] for c in api.raw.FPDFPageObj_SetIsActive.call_args_list], [0, 0, 1, 1])
            page.render.return_value.to_pil.return_value = art.copy()
            self.assertIsNone(run())
            api.raw.FPDFTextObj_GetTextRenderMode.return_value = 3
            self.assertIsNone(run())
            api.raw.FPDFTextObj_GetTextRenderMode.return_value = 0
            api.raw.FPDF_BOOL = lambda: ctypes.c_long(0)
            self.assertIsNone(run())

    def test_only_first_staff_label_and_initial_written_transposition(self):
        root = first()
        page = {"transposing_label": self.label}
        def review():
            before = ET.tostring(root)
            result = list(context.holds(root, [page], self.coords, lambda i: staff(), lambda i: staff(), lambda: None))
            self.assertEqual(before, ET.tostring(root))
            return result
        self.assertEqual(review(), [(0, context.PART), (1, context.PART)])
        page["transposing_label"] = [[100, 50, 380, 74], self.label[1], 10]
        self.assertFalse(review())
        page["transposing_label"] = self.label
        tr = ET.SubElement(root.find("part/measure/attributes"), "transpose", number="1")
        number = ET.SubElement(tr, "chromatic")
        for text in ("-2", "-2.0", "+10", " -2 ", "-14"):
            number.text = text
            self.assertFalse(review(), text)
        for text in ("0", "-1", "⁴", "1.5", "--2", "NaN"):
            number.text = text
            self.assertEqual(review(), [(0, context.PART), (1, context.PART)])
        number.text = "-2"
        ET.SubElement(tr, "double")
        self.assertEqual(review(), [(0, context.PART), (1, context.PART)])

    def test_both_sides_of_break_even_if_clef_missing_from_xml(self):
        def review(source, rendered, root=None, coords=None):
            return list(context.holds(root if root is not None else first(), [{}], coords or self.coords,
                                      source.__getitem__, rendered.__getitem__, lambda: None))
        pair = [(0, context.EDGE), (1, context.EDGE)]
        old = [staff("F", small=True), staff("F")]
        self.assertFalse(review(old, old))
        self.assertEqual(review(old, [staff(), staff("F")]), pair)
        self.assertEqual(review(old, [old[0], staff("G")]), pair)
        self.assertEqual(review(old, [old[0], staff("G")], first(lower=False)), pair)
        page = [self.coords[0], dict(page=2, box=[20, 100, 320, 292])]
        self.assertEqual(review(old, [staff(), staff("G")], coords=page), pair)
        self.assertFalse(review(old, [staff(), staff("G")], coords=[self.coords[0], self.coords[0]]))
        self.assertFalse(review([staff(), staff()], [staff(), staff()], first(lower=False)))

    def test_transposition_scope_across_silence_and_new_declaration(self):
        root = first(lower=False)
        part = root.find("part")
        part.insert(1, ET.fromstring("<measure><note><rest/><duration>1</duration></note></measure>"))
        part.append(ET.fromstring('<measure><attributes><transpose number=" +01 ">'
                                  '<chromatic>-2.0</chromatic></transpose></attributes></measure>'))
        part.append(first().find("part/measure"))
        actual = context.holds(root, [{"transposing_label": self.label}], [self.coords[0]]*5,
                               lambda i: staff(), lambda i: staff(), lambda: None)
        self.assertEqual(list(actual), [(0, context.PART), (2, context.PART)])

    def test_a_mid_bar_change_cannot_release_unrelated_notes(self):
        def scope(body):
            root = first(lower=False)
            middle = ET.fromstring("<measure>"+body+"</measure>")
            root.find("part").insert(1, middle)
            return list(context.holds(root, [{"transposing_label": self.label}], [self.coords[0]]*3,
                                       lambda i: staff(), lambda i: staff(), lambda: None))
        ok = "<attributes><transpose><chromatic>-2</chromatic></transpose></attributes>"
        other = ok.replace("-2", "0")
        sound = "<note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration></note>"
        self.assertEqual(scope("<note><rest/><duration>1</duration></note>"+ok), [(0, context.PART)])
        self.assertEqual(scope(sound+ok+sound), [(0, context.PART), (1, context.PART)])
        self.assertEqual(scope(ok+sound+other+sound), [(i, context.PART) for i in range(3)])

    def test_backup_and_staff_do_not_inherit_a_future_shift(self):
        rest = "<note><rest/><duration>1</duration></note>"
        note = "<note><pitch><step>C</step><octave>4</octave></pitch><duration>1</duration><staff>1</staff></note>"
        ok = '<attributes><transpose number="1"><chromatic>-2</chromatic></transpose></attributes>'
        wrong = ok.replace("-2", "0")
        rewind = "<backup><duration>2</duration></backup>"
        def affected(body):
            part = first().find("part")
            part.insert(1, ET.fromstring("<measure>"+body+"</measure>"))
            return list(context.sounding_scope(list(part), 10, lambda: None))
        self.assertEqual(affected(rest+ok+rest+rewind+note+rest), [1])
        self.assertEqual(affected(ok+rest+wrong+rest+rewind+note+rest), [2])
        self.assertEqual(affected(ok+note.replace("1</staff>", "2</staff>")), [1])

    def test_only_initial_clef_review_can_coexist_with_a_stable_part_hold(self):
        part = dict(index=2, expression=True, deferred=True, reason=context.PART)
        edge = dict(part, reason=context.EDGE)
        def verify(prior, after, *, clef_review=True, **state):
            original = dict(dict(holds=[], initial='r0', best='r0'), **state)
            with patch.object(expression, 'holds', side_effect=[prior, after]):
                expression.guard(None, original, lambda: None, 'r1', {2}, clef_review=clef_review)
        verify([part], [part])
        for before, after in (([], [part]), ([part], []), ([part], [part, edge]),
                              ([part, edge], [part]), ([edge], [edge])):
            with self.assertRaises(music.Problem):
                verify(before, after)
        for settings in (dict(clef_review=False), dict(holds=[part]), dict(history=[{}]),
                         dict(operation='resume'), dict(operation='recheck'), dict(best='r2'),
                         dict(notes_audited=True), dict(checked=[1]), dict(pending=[2]),
                         dict(holds=[dict(index=0, scope='score')])):
            with self.assertRaises(music.Problem):
                verify([part], [part], **settings)

    def test_pending_label_survives_switch_and_undo_without_another_read(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve()
            for version in ('r0', 'r1'):
                (folder/version).mkdir()
                (folder/version/'score.musicxml').write_bytes(ET.tostring(first()))
            state = dict(measures=2, initial='r0', best='r0', history=[], holds=[], checked=[],
                         unchecked=2, mapped=True, choices={})
            job = pipeline.Pipeline(None, folder, state, state.update, threading.Event(), None)
            reviews = [dict(index=i, reason=context.PART, deferred=True, expression=True) for i in range(2)]
            job.accept('r1', 1, {'recovered': {1: 'candidate'}}, False, [reviews[1]],
                       reviews=(reviews, reviews))
            self.assertEqual(state['best'], 'r1')
            self.assertCountEqual(state['holds'], reviews)
            job.work('undo')
            self.assertEqual(state['best'], 'r0')
            self.assertCountEqual(state['holds'], reviews)

    def test_resume_rebuilds_deferrals_and_blocks_old_proposal(self):
        with tempfile.TemporaryDirectory() as name:
            parent = Path(name).resolve()
            (parent/"segments").mkdir()
            f = parent/"1"
            (f/"source").mkdir(parents=True)
            (f/"r0").mkdir()
            (f/"mapping.json").write_text(json.dumps([{"transposing_label": self.label}]))
            (f/"source"/"map.json").write_text(json.dumps(self.coords))
            (f/"r0"/"score.musicxml").write_bytes(ET.tostring(first()))
            for location, sign in (("source", "F"), ("r0", "G")):
                staff().save(f/location/"bar0.png")
                staff(sign).save(f/location/"bar1.png")
            held = {"index": 0, "deferred": True, "reason": "本人が保留"}
            state = dict(measures=2, holds=[held], best="r0", mapped=True, kind="pdf", page=[1],
                         checked=[1, 2], unchecked=0, choices={})
            job = pipeline.Pipeline(None, f, state, state.update, threading.Event(), None)
            job.recheck_expressions()
            job.recheck_expressions()
            self.assertEqual(state["checked"], [])
            self.assertEqual(state["unchecked"], 2)
            self.assertIn(held, state["holds"])
            self.assertEqual(len(state["holds"]), 5)
            self.assertEqual(sorted(h["index"] for h in state["holds"] if h["reason"] == context.PART), [0, 1])
            self.assertEqual(sorted(h["index"] for h in state["holds"] if h["reason"] == context.EDGE), [0, 1])
            with self.assertRaises(music.Problem):
                expression.guard(f, dict(state, holds=[]), job.check, "r1", {0})
