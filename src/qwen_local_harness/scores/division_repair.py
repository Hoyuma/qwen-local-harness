"""Propose a held copy of a zero-divisions Audiveris export.

Only use on the freshly exported partwise result, before any user edits or
automated substitutions. An encoder label alone is not proof of provenance.
The caller keeps the raw XML and attaches the returned score-wide hold.
"""

import copy
from fractions import Fraction
from math import gcd
import re

from . import music
from .music import require


def _positive(text):
    require(re.fullmatch(r"[1-9][0-9]{0,3}", text or ""))
    return int(text)


def _leaf(parent, name):
    found = parent.findall(name)
    require(len(found) == 1 and not len(found[0]))
    return found[0].text


def _header(root):
    require(root.tag == "score-partwise" and len(root.findall("part")) == 1)
    encoders = root.findall("identification/encoding/software")
    require(len(encoders) in (1, 2))
    for tag, name in zip(encoders, ("Audiveris", "ProxyMusic")):
        require(not len(tag) and re.fullmatch(name + r" [0-9]+(?:\.[0-9]+){1,3}", tag.text or ""))
    part = root.find("part")
    parts = root.findall("part-list/score-part")
    require(len(parts) == 1 and part.get("id") and parts[0].get("id") == part.get("id"))
    measures = part.findall("measure")
    require(1 <= len(measures) <= music.MAX_BARS and len(part) == len(measures))
    require(len(root.findall(".//attributes")) == 1)
    first = measures[0].find("attributes")
    require(first is not None and _leaf(first, "divisions") == "0")
    require(all(item.tag in {"divisions", "time", "key", "clef", "staff-details", "staves"} for item in first))
    require(len(first.findall("time")) == 1 and len(first.findall("staves")) <= 1)
    require(len(root.findall(".//time")) == 1 and len(root.findall(".//staves")) == len(first.findall("staves")))
    time = first.find("time")
    require(len(time) == 2 and not time.attrib.keys() - {"symbol"})
    beats = _positive(_leaf(time, "beats"))
    unit = _positive(_leaf(time, "beat-type"))
    require(beats <= 64 and unit in (1, 2, 4, 8, 16, 32))
    symbol = time.get("symbol")
    require(not symbol or (symbol, beats, unit) in {("common", 4, 4), ("cut", 2, 2)})
    staves = _positive(_leaf(first, "staves")) if first.find("staves") is not None else 1
    require(staves <= 2)
    for kind in ("clef", "key", "staff-details"):
        elements = first.findall(kind)
        require(len(root.findall(".//" + kind)) == len(elements))
        numbers = [_positive(el.get("number", "1")) for el in elements]
        require(len(set(numbers)) == len(numbers) and all(n <= staves for n in numbers))
        if len(elements) > 1:
            require(all("number" in el.attrib for el in elements))
    for clef in first.findall("clef"):
        require(len(clef) == 2 and _leaf(clef, "sign") in {"G","F","C"})
        require(_positive(_leaf(clef, "line")) <= 5)
    for key in first.findall("key"):
        require(re.fullmatch("-?[0-7]", _leaf(key, "fifths") or ""))
        require(all(n.tag in {"fifths", "mode"} and not len(n) for n in key))
    for details in first.findall("staff-details"):
        require(not len(details) and details.get("print-object", "yes") == "yes")
    return measures, Fraction(4 * beats, unit), staves


def _note(node, staves):
    allowed = {"pitch", "rest", "duration", "voice", "type", "stem", "staff", "chord", "accidental", "dot"}
    require(not node.attrib.keys() - {"id", "default-x", "default-y", "relative-x", "relative-y"})
    tags = [child.tag for child in node if child.tag != "dot"]
    require(len(tags) == len(set(tags)) and set(tags) <= allowed)
    require(all(child.tag == "pitch" or not len(child) for child in node))
    require(("pitch" in tags) != ("rest" in tags))
    if "pitch" in tags:
        pitch = node.find("pitch")
        require(all(child.tag in {"step", "alter", "octave"} and not len(child) for child in pitch))
        require(re.fullmatch("[A-G]", _leaf(pitch, "step") or ""))
        require(re.fullmatch("[0-9]", _leaf(pitch, "octave") or ""))
        if pitch.find("alter") is not None:
            require(re.fullmatch("-?[0-2]", _leaf(pitch, "alter") or ""))
    else:
        require(not node.find("rest").attrib and "chord" not in tags)
    dots = len(node.findall("dot"))
    kind = _leaf(node, "type")
    require(kind in music.TYPES and dots <= 4)
    length = music.TYPES[kind] * (2 - Fraction(1, 2**dots))
    units = _positive(_leaf(node, "duration"))
    # The only supported loss is a positive unit below one quarter, truncated
    # to zero. Once quarter units are restored every new duration is integral.
    factor = length / units
    require(factor.denominator == 1 and 1 < factor <= 16)
    staff = _positive(_leaf(node, "staff")) if staves > 1 or "staff" in tags else 1
    require(staff <= staves)
    voice = _positive(_leaf(node, "voice")) if staves > 1 or "voice" in tags else 1
    return (staff, voice), "chord" in tags, "rest" in tags, units, int(factor)


