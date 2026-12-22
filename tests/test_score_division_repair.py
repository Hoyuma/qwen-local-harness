"""Synthetic MusicXML only. No external OMR, model or user workspace."""

import copy
import json
from types import SimpleNamespace
import unittest
from xml.etree import ElementTree as ET

from qwen_local_harness.scores import music, pipeline
from qwen_local_harness.scores.division_repair import repair_audiveris


def exercise(staves=2, voices=2, measures=3):
    root = ET.fromstring(
        '<score-partwise><identification><encoding><software>Audiveris 5.11.0</software>'
        '<software>ProxyMusic 4.0.3</software></encoding></identification>'
        '<part-list><score-part id="P1"><part-name>Test</part-name></score-part></part-list>'
        '<part id="P1"/></score-partwise>'
    )
    part = root.find("part")
    for number in range(1, measures + 1):
        bar = ET.SubElement(part, "measure", number=str(number))
        if number == 1:
            bar.append(ET.fromstring(
                '<attributes><divisions>0</divisions><time><beats>4</beats><beat-type>4</beat-type>'
                f'</time><staves>{staves}</staves></attributes>'
            ))
        for lane in range(voices):
            if lane:
                bar.append(ET.fromstring('<backup><duration>2</duration></backup>'))
            staff = 1 + lane % staves
            for pitch, chord in [("D", ""), ("F", "<chord/>"), ("B", "")]:
                bar.append(ET.fromstring(
                    f'<note>{chord}<pitch><step>{pitch}</step><octave>{4-lane}</octave></pitch>'
                    f'<duration>1</duration><voice>{1 + 4*lane}</voice><type>half</type>'
                    f'<stem default-y="-47">down</stem><staff>{staff}</staff></note>'
                ))
    return root


