"""Restore missing barlines before the original page map is replaced by OMR geometry."""

import copy
import zipfile
from xml.etree import ElementTree as ET

from . import adapters, compare, geometry, layout, music, recovery, rescan
from .music import require


def groups(coords, stacks):
    """Partition the entire page in order. Never skip a stack or cross a system."""
    pos = 0
    for left, top, right, bottom in stacks:
        tol = (bottom - top) * .15
        start = pos
        while True:
            x, y, end, low = coords[pos]["box"]
            h = (low - y) / 3
            require(h >= 12 and abs(y + h - top) < tol and abs(low - h - bottom) < tol)
            if pos == start:
                # The staff may begin before the clef recognized by Audiveris.
                first = not pos or coords[pos - 1]["box"][2] != x
                require(abs(x - left) < tol or first and x < left < end - tol)
            else:
                require(coords[pos - 1]["box"][2] == x)
            pos += 1
            if abs(end - right) < tol:
                break
            require(end < right - tol)
        yield start, pos
    require(pos == len(coords))


def header(measure, *, initial):
    """Only leading layout and the document's initial musical state may precede the notes."""
    prefix = []
    for node in measure:
        if node.tag == "print":
            require(not prefix)
        elif node.tag == "attributes":
            require(not prefix or prefix[-1].tag == "print")
            tags = [child.tag for child in node]
            require(len(tags) == len(set(tags)))
            for child in node:
                if child.tag == "staff-details":
                    require(not len(child))
                else:
                    require(initial and child.tag in {"divisions", "key", "time", "clef", "staves"})
            key = node.find("key")
            if key is not None:
                require(key.findtext("fifths") == "0" and all(c.tag in {"fifths", "mode"} for c in key))
            require(node.findtext("staves", "1") == "1" and node.find("clef/clef-octave-change") is None)
        else:
            break
        prefix.append(node)
    return prefix


def simple(measure, bar, *, original=False, first=True):
    allowed = {"note", "pitch", "step", "octave", "duration", "voice", "type", "stem",
               "barline", "bar-style"}
    if original:
        allowed.add("backup")
    require(measure.get("implicit") != "yes" and bar["events"])
    prefix = header(measure, initial=bar["measure_index"] == 1) if first else []
    body = list(measure)[len(prefix):]
    require(all(n.tag in allowed for item in body for n in item.iter()))
    notes = measure.findall("note")
    require(len({n.findtext("voice", "1") for n in notes}) == 1)
    tail = body[len(notes):]
    require(body[:len(notes)] == notes)
    if tail and tail[-1].tag == "barline":
        require(tail[-1].get("location", "right") == "right")
        tail.pop()
    require(not tail or len(tail) == 1 and tail[0].tag == "backup")
    if tail:
        require(tail[0].findtext("duration") == str(sum(int(n.findtext("duration")) for n in notes)))
    return prefix, [(e["pitch"], e["duration"], e["voice"]) for e in bar["events"]]


def check_symbols(image, count, clef, meter):
    """Account for every ink group, including a printed clef and stacked time digits at a system start."""
    symbols = list(compare.symbols(image))
    if len(symbols) == count:
        return
    require(clef and count < len(symbols) <= count + 3)
    leading = symbols[:-count]
    x, top, end, low = leading[0]
    require(x <= 32)
    if clef == "G2" and 30 <= end - x <= 50 and top < 55 and low > 135:
        leading.pop(0)
    elif clef == "F4" and 30 <= end - x <= 46 and 62 <= top <= 72 and 110 <= low <= 126:
        leading.pop(0)
        if leading:
            a, b, c, d = leading[0]
            if a - end <= 8 and c - a <= 10 and 65 <= b < d <= 96:
                leading.pop(0)  # Two dots beside the bass clef.
    if leading:
        require(meter and len(leading) == 1 and compare.time_digits(image, leading[0]))