def _plan(root):
    measures, expected, staves = _header(root)
    # Only durations of visible notes, rests and full-lane backups are
    # scalable. Reject offsets and timing carriers anywhere in the tree.
    forbidden = {"direction", "offset", "forward", "sound", "grace", "cue", "listen",
                 "play", "time-modification", "midi-instrument-change", "swing", "figured-bass"}
    for el in root.iter():
        require(el.tag not in forbidden)
        require(not {"attack", "release", "divisions", "time-only", "make-time", "offset"} & el.attrib.keys())
    factor = None
    lattice = notes = backups = 0
    lanes = None
    for m in measures:
        require(m.get("implicit", "no") == "no" and m.get("non-controlling", "no") == "no")
        require(not m.attrib.keys() - {"id", "number", "width", "implicit", "non-controlling"})
        seen = set()
        lane = previous = None
        pos = 0
        for j, item in enumerate(m):
            if item.tag in ("attributes", "print"):
                require(not seen)
                continue
            if item.tag == "barline":
                location = item.get("location", "right")
                require((j == 0 and location == "left") or (j == len(m)-1 and location == "right"))
                require(all(t.tag == "bar-style" and not len(t) for t in item))
                continue
            if item.tag == "backup":
                require(lane and len(item) == 1 and not item.attrib)
                require(_positive(_leaf(item, "duration")) == pos and pos * factor == expected)
                backups += 1
                pos = 0
                lane = previous = None
                continue
            require(item.tag == "note")
            key, chord, rest, duration, scale = _note(item, staves)
            if factor is None:
                factor = scale
            require(scale == factor)
            if lane is None:
                require(not chord and key not in seen)
                lane = key
                seen.add(lane)
            require(lane == key)
            if chord:
                require(previous == duration)
            else:
                pos += duration
                previous = None if rest else duration
                require(pos * factor <= expected)
            notes += 1
            lattice = gcd(lattice, duration)
        require(lane and pos * factor == expected)
        require({staff for staff, _ in seen} == set(range(1, staves+1)))
        require(len({voice for _, voice in seen}) == len(seen))
        if len(seen) > 1:
            require(all(n.find("voice") is not None for n in m.findall("note")))
        if lanes is None:
            lanes = seen
        require(lanes == seen)
    require(lattice == 1 and len(root.findall(".//duration")) == notes + backups)
    require(len(root.findall(".//note")) == notes and len(root.findall(".//backup")) == backups)
    return factor, len(measures), notes


def repair_audiveris(root):
    """Return (detached copy, mandatory hold) or None; never relax music.inspect."""
    tags = root.findall(".//divisions")
    if len(tags) != 1 or tags[0].text != "0":
        return None
    try:
        factor, count, notes = _plan(root)
        copy_root = copy.deepcopy(root)
        copy_root.find(".//divisions").text = "1"
        for element in copy_root.iter("duration"):
            element.text = str(int(element.text) * factor)
        bars = music.inspect(copy_root)
        require(len(bars) == count and all(not bar["issues"] and bar["end"] == bar["expected"] for bar in bars))
    except (ValueError, ArithmeticError, TypeError, KeyError):
        return None
    return copy_root, {
        "scope": "score", "index": 0, "structure": True, "deferred": True,
        "original": "0", "divisions": 1, "factor": factor,
        "bars": count, "notes": notes,
        "reason": f"Audiveris の音価単位 0 を 1 に補った候補です。全声部の長さを{factor}倍に換算しました。"
                  "音価・声部・記号を原譜と照合してください。",
    }
