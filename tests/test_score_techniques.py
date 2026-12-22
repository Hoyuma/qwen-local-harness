"""Technical marks on synthetic MusicXML only."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from qwen_local_harness.scores import batches, directed, music, pipeline, review, techniques


def sample():
    root = ET.fromstring("""<score-partwise><part id="P"><measure number="1">
      <attributes><divisions>12</divisions><time><beats>4</beats><beat-type>4</beat-type></time>
      <clef><sign>TAB</sign><line>5</line></clef>
      <staff-details><staff-lines>2</staff-lines>
      <staff-tuning line="1"><tuning-step>B</tuning-step><tuning-octave>3</tuning-octave></staff-tuning>
      <staff-tuning line="2"><tuning-step>E</tuning-step><tuning-octave>4</tuning-octave></staff-tuning>
      </staff-details></attributes></measure><measure number="2"/></part></score-partwise>""")
    for m in root.findall("part/measure"):
        for step, fret in [("E",0), ("G",3), ("F",1), ("E",0)]:
            m.append(ET.fromstring(f"""<note><pitch><step>{step}</step><octave>4</octave></pitch>
                <duration>12</duration><type>quarter</type><notations><technical>
                <string>1</string><fret>{fret}</fret></technical></notations></note>"""))
    return root


def harmonic(note, kind, partial):
    note.find("notations").append(ET.fromstring(f"""<technical><harmonic><{kind}/><base-pitch/></harmonic>
        <other-technical>partial {partial}</other-technical></technical>"""))


class Playing(unittest.TestCase):
    def test_linked_strings_transpose_inheritance_and_raw_xml(self):
        root = sample()
        header = root.find(".//attributes")
        header.find("clef/sign").text = "G"
        header.find("staff-details/staff-lines").text = "5"
        header.append(ET.fromstring("<transpose><chromatic>0</chromatic><octave-change>-1</octave-change></transpose>"))
        for n in root.findall(".//note/pitch/octave"):
            n.text = "5"
        original = ET.tostring(root)
        bars = music.inspect(root)
        self.assertEqual(ET.tostring(root), original)
        for bar in bars:
            self.assertFalse(bar["issues"])
            self.assertEqual(bar["playing"]["tuning"], [64, 59])
            self.assertEqual([e["midi"] for e in bar["playing"]["entries"]], [64, 67, 65, 64])
            self.assertTrue(techniques.protected(bar, bar["events"][0]))
        root.find("part")[1].find("note/notations/technical/fret").text = "2"
        self.assertEqual(techniques.hold(music.inspect(root)[1]), techniques.MISMATCH)

    def test_bad_tabs_never_assume_default_tuning(self):
        for path, value in [("staff-tuning", "2"), ("staff-lines", "6"), ("tuning-step", "B"),
                            ("string", "0"), ("string", "3"), ("fret", "37"), ("fret", "-1")]:
            root = sample()
            el = root.find(".//"+path)
            if path == "staff-tuning":
                el.set("line", value)
            elif path == "tuning-step":
                root.findall(".//"+path)[1].text = value
            else:
                el.text = value
            self.assertTrue(techniques.hold(music.inspect(root)[0]), path)
        root = sample()
        ET.SubElement(root.find(".//staff-details"), "capo").text = "1"
        self.assertTrue(all(techniques.hold(b) for b in music.inspect(root)))
        root = sample()
        root.find(".//attributes").remove(root.find(".//staff-details"))
        self.assertTrue(all(techniques.hold(b) for b in music.inspect(root)))
        root = sample()
        root.find(".//staff-details").set("show-frets", "letters")
        self.assertTrue(all(techniques.hold(b) for b in music.inspect(root)))

    def test_overlapping_voices_contend_for_same_physical_string(self):
        root = sample()
        m = root.find(".//measure")
        m.append(ET.fromstring("<backup><duration>48</duration></backup>"))
        other = copy.deepcopy(m.find("note"))
        ET.SubElement(other, "voice").text = "2"
        m.append(other)
        self.assertIn("同じ弦", techniques.hold(music.inspect(root)[0]))
        other.find(".//string").text = "2"
        other.find(".//fret").text = "5"
        self.assertFalse(techniques.hold(music.inspect(root)[0]))

    def test_independent_fret_display_change_and_unbound_technical_marks(self):
        root = sample()
        part = root.find("part")
        for _ in range(2):
            part.append(copy.deepcopy(part[1]))
        before = music.inspect(root)
        for i, display in [(1, "letters"), (3, "numbers")]:
            part[i].insert(0, ET.fromstring(f'<attributes><staff-details show-frets="{display}"/></attributes>'))
        after = music.inspect(root)
        self.assertEqual([techniques.hold(b) for b in after], [None, techniques.TAB, techniques.TAB, None])
        self.assertEqual(set(techniques.differences(before, after)), {1, 2})
        self.assertEqual([b["playing"]["tuning"] for b in after], [[64, 59]]*4)
        for tag in ("technical", "slide"):
            invalid = sample()
            ET.SubElement(invalid.find("part"), tag)
            self.assertTrue(all(techniques.hold(b) == techniques.UNKNOWN for b in music.inspect(invalid)))

    def test_natural_and_artificial_base_and_partial(self):
        root = sample()
        a,b = root.findall(".//note")[:2]
        harmonic(a, "natural", 3)
        harmonic(b, "artificial", 4)
        bar = music.inspect(root)[0]
        self.assertFalse(techniques.hold(bar))
        self.assertEqual([(t["harmonic"], t["midi"], t["partial"], t["touch"]) for t in
                          bar["playing"]["entries"][:2]], [("natural", 64, 3, "1/3"), ("artificial", 67, 4, "1/4")])
        for selector, name in [("natural", "artificial"), ("artificial", "natural"),
                               ("base-pitch", "touching-pitch"), ("base-pitch", "sounding-pitch")]:
            other = copy.deepcopy(root)
            other.find(".//harmonic/"+selector).tag = name
            self.assertEqual(techniques.hold(music.inspect(other)[0]), techniques.HARMONIC)
        for bad in ("partial 0", "partial 7", "other"):
            a.find(".//other-technical").text = bad
            self.assertTrue(techniques.hold(music.inspect(root)[0]))

    def test_technique_pairs_require_matching_edges_and_direction(self):
        root = sample()
        notes = root.findall(".//note")
        for i, tag in enumerate(["hammer-on", "pull-off", "slide"]):
            path = "notations" if tag == "slide" else "notations/technical"
            ET.SubElement(notes[i].find(path), tag, type="start")
            ET.SubElement(notes[i+1].find(path), tag, type="stop")
        self.assertFalse(techniques.hold(music.inspect(root)[0]))
        for tag in ("hammer-on", "pull-off", "slide"):
            bad = copy.deepcopy(root)
            bad.find(f".//{tag}[@type='stop']").set("number", "3")
            self.assertEqual(techniques.hold(music.inspect(bad)[0]), techniques.LINK)
        notes[2].find(".//string").text = "2"
        notes[2].find(".//fret").text = "6"
        self.assertEqual(techniques.hold(music.inspect(root)[0]), techniques.LINK)

    def test_unknown_expressions_remain_local_and_cannot_pass_as_equivalent(self):
        root = sample()
        cmd = ET.SubElement(root.find(".//technical"), "other-technical")
        cmd.text = "private score text"
        bars = music.inspect(root)
        self.assertEqual(techniques.hold(bars[0]), techniques.UNKNOWN)
        self.assertNotIn("private", json.dumps(bars))
        self.assertEqual(cmd.text, "private score text")
        self.assertEqual(techniques.differences(bars, bars), {0: techniques.UNKNOWN})
        for tag in ("technical", "slide"):
            invalid = sample()
            ET.SubElement(invalid.find(".//note"), tag)
            self.assertEqual(techniques.hold(music.inspect(invalid)[0]), techniques.UNKNOWN)

    def test_musicxml_roundtrip_identifies_removed_and_changed_values(self):
        root = sample()
        harmonic(root.find(".//note"), "natural", 4)
        bars = music.inspect(root)
        self.assertFalse(techniques.differences(bars, music.inspect(copy.deepcopy(root))))
        for case in ("lost", "partial", "finger", "tuning", "placement"):
            edited = copy.deepcopy(root)
            n = edited.find(".//note")
            if case == "lost":
                n.remove(n.find("notations"))
            elif case == "partial":
                n.find(".//other-technical").text = "partial 6"
            elif case == "finger":
                ET.SubElement(n.find(".//technical"), "fingering").text = "1"
            elif case == "tuning":
                edited.find(".//tuning-step").text = "C"
            else:
                n.find(".//string").text = "2"
                n.find(".//fret").text = "5"
            changed = techniques.differences(bars, music.inspect(edited))
            self.assertEqual(changed[0], techniques.CHANGED)
            self.assertEqual(1 in changed, case == "tuning")
        self.assertEqual(techniques.differences(bars, bars[:1]), {0: techniques.UNREAD, 1: techniques.UNREAD})

    def test_no_conversion_without_technical_notation_and_fail_closed_on_missing_file(self):
        with tempfile.TemporaryDirectory() as name, patch.object(techniques.adapters, "executable", return_value="ms"):
            with patch.object(techniques.adapters, "run", return_value=1) as run:
                folder = Path(name).resolve()
                self.assertEqual(techniques.readback(folder, [{}], {}, lambda: None), {})
                run.assert_not_called()
                (folder/"score.mscz").write_bytes(b"synthetic")
                got = techniques.readback(folder, music.inspect(sample()), {}, lambda: None)
                self.assertEqual(got, {0: techniques.UNREAD, 1: techniques.UNREAD})
                run.assert_called_once()

    def test_inconsistent_tab_cannot_be_overridden_by_a_model_or_stale_manual_item(self):
        root = sample()
        a = music.inspect(root)
        p = dict(part="P", measure_index=1, revision="r0", voice="1", event_id="n1", action="set_pitch",
                 before="E4", after="D4", evidence="本人の修正", decision="propose")
        with self.assertRaises(music.Problem):
            music.apply(root, a, 0, p)
        root.find(".//fret").text = "2"
        service = Mock()
        b = music.inspect(root)
        got, why = review.infer(service, [(0, None, None)], b, "r0", lambda: None)
        self.assertFalse(got)
        self.assertEqual(why, techniques.MISMATCH)
        service.generate.assert_not_called()
        for bars in (a, b):
            with self.assertRaises(music.Problem):
                music.apply(root, bars, 0, p)
        with self.assertRaises(music.Problem):
            review.correction("1小節目の先頭はD4", b, "r0")
        self.assertEqual(root.findtext(".//fret"), "2")

    def test_initial_readback_retains_missing_technical_info_as_a_deferred_hold(self):
        root = sample()
        harmonic(root.find(".//note"), "natural", 3)
        returned = copy.deepcopy(root)
        n = returned.find(".//note")
        n.find("notations").remove(n.findall("notations/technical")[1])
        def write_returned(argv, *args):
            self.assertEqual(argv[0], "ms")
            Path(argv[2]).write_bytes(ET.tostring(returned))
            return 0
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve()
            (folder/"r0").mkdir()
            (folder/"r0"/"score.mscz").write_bytes(b"synthetic")
            state = dict(choices={}, kind="png")
            job = pipeline.Pipeline(None, folder, state, state.update, Event(), None)
            with (patch.object(batches, "prepare", return_value=(root, [], [], [], False)),
                  patch.object(job, "first_render", return_value=("r0", [])),
                  patch.object(techniques.adapters, "executable", return_value="ms"),
                  patch.object(techniques.adapters, "run", side_effect=write_returned)):
                job._prepare()
            self.assertEqual([h["index"] for h in state["holds"] if h.get("technical") and h.get("deferred")], [0])
            self.assertEqual(state["unchecked"], 2)
            self.assertEqual(root.findtext(".//other-technical"), "partial 3")

    def test_candidate_cannot_alter_fingering_or_remove_existing_harmonics(self):
        root = sample()
        harmonic(root.find(".//note"), "natural", 4)
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve()
            (folder/"r0").mkdir()
            (folder/"r0"/"score.musicxml").write_bytes(ET.tostring(root))
            state = dict(choices={}, best="r0", holds=[])
            job = pipeline.Pipeline(None, folder, state, state.update, Event(), None)
            with patch.object(job, "draw") as render:
                for tag in ("fret", "other-technical", "tuning-step"):
                    revised = copy.deepcopy(root)
                    revised.find(".//"+tag).text = {"fret":"4", "other-technical":"partial 2", "tuning-step":"C"}[tag]
                    with self.assertRaises(music.Problem):
                        job.validated_render(revised, {0})
                render.assert_not_called()

    def test_resume_invalidates_legacy_checked_flags_even_without_native_file(self):
        root = sample()
        root.find(".//fret").text = "3"
        state = dict(choices={}, best="r0", holds=[], calls=0, checked=[1, 2], unchecked=0,
                     notes_audited=True, rejected=[], history=[])
        with tempfile.TemporaryDirectory() as name:
            job = pipeline.Pipeline(None, Path(name).resolve(), state, state.update, Event(), None)
            for _ in range(2):
                job.audit(music.inspect(root), resumed=True)
                self.assertEqual((state["checked"], state["unchecked"], state["calls"]), ([], 2, 0))
                blocked = [h for h in state["holds"] if h.get("technical")]
                self.assertEqual(len(blocked), 2)
                self.assertEqual({h["index"]: h["reason"] for h in blocked},
                                 {0: techniques.MISMATCH, 1: techniques.UNREAD})

    def test_focus_cannot_approve_legacy_changed_player_position_with_same_sound(self):
        root = sample()
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name).resolve()
            for rev in ("r0", "r1"):
                (folder/rev).mkdir()
                if rev == "r1":
                    root.find(".//string").text = "2"
                    root.find(".//fret").text = "5"
                (folder/rev/"score.musicxml").write_bytes(ET.tostring(root))
                (folder/rev/"score.mscz").write_bytes(b"synthetic")
            report = dict(base="r0", rev="r1", start=1, end=1, original=directed.digest(folder/"r0"),
                          candidate=directed.digest(folder/"r1"), changes=[{"index": 0, "marks": []}])
            job = Mock(folder=folder, s=dict(best="r0", holds=[], focus=report))
            with self.assertRaisesRegex(music.Problem, "奏法"):
                directed.approve(job)
            job.accept.assert_not_called()

    def test_links_do_not_span_gaps_and_conflicting_playing_instructions_are_held(self):
        root = sample()
        m = root.find("part")[0]
        a, b = m.findall("note")[:2]
        ET.SubElement(a.find(".//technical"), "hammer-on", type="start").text = "H"
        ET.SubElement(b.find(".//technical"), "hammer-on", type="stop")
        bars = music.inspect(root)
        self.assertFalse(techniques.hold(bars[0]))
        a.find(".//hammer-on").text = "P"
        self.assertEqual(techniques.hold(music.inspect(root)[0]), techniques.LINK)
        a.find(".//hammer-on").text = "H"
        m.remove(m[-1])
        m.insert(list(m).index(b), ET.fromstring("<forward><duration>12</duration></forward>"))
        self.assertEqual(techniques.hold(music.inspect(root)[0]), techniques.LINK)
        for pair in (("mute on","mute off"), ("Pos. 1","Pos. 5"), ("ghost","slap")):
            other = sample()
            for text in pair:
                ET.SubElement(other.find(".//technical"), "other-technical").text = text
            self.assertEqual(techniques.hold(music.inspect(other)[0]), techniques.UNKNOWN)
        for element in ('<fingering alternate="yes">2</fingering>', '<fingering substitution="yes">2</fingering>'):
            other = sample()
            other.find(".//technical").append(ET.fromstring(element))
            self.assertEqual(techniques.hold(music.inspect(other)[0]), techniques.UNKNOWN)
