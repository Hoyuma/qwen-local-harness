"""Conservative supplement for a final whole note discarded as a cautionary stack."""

import zipfile
from fractions import Fraction
from xml.etree import ElementTree as ET

from . import adapters, compare, music


def whole(crop, bar):
    shapes = list(compare.symbols(crop))
    if len(shapes) != 1 or bar["complex"] or bar["key"] != "0" or bar["clef"] not in ("G2", "F4"):
        return
    x, top, end, bottom = shapes[0]
    if not (20 <= end - x <= 26 and 14 <= bottom - top <= 19 and 16 <= x < crop.width // 2):
        return
    center = (bottom + top) / 2
    step = round((128 - center) / 8)
    if abs(center - (128 - 8 * step)) > 1.6 or not 0 <= step <= 8:
        return

    # A hollow oval, with both shoulders darker than its core, ignoring staff ink.
    def ink(col):
        return sum(crop.getpixel((col, y)) < 135 for y in range(top, bottom) if 2 < y % 16 < 14)

    mid = (x + end) // 2
    if min(max(map(ink, range(x, mid))), max(map(ink, range(mid, end)))) < ink(mid) + 2:
        return
    # G4 on line 2, F3 on line 4. Positions are relative to the bottom line.
    anchor = 7 * 4 + 4 - 2 if bar["clef"] == "G2" else 7 * 3 + 3 - 6
    octave, degree = divmod(anchor + step, 7)
    return "CDEFGAB"[degree], octave


def supplement(folder, root, coords):
    books = list(folder.glob("omr/**/*.omr"))
    part = root.find("part")
    if len(books) != 1 or len(root.findall("part")) != 1 or len(coords) <= len(part):
        return []
    bars = music.inspect(root)
    pages = []
    for index, m in enumerate(part.findall("measure")):
        if index == 0 or m.find("print[@new-page='yes']") is not None:
            pages.append([])
        pages[-1].append((m, bars[index]))
    plan = []
    with zipfile.ZipFile(adapters.safe(books[0])) as archive:
        music.members(archive, 256 << 20)
        for page, measures in enumerate(pages, 1):
            source = [(i, c) for i, c in enumerate(coords) if c["page"] == page]
            if len(source) == len(measures):
                continue
            if len(source) != len(measures) + 1:
                return []
            name = f"sheet#{page}/sheet#{page}.xml"
            if name not in archive.namelist() or archive.getinfo(name).file_size > music.LIMIT:
                return []
            sheet = music.parse(archive.read(name), geometry=True)
            stacks = sheet.findall(".//stack")
            if len(stacks) != len(source) or stacks[-1].get("special") != "CAUTIONARY":
                return []
            if any(s.get("special") for s in stacks[:-1]):
                return []
            i, coord = source[-1]
            left, top, right, bottom = coord["box"]
            staff = sheet.findall(".//staff")[-1]
            first = staff.find(".//point")
            if (
                first is None
                or abs(float(first.get("y")) - (top + (bottom - top) / 3)) > 5
                or abs(float(stacks[-1].get("left")) - left) > 8
                or abs(float(stacks[-1].get("right")) - right) > 12
                or stacks[-1].get("expected") != "1"
                or stacks[-1].get("duration") != "0"
            ):
                return []
            last, bar = measures[-1]
            if bar["meter"] != [("4", "4")] or bar["issues"] or last.find("barline") is not None:
                return []
            note = whole(adapters.load(folder / f"source/bar{i}.png"), bar)
            if not note:
                return []
            plan.append((i, last, bar, note))
    for i, last, bar, (step, octave) in plan:
        extra = ET.Element("measure", number=str(i + 1))
        note = ET.SubElement(extra, "note")
        p = ET.SubElement(note, "pitch")
        ET.SubElement(p, "step").text = step
        ET.SubElement(p, "octave").text = str(octave)
        ET.SubElement(note, "duration").text = str(4 * Fraction(bar["divisions"]))
        ET.SubElement(note, "type").text = "whole"
        part.insert(list(part).index(last) + 1, extra)
    if plan and all(m.get("number", "").isdigit() for m in part):
        for i, m in enumerate(part, 1):
            m.set("number", str(i))
    return [i for i, *_ in plan]