class DivisionRepairTest(unittest.TestCase):
    def refused(self, root):
        before = ET.tostring(root)
        self.assertIsNone(repair_audiveris(root))
        self.assertEqual(ET.tostring(root), before)

    def test_exact_recovery_does_not_modify_input_and_blocks_automatic_duration(self):
        root = exercise(measures=6)
        before = ET.tostring(root)
        with self.assertRaises(music.Problem):
            music.inspect(root)
        candidate, audit = repair_audiveris(root)
        self.assertEqual(ET.tostring(root), before)
        self.assertEqual((audit["bars"], audit["notes"], audit["factor"]), (6, 36, 2))
        state = SimpleNamespace(s={"holds": [json.loads(json.dumps(audit))]})
        self.assertTrue(all(pipeline.Pipeline.protected_duration(state, i) for i in range(6)))
        self.assertTrue(audit["reason"] and audit["deferred"] and audit["structure"])
        self.assertEqual(candidate.findtext(".//divisions"), "1")
        self.assertEqual([n.text for n in candidate.findall(".//backup/duration")], ["4"] * 6)
        bars = music.inspect(candidate)
        for bar in bars:
            self.assertEqual((bar["end"], bar["expected"], bar["issues"]), ("4", "4", []))
            events = bar["events"]
            self.assertEqual([n["start"] for n in events], ["0","0","2"] * 2)
            self.assertEqual([n["duration"] for n in events], ["2"] * 6)
            self.assertEqual([n["staff"] for n in events], ["1"] * 3 + ["2"] * 3)
            self.assertEqual([n["chord"] for n in events], [False, True, False] * 2)
        self.refused(candidate)  # a second pass may not double durations again
        candidate.find(".//divisions").text = "0"
        for duration in candidate.iter("duration"):
            duration.text = str(int(duration.text) // 2)
        self.assertEqual(ET.tostring(candidate), before)

    def test_distinct_voice_counts_and_derived_unit(self):
        for staves, voices in [(1,1), (1,2), (2,4)]:
            with self.subTest(staves=staves, voices=voices):
                root = exercise(staves, voices)
                _, audit = repair_audiveris(root)
                self.assertEqual(audit["factor"], 2)
        root = exercise(1, 1)
        for m in root.findall("part/measure"):
            for note in m.findall("note"):
                m.remove(note)
            m.append(ET.fromstring('<note><rest/><duration>1</duration><type>whole</type></note>'))
        candidate, audit = repair_audiveris(root)
        self.assertEqual(audit["factor"], 4)
        self.assertEqual([e.text for e in candidate.iter("duration")], ["4"] * 3)

    def test_reject_inconsistent_unit_and_ambiguous_inputs(self):
        for path, value in [
            (".//divisions", "1"), (".//divisions", "-1"), (".//divisions", "0.0"),
            (".//software", "Other 5.11"), (".//duration", "0"), (".//duration", "999999999999"),
            (".//duration", "2"), (".//type", "quarter"), (".//beats", "3"),
            (".//beat-type", "16"), (".//staves", "1"), (".//backup/duration", "1"),
            (".//backup/duration", "3"), (".//staff", "2"), (".//voice", "2"),
            (".//note[2]/type", "whole"), (".//note[2]/pitch/step", "D"),
        ]:
            with self.subTest(path=path, value=value):
                root = exercise()
                root.find(path).text = value
                self.refused(root)

    def test_reject_mid_measure_barlines_and_ambiguous_staves(self):
        root = exercise()
        bar = root.find("part/measure")
        bar.insert(2, ET.fromstring('<barline location="right"><bar-style>regular</bar-style></barline>'))
        self.refused(root)
        for tag in ['<key><time><beats>4</beats><beat-type>4</beat-type></time></key>',
                    '<clef number="3"><sign>F</sign><line>4</line></clef>',
                    '<key number="3"><fifths>0</fifths></key>',
                    '<staff-details number="3"/>']:
            with self.subTest(tag=tag):
                root = exercise()
                root.find(".//attributes").append(ET.fromstring(tag))
                self.refused(root)
        root = exercise()
        bar = root.find("part/measure")
        bar.append(ET.fromstring('<barline location="right"><bar-style>light-heavy</bar-style></barline>'))
        candidate, _ = repair_audiveris(root)
        self.assertEqual(candidate.findtext(".//bar-style"), "light-heavy")

    def test_unsupported_time_carriers_and_incomplete_lanes(self):
        for parent, tag in [
            (".//note","<grace/>"), (".//note","<time-modification/>"), (".//note","<cue/>"),
            (".//note", "<duration>1</duration>"), (".//note","<dot/>"), (".//note", "<chord/>"),
            (".//measure","<forward><duration>1</duration></forward>"),
            (".//measure","<direction><offset>1</offset></direction>"),
            (".//measure","<sound tempo='88'/>"), (".//measure","<figured-bass/>"),
            (".//measure","<attributes><divisions>0</divisions></attributes>"),
            (".//measure","<backup><duration>2</duration></backup>"),
            (".//measure","<barline><repeat direction='backward'/></barline>"),
            (".//attributes","<measure-style><multiple-rest>2</multiple-rest></measure-style>"),
        ]:
            with self.subTest(parent=parent, tag=tag):
                root = exercise()
                root.find(parent).append(ET.fromstring(tag))
                self.refused(root)
        for key in ("release","attack","time-only","print-object"):
            root = exercise()
            root.find(".//note").set(key,"1")
            self.refused(root)
        root = exercise()
        root.find(".//measure").set("implicit","yes")
        self.refused(root)
        root = exercise()
        del root.find("part")[-1][-1]
        self.refused(root)
        root = exercise()
        root.append(copy.deepcopy(root.find("part")))
        self.refused(root)
        root = exercise()
        for bar in root.findall(".//measure"):
            for note in bar.findall("note"):
                if note.findtext("staff") == "2":
                    note.find("voice").text = "1"
        self.refused(root)
        root = exercise()
        for bar in root.findall(".//measure"):
            del bar[-4:]
        self.refused(root)