def separate(measure, bar, boxes, readings, crop):
    """Two full reads, the original events and the ink must all agree."""
    require(bar["key"] == "0" and bar["clef"] in ("G2", "F4") and not bar["transpose"])
    prefix, expected = simple(measure, bar, original=True)
    pieces = []
    actual = []
    for j, box in enumerate(boxes):
        candidates = [rescan.match(rows, box) for rows in readings]
        require(len(candidates) == 2)
        sequences = []
        for m, b in candidates:
            require(all(b[key] == bar[key] for key in ("clef", "meter", "key", "transpose", "divisions")))
            require(not b["complex"] and not b["issues"] and b["end"] == b["expected"])
            _, sequence = simple(m, b, first=j == 0)
            sequences.append(sequence)
        seq, second = sequences
        require(seq == second and seq and all(v == expected[0][2] for _, _, v in seq))
        image = crop(j)
        opening = j == 0 and (bar["measure_index"] == 1 or measure.find("print") is not None)
        check_symbols(image, len(seq), bar["clef"] if opening else "", measure.find("attributes/time") is not None)
        glyphs = compare.glyph(image, len(seq))
        require(glyphs and len(glyphs) == len(seq))
        for (pitch, duration, _), (center, shape, sharp) in zip(seq, glyphs):
            require(not sharp and recovery.staff_pitch((center - 96) // 8, bar["clef"]) == pitch)
            require((shape, duration) in (("filled", "1"), ("half", "2")))
        actual.extend(seq)
        piece = copy.deepcopy(candidates[0][0])
        # Each page rescan starts a fresh document. Use its notes, never its page or score header.
        piece[:] = piece.findall("note")
        if j == 0:
            piece[:0] = copy.deepcopy(prefix)
        pieces.append(piece)
    require(actual[:len(expected)] == expected)
    if measure.find("barline") is not None:
        pieces[-1].append(copy.deepcopy(measure.find("barline")))
    return pieces


def repair(folder, root, coords, paths, choices, check, update, cache):
    """Apply a complete partition atomically, or flag the first unverified boundary."""
    part = root.find("part")
    bars = music.inspect(root)
    failed = None
    try:
        stacks = geometry.source_boxes(folder, len(paths))
        require(len(stacks) == len(paths) and sum(map(len, stacks)) == len(part))
        require(layout.systems(coords) is not None)
        offset = index = 0
        plan = {}
        for page, page_stacks in enumerate(stacks, 1):
            source = [c for c in coords if c["page"] == page]
            require(page_stacks and source)
            for start, end in groups(source, page_stacks):
                if index:
                    require((part[index].find("print[@new-page='yes']") is not None) == (start == 0))
                if end > start + 1:
                    plan[index] = (page, offset + start, offset + end)
                index += 1
            offset += len(source)
        require(plan and offset == len(coords))
        failed = min(plan)
        first = part[0].get("number")
        require(first in ("0", "1") and all(m.get("number") == str(i + int(first)) for i, m in enumerate(part)))
        result, repaired = [], []
        current = None
        for i, m in enumerate(part):
            if i not in plan:
                result.append(m)
                continue
            page, start, end = plan[i]
            check()
            if page != current:
                path = paths[page - 1]
                update(stage="原譜の小節線と認識区間の不一致を再検査")
                readings = rescan.reads(path, choices, check, update)
                if cache is not None and len(cache) < 4:
                    cache[path] = readings
                current = page
            pieces = separate(m, bars[i], [c["box"] for c in coords[start:end]], readings,
                              lambda j, start=start: adapters.load(folder / f"source/bar{start + j}.png"))
            result.extend(pieces)
            repaired.extend(range(start, end))
        require(len(result) == len(coords) <= music.MAX_BARS)
        for _, start, end in plan.values():
            coords[start]["split_count"] = end - start
        part[:] = result
        for i, measure in enumerate(part, int(first)):
            measure.set("number", str(i))
        return repaired, None
    except (ValueError, IndexError, KeyError, TypeError, ArithmeticError, OSError,
            zipfile.BadZipFile, ET.ParseError, StopIteration):
        check()
        return [], failed
