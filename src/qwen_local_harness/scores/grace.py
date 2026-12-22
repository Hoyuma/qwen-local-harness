"""Recover a single slashed grace at the start of a simple bar on initial import."""

import copy
from fractions import Fraction
from xml.etree import ElementTree as ET

from . import compare, music
from .music import require


def detect(image):
    """Locate a small filled head, its short stem, flag and rising slash on a 16px staff."""
    if image is None or image.height != 192:
        return None
    first = next(compare.symbols(image, edges=True, min_width=4), None)
    if not first or not 15 <= first[0] <= 22 or image.width < 90:
        return None
    x = first[0] + 7
    pixels = image.load()
    found = []
    for y in range(64, 129, 8):
        def ink(a, b):
            return pixels[x+a, y+b] < 145 and not (62 <= y+b <= 130 and (y+b+2) % 16 <= 4)

        # An isolated small head. No ledger, additional chord member, full-size
        # head, long stem or second flag touching it.
        if (sum(ink(a, b) for a in range(-6, 6) for b in range(-5, 6)) < (46 if y % 16 == 0 else 78)
                or any(ink(a, b) for a in range(-10, 11) for b in range(9, 18))
                or any(ink(a, b) for a in range(-10, 12) for b in range(-50, -41))
                or sum(ink(a, b) for a in range(-10, -7) for b in range(-7, 8)) > 4):
            continue
        stem = max(sum(ink(a, b) for b in range(-35, -4)) for a in range(5, 9))
        flag = sum(any(ink(a, b) for a in range(13, 20)) for b in range(-18, -5))
        if stem < 17 or flag < 6:
            continue
        # The slash crosses the stem and extends beyond the flag. Require
        # visible ink on both sides on a common diagonal, excluding rules.
        def slash(a, shift):
            z = y + round(-.8*a) - 14 + shift
            return any(pixels[x+a, j] < 120 and not (63 <= j <= 129 and (j+1) % 16 <= 2)
                       for j in range(z-1, z+2))
        if any(sum(slash(a, shift) for a in range(0, 5)) >= 2
               and sum(slash(a, shift) for a in range(12, 19)) >= 3
               and sum(slash(a, shift) for a in range(19)) >= 14 for shift in range(-6, 2)):
            found.append((x, y))
    return found[0] if len(found) == 1 else None


