"""Recover one missed switch from bass 3/4 to treble 4/4 at the end of a single staff.

Audiveris sometimes emits a full rewind followed by nothing, even though a
fourth black head is present in the graph. A clef change reinterprets the
*same written positions*. Never infer concert pitch or transposition here.
"""

import copy
from fractions import Fraction as Q
from xml.etree import ElementTree as ET

from . import compare, music
from .music import require


def visible(image, positions, role):
    require(image is not None and image.height == 192 and 120 <= image.width < 1600)
    marks = list(compare.symbols(image, min_width=1))
    require(len(marks) == len(positions) + (role < 2))
    heads = compare.head_boxes(image)
    if role == 0:
        x, y, r, b = marks[-1]
        require(26 <= r-x <= 37 and 50 <= y <= 60 and 141 <= b <= 151 and r >= image.width-25)
        notes = marks[:-1]
    elif role == 1:
        x, _, r, _ = marks[0]
        require(x <= 22 and 23 <= r-x <= 32 and compare.time_digits(image, marks[0]))
        notes = marks[1:]
    else:
        notes = marks
    require([compare.isolated_box(image, box) for box in notes] == heads)
    require(compare.glyph(image, len(positions)) == [(96+8*p, "filled", False) for p in positions])
    return marks, heads


def plan(measures, bars, rows, boxes, crop, holds):
    """Only the last system, at least two complete new bars after the clef."""
    from .recovery import note_for, staff_pitch

    require(len(boxes) == len(rows) >= 3 and len(bars) == len(measures))
    j = len(rows)-1
    while j and len(rows[j]) == 4 and len(rows)-j <= 12:
        j -= 1
    require(3 <= len(rows)-j <= 13)
    start = len(bars)-len(rows)+j
    require(start > 0 and not any(
        m.find(".//measure-style") is not None or m.find(".//transpose") is not None
        or m.find(".//octave-shift") is not None for m in measures
    ))
    changes = {}
    evidence = {}
    for role, row in enumerate(rows[j:]):
        i = start + role
        m, bar = measures[i], bars[i]
        left, top, end, bottom = boxes[j+role]
        if role:
            prior = boxes[j+role-1]
            require(left == prior[2] and abs(top-prior[1]) <= 3 and abs(bottom-prior[3]) <= 3)
        require(bar["meter"] == [("3", "4")] and bar["clef"] == "F4" and bar["key"] == "0"
                and not bar.get("alternate_staff") and not bar["transpose"] and not bar["marks"] and not bar.get("playing")
                and bar["issues"] == ["声部の巻き戻し・拍子を確認"])
        own = {"index": i, "structure": True, "reason": bar["issues"][0]}
        require(not any(h.get("scope") == "score" or (h["index"] == i and h != own) for h in holds))
        require(not m.attrib.keys() - {"number", "width", "id"}
                and [n.tag for n in m] == ["note"]*3 + ["backup"]
                and not m[-1].attrib and len(m[-1]) == 1 and m[-1][0].tag == "duration"
                and not len(m[-1][0]) and not m[-1][0].attrib
                and Q(m[-1][0].text) == 3*Q(bar["divisions"]))
        count = 4 if role else 3
        require((len(row) == 4) if role else (3 <= len(row) <= 9))
        heads = row[:count]
        require(all(t[:2] == ("head", "NOTEHEAD_BLACK") and t[3] is None and 17 <= t[6] <= 26 for t in heads))
        positions = [int(t[2]) for t in heads]
        require(all(-6 <= p <= 6 and abs(t[5]-96-8*p) <= 3 for t, p in zip(heads, positions)))
        marks, symbols = visible(crop(i), positions, role)
        require(all(abs((l+r)/2 - head[4]) <= 3 for (l, _, r, _), head in zip(symbols, heads)))
        # A small G clef may itself have been misclassified as hollow heads.
        require(all(t[:2] == ("head", "NOTEHEAD_VOID") and not t[3]
                    and marks[-1][0] <= t[4] < marks[-1][2] and marks[-1][1] <= t[5] < marks[-1][3]
                    for t in row[count:]))
        out = copy.deepcopy(m)
        out.remove(out[-1])
        for n, pos in zip(out, positions):
            require(music.plain_note(n) and n.find("pitch/alter") is None
                    and n.findtext("voice") == "1" and Q(n.findtext("duration")) == Q(bar["divisions"])
                    and music.pitch(n) == staff_pitch(pos, "F4"))
            if role:
                pitch = staff_pitch(pos, "G2")
                n.find("pitch/step").text = pitch[0]
                n.find("pitch/octave").text = pitch[1]
        if role:
            out.append(note_for(staff_pitch(positions[-1], "G2"), Q(1), bar))
        if role == 1:
            out.insert(0, ET.fromstring(
                "<attributes><time><beats>4</beats><beat-type>4</beat-type></time>"
                "<clef><sign>G</sign><line>2</line></clef></attributes>"
            ))
        changes[i] = out
        evidence[i] = (role, positions)
    return changes, evidence


