"""Independent scale reads. Match physical staff spans before comparing event sequences."""

import copy
import re
import tempfile
import zipfile
from fractions import Fraction as Q
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image

from . import adapters, geometry, music, notation
from .music import require


def indexed(folder, raw, ratio):
    root = music.parse(raw)
    require(len(root.findall("part")) == 1)
    boxes = geometry.source_boxes(folder, 1)
    require(len(boxes) == 1)
    with zipfile.ZipFile(adapters.safe(next(folder.glob("omr/**/*.omr")))) as archive:
        music.members(archive, 256 << 20)
        require(archive.getinfo("sheet#1/sheet#1.xml").file_size <= music.LIMIT)
        sheet = music.parse(archive.read("sheet#1/sheet#1.xml"), geometry=True)
    stacks = [s for s in sheet.findall(".//stack") if s.get("special") != "CAUTIONARY"]
    require(len(stacks) == len(boxes[0]))
    result = []
    for box, stack, m, b in zip(boxes[0], stacks, root.findall("part/measure"), music.inspect(root)):
        # Even one skipped stack invalidates ordinal matching for the rest of this read.
        if stack.get("id") != m.get("number"):
            break
        result.append((tuple(x / ratio for x in box), m, b))
    return result


def reads(path, choices, check, update):
    image = adapters.load(path)
    result = []
    for k, scale in enumerate((0.85, 0.76), 1):
        check()
        update(stage=f"音抜け検査　別解像度で再認識 {k}/2")
        w = round(image.width * scale)
        ratio = w / image.width
        with tempfile.TemporaryDirectory(prefix="score-read-") as name:
            folder = Path(name).resolve()
            image.resize((w, round(image.height * ratio)), Image.Resampling.LANCZOS).save(folder / "p0.png")
            raw = adapters.recognize(folder, [{}], choices, check)
            result.append(indexed(folder, raw, ratio))
    return result


def match(rows, box):
    x, y, end, low = box
    h = (low - y) / 3
    target = (x, y + h, end, low - h)
    found = [(m, b) for coords, m, b in rows if max(abs(a - b) for a, b in zip(coords, target)) < h * 0.15]
    require(len(found) == 1)
    return found[0]


def stream(m, bar):
    """Ignore a separate full-bar rest voice, but keep all playable events."""
    notes = m.findall("note")
    if m.find("backup") is not None:
        require(len(m.findall("backup")) == 1 and notes and notes[0].find("rest[@measure='yes']") is not None)
        require(list(m).index(m.find("backup")) == list(m).index(notes[0]) + 1)
        notes = notes[1:]
    require(
        not any(
            t.tag in ("grace", "forward", "time-modification", "cue", "offset", "unpitched") for t in m.iter()
        )
    )
    require(notes and len({n.findtext("voice", "1") for n in notes}) == 1)
    return [
        (music.pitch(n), Q(n.findtext("duration")) / Q(bar["divisions"]), n.find("chord") is not None)
        for n in notes
    ]


def fill(m, bar, seq, expected, note_for, confirm):
    """Add only unambiguously located notes. All prior events must survive in order."""
    require(
        m.get("implicit") != "yes"
        and not any(n.tag in ("tie", "tied", "multiple-rest", "repeat") for n in m.iter())
    )
    require(bar["key"] == "0" and not bar["transpose"] and bar["clef"] in ("G2", "F4"))
    out = copy.deepcopy(m)
    original = stream(out, bar)
    notes = out.findall("note")[-len(original) :]
    require(list(out)[list(out).index(notes[0]) : list(out).index(notes[-1]) + 1] == notes)
    require(len(seq) > len(original) and any(p != "rest" for p, _, _ in original))

    # Forward and backward subsequence alignments must agree, including repeated pitches.
    def align(source, wanted):
        indices = iter(source)
        return [next((i for i in indices if seq[i] == event), None) for event in wanted]

    positions = align(range(len(seq)), original)
    require(None not in positions and positions == align(reversed(range(len(seq))), reversed(original))[::-1])
    known = dict(zip(positions, notes))
    voice = notes[0].findtext("voice", "1")
    start = list(out).index(notes[0])
    for i, (pitch, length, chord) in enumerate(seq):
        if chord:
            require(i and seq[i - 1][1] == length and seq[i - 1][0] != "rest")
        if i in known:
            continue
        require(re.fullmatch("[A-G][#b]?[0-8]", pitch) and str(length) in music.VALUES)
        require(music.VALUES[str(length)][1] == 0)
        note = note_for(pitch, length, bar)
        note.find("voice").text = voice
        if chord:
            note.insert(0, ET.Element("chord"))
        out.insert(start + i, note)
    total = sum(d for _, d, chord in seq if not chord)
    if total != expected:
        # A missing onset may be hidden by an unscaled beamed triplet.
        candidates = [
            i
            for i in range(len(seq) - 2)
            if all(t in known for t in range(i, i + 3))
            and [known[t].findtext("beam") for t in range(i, i + 3)] == ["begin", "continue", "end"]
            and all(not c and d == total - expected for _, d, c in seq[i : i + 3])
        ]
        require(len(candidates) == 1 and confirm())
        # Only these three events are rescaled. Leave all other voices and positions intact.
        i = candidates[0]
        group = [known[t] for t in range(i, i + 3)]
        scale = 3 if Q(group[0].findtext("duration")) % 3 else 1
        if scale != 1:
            require(len(out.findall("attributes")) <= 1 and Q(bar["divisions"]) * scale <= 16383)
            attr = out.find("attributes")
            require(attr is not None and attr.find("divisions") is not None)
            attr.find("divisions").text = str(Q(bar["divisions"]) * scale)
            for t in out.findall(".//duration"):
                t.text = str(Q(t.text) * scale)
            reset = ET.Element("attributes")
            ET.SubElement(reset, "divisions").text = bar["divisions"]
            out.insert(list(out).index(out.findall("note")[-1]) + 1, reset)
        segment = ET.Element("measure")
        segment.extend(group)
        notation.add_group(segment, dict(bar, events=[bar["events"][-1]]), 0, 3, 2)
    return out


def reconcile(readings, boxes, offset, measures, bars, changes, gaps, note_for, confirm):
    for j, box in enumerate(boxes):
        i = offset + j
        bar = bars[i]
        m = changes.get(i, measures[i])
        if not bar["events"] or (i in changes and len(m.findall("note")) != len(bar["events"])):
            continue
        if (
            j + 1 < len(boxes)
            and not bars[i + 1]["events"]
            and boxes[j + 1][0] == box[2]
            and abs(box[1] - boxes[j + 1][1]) < 4
        ):
            box = [box[0], box[1], boxes[j + 1][2], box[3]]
        try:
            pairs = [match(r, box) for r in readings]
            require(
                len(pairs) == 2 and all(b["clef"] == bar["clef"] and b["key"] == bar["key"] for _, b in pairs)
            )
            a, b = [stream(*p) for p in pairs]
            require(a == b and not any("?" in p for p, _, _ in a))
            count = sum(p != "rest" for p, _, _ in a)
            actual = len(m.findall("note/pitch"))
            if count <= actual:
                continue
            gaps[i] = f"音抜けの疑い　別解像度の2回が {count} 音で一致 ／ 出力 {actual} 音"
            expected = Q(4) if i in changes and bar["meter"] == [("2", "4")] else Q(bar["expected"])
            changes[i] = fill(m, bar, a, expected, note_for, lambda i=i: confirm(i))
        except (ValueError, KeyError, ArithmeticError, TypeError):
            continue