def heads(image, point, events):
    """Bind one isolated printed head and stem to each following onset."""
    x, _ = point
    spans = []
    for left, top, end, bottom in compare.symbols(image, edges=True, min_width=4):
        if end <= x+21:
            continue
        if (end == image.width and end-left <= 5 and 65 <= top <= 69 and 123 <= bottom <= 128
                and image.crop((left, top, end, bottom)).getextrema()[1] < 145):
            continue
        require(left > x+18 and 17 <= end-left <= 27 and 46 <= bottom-top <= 120)
        spans.append((left+end)//2)
    require(len(spans) == len(events) and 28 <= spans[0]-x <= 39)
    pixels = image.load()
    for i, (u, event) in enumerate(zip(spans, events)):
        pitch = event["pitch"]
        y = 96 + 8*(34 - int(pitch[1])*7 - "CDEFGAB".index(pitch[0]))
        require(64 <= y <= 128 and u+11 < image.width and (not i or u-spans[i-1] >= 38))

        def ink(a, b):
            return pixels[a, b] < 145 and not (62 <= b <= 130 and (b+2) % 16 <= 4)

        def edges(z):
            return min(sum(ink(u+side*k, b) for k in range(5, 10) for b in range(z-7, z+8))
                       for side in (-1, 1))

        # A rule through a hollow centre is not evidence of a half note.
        require(edges(y) >= 11)
        density = sum(pixels[a, b] < 145 for a in range(u-4, u+5) for b in range(y-5, y+6))
        require(density >= 85 if event["duration"] == "1" else 10 <= density < 74)
        stems = [max(sum(ink(u+side*k, y-side*j) for j in range(10, 44)) for k in range(6, 12))
                 for side in (-1, 1)]
        require(max(stems) >= 16 and min(stems) < 16)
        # Reject an extra chord tone on the same stem, hollow or filled.
        require(not any(edges(z) >= 10 or sum(ink(a, b) for a in range(u-5, u+5) for b in range(z-5, z+6)) >= 51
                        for z in range(64, 129, 8) if abs(z-y) >= 16))
    return spans


def candidate(measure, bar, row, image):
    """Either an extra half beat or a missing grace. Never infer from duration alone."""
    from .recovery import staff_pitch

    require(bar.get("grace_check") and row and image is not None)
    point = detect(image)
    require(point)
    x, y = point
    pitch = staff_pitch((y-96)//8, bar["clef"])
    notes = measure.findall("note")
    first = notes[0]
    extra = first.findtext("type") == "eighth"
    expected = bar["expected"]
    if extra:
        require(bar["issues"] == [f"拍数 {bar['end']} / {expected}"]
                and Fraction(bar["end"]) == Fraction(expected)+Fraction(1, 2)
                and first.findtext("stem") == "up" and music.pitch(first) == pitch)
        require(len(row) == len(notes)+1)
        small, flag = row[:2]
        require(small[:2] == ("head", "NOTEHEAD_BLACK") and small[3] is None and 13 <= small[6] <= 17
                and int(small[2])*8+96 == y and abs(x-small[4]) <= 2 and abs(y-small[5]) <= 2
                and flag[:2] == ("flag", "FLAG_1") and 10 <= flag[6] <= 14
                and 11 <= flag[4]-x <= 16 and 13 <= y-flag[5] <= 22)
        row = row[2:]
    else:
        require(not bar["issues"] and bar["end"] == expected and len(row) == len(notes))
    spans = heads(image, point, bar["events"][int(extra):])
    for n, symbol, centre in zip(notes[int(extra):], row, spans, strict=True):
        tag, shape, pos, alter, u, v, width = symbol
        require(tag == "head" and not alter and 18 <= width <= 23 and abs(96+int(pos)*8-v) <= 3
                and staff_pitch(int(pos), bar["clef"]) == music.pitch(n)
                and abs(centre-u) <= 3 and 64 <= v <= 130
                and {"NOTEHEAD_VOID": "half", "NOTEHEAD_BLACK": "quarter"}.get(shape) == n.findtext("type"))
    out = copy.deepcopy(measure)
    if extra:
        grace = out.find("note")
        grace.remove(grace.find("duration"))
    else:
        grace = ET.Element("note")
        target = ET.SubElement(grace, "pitch")
        ET.SubElement(target, "step").text = pitch[0]
        ET.SubElement(target, "octave").text = pitch[1]
        ET.SubElement(grace, "voice").text = first.findtext("voice", "1")
        ET.SubElement(grace, "type").text = "eighth"
        ET.SubElement(grace, "stem").text = "up"
        out.insert(0, grace)
    grace.insert(0, ET.Element("grace", slash="yes"))
    return out


def verify_native(native, bar, *, restored):
    from .recovery import midi_pitch

    chords = native.findall("voice/Chord")
    require(len(native.findall("voice")) == 1 and len(chords) == len(bar["events"])
            and not any(el.tag in {"Rest", "Tuplet", "endTuplet", "dots", "duration", "location",
                                   "tick", "grace", "appoggiatura"} for el in native.iter()))
    if native.get("len") is not None:
        require(Fraction(native.get("len")) == Fraction(bar["end"])/4)
    require(len(native.findall(".//acciaccatura")) == int(restored))
    for i, (chord, event) in enumerate(zip(chords, bar["events"])):
        grace = restored and not i
        ornaments = [el.text for el in chord.findall("Ornament/subtype")]
        kind = "eighth" if grace else music.VALUES[event["duration"]][0]
        require(len(chord.findall("Note")) == 1 and len(chord.findall("Note/pitch")) == 1
                and chord.findtext("Note/pitch") == str(midi_pitch(event["pitch"]))
                and (chord.find("acciaccatura") is not None) == grace
                and len(chord.findall("durationType")) == 1 and chord.findtext("durationType") == kind
                and ornaments == (["ornamentTrill"] if f"trill:{i+1}" in bar["marks"] else []))


def verify(before, after, old, new, source, drawn):
    from .recovery import staff_pitch

    verify_native(before, old, restored=False)
    verify_native(after, new, restored=True)
    require(not new["issues"] and new["expected"] == new["end"] and new["events"][0]["duration"] == "0")
    offset = int(old["end"] != old["expected"])
    def values(bar):
        return [(e["pitch"], e["duration"], e["staff"], e["voice"]) for e in bar["events"]]
    require(values(old)[offset:] == values(new)[1:])
    if offset:
        require(old["events"][0]["pitch"] == new["events"][0]["pitch"])
    require(new["marks"] == (["trill:2"] if old["marks"] else []))
    left, right = detect(source), detect(drawn)
    require(left and right and left[1] == right[1] and abs(left[0]-right[0]) <= 3
            and staff_pitch((left[1]-96)//8, old["clef"]) == new["events"][0]["pitch"])
    heads(source, left, new["events"][1:])
    heads(drawn, right, new["events"][1:])