def ink(image, box):
    left, top, right, bottom = box
    return {(i - (left+right)//2, j) for i in range(left, right) for j in range(top, bottom)
            if (j < 62 or j > 130 or 2 < j % 16 < 14) and image.getpixel((i, j)) < 135}


def supported(native):
    allowed = {
        "Measure": {"voice"}, "voice": {"TimeSig", "Clef", "Chord", "BarLine"},
        "Chord": {"durationType", "StemDirection", "Note"}, "Note": {"pitch", "tpc"},
        "TimeSig": {"sigN", "sigD"}, "Clef": {"concertClefType", "transposingClefType"},
        "BarLine": set(),
    }
    for element in native.iter():
        require(not element.attrib)
        children = [n.tag for n in element]
        if element.tag in allowed:
            require(set(children) <= allowed[element.tag] | {"eid"})
            if element.tag != "voice":
                require(len(children) == len(set(children)))
        else:
            require(not children)
    lines = native.findall("voice/BarLine")
    require(not lines or (len(lines) == 1 and lines[0] is native.find("voice")[-1]))


def verify(native, bar, before, source, drawing, evidence):
    from .recovery import midi_pitch, staff_pitch

    role, positions = evidence
    expected = [staff_pitch(pos, "G2" if role else "F4") for pos in positions]
    require(not bar["issues"] and [e["pitch"] for e in bar["events"]] == expected
            and [e["pitch"] for e in before["events"]] == [staff_pitch(p, "F4") for p in positions[:3]]
            and bar["meter"] == [("4" if role else "3", "4")] and bar["clef"] == ("G2" if role else "F4"))
    require(len(native.findall("voice")) == 1)
    supported(native)
    voice = native.find("voice")
    tags = [n.tag for n in voice if n.tag != "BarLine"]
    expected_tags = (["TimeSig"] if role == 1 else []) + ["Chord"]*len(positions)
    if not role:
        expected_tags.append("Clef")
    require(tags == expected_tags)
    if not role:
        require(voice.findtext("Clef/concertClefType") == voice.findtext("Clef/transposingClefType") == "G")
    if role == 1:
        require(voice.findtext("TimeSig/sigN") == voice.findtext("TimeSig/sigD") == "4")
    for chord, pitch in zip(voice.findall("Chord"), expected):
        natural = str(13 + "FCGDAEB".index(pitch[0]))
        require(chord.findtext("durationType") == "quarter"
                and len(chord.findall("Note")) == 1 and chord.findtext("Note/pitch") == str(midi_pitch(pitch))
                and chord.findtext("Note/tpc", natural) == natural)
    marks, _ = visible(source, positions, role)
    rendered, _ = visible(drawing, positions, role)
    for j, (old, new) in enumerate(zip(marks, rendered)):
        a, b = ink(source, old), ink(drawing, new)
        # A detached dot can share a note's horizontal bounds but have little
        # effect on total overlap. Require a nearby counterpart in both views.
        for view, other in ((a, b), (b, a)):
            require(all(any((x+u, y+v) in other for u in range(-2, 3) for v in range(-2, 3))
                        for x, y in view))
        # Compare upper and lower digits separately. Do not accept a different
        # numerator just because the denominator matches.
        bands = [(0, 96), (96, 192)] if role == 1 and j == 0 else [(0, 192)]
        for low, high in bands:
            left = {(x, y) for x, y in a if low <= y < high}
            right = {(x, y) for x, y in b if low <= y < high}
            threshold = .82 if len(bands) == 2 else .78 if not role and j == 3 else .74
            require(left and right and any(
                len(left & shifted) >= threshold*len(left | shifted)
                for shifted in ({(x+d, y) for x, y in right} for d in (-1, 0, 1))
            ), "拍子・音部記号または四分音符を再描画と照合できません")
    return (["小節末のト音記号を再確認"] if not role else
            (["拍子 4／4", "ト音記号"] if role == 1 else []) + ["譜表上の位置 " + " ".join(expected)])
