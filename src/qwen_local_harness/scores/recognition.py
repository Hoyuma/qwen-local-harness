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


def lower_whole(im, bar):
    """A whole head centred on a ledger line below the staff in a discarded end stack."""
    from .recovery import hollow, staff_pitch

    if bar["key"] != "0" or bar["clef"] not in ("G2", "F4") or bar["transpose"] or bar["expected"] != "4":
        return None

    def ink(x, y):
        return im.getpixel((x, y)) < 135

    # Require five continuing staff rules and a closing barline.
    if not all(
        sum(any(ink(x, k) for k in range(y - 4, y + 4)) for x in range(im.width)) > 0.88 * im.width
        for y in range(64, 129, 16)
    ):
        return None
    if not any(sum(ink(x, y) for y in range(65, 126)) > 51 for x in range(im.width - 5, im.width)):
        return None
    found = []
    for y in (144, 160, 176):
        for x in range(22, im.width - 22):
            if hollow(im, x, y) and all(any(ink(x + dx, k) for k in range(y - 4, y + 4)) for dx in (-18, 18)):
                found.append((x, y))
    if not found or found[-1][1] != found[0][1] or found[-1][0] - found[0][0] > 9:
        return None
    x, y = found[len(found) // 2]
    if x > im.width * 0.55:
        return None
    return staff_pitch((y - 96) // 8, bar["clef"])


def tails(folder, root, coords, paths, check):
    """Only fresh imports may extend the map. Existing revisions keep stable indices."""
    from PIL import Image

    from .recovery import graph_rows, note_for

    books = list(folder.glob("omr/**/*.omr"))
    if len(books) != 1 or not coords:
        return []
    bars = music.inspect(root)
    plan = []
    offset = 0
    with zipfile.ZipFile(adapters.safe(books[0])) as archive:
        music.members(archive, 256 << 20)
        for page, path in enumerate(paths, 1):
            check()
            boxes = [c["box"] for c in coords if c["page"] == page]
            name = f"sheet#{page}/sheet#{page}.xml"
            if name not in archive.namelist() or archive.getinfo(name).file_size > music.LIMIT:
                return []
            sheet = music.parse(archive.read(name), geometry=True)
            omitted = {}
            try:
                graph_rows(sheet, boxes, omitted)
            except music.Problem:
                offset += len(boxes)
                continue
            image = adapters.load(path) if omitted else None
            for j, box in omitted.items():
                i = offset + j
                x, top, right, low = box
                bar = bars[i]
                if not bar["events"] or not (
                    0 <= x < right <= image.width and 0 <= top < low <= image.height
                ):
                    continue
                crop = image.crop(box).resize(
                    (round(192 * (right - x) / (low - top)), 192), Image.Resampling.LANCZOS
                )
                pitch = lower_whole(crop, bar)
                if pitch:
                    measure = ET.Element("measure", number=str(i + 2))
                    measure.append(note_for(pitch, 4, bar))
                    plan.append((i + 1, measure, {"page": page, "box": box}, crop))
            offset += len(boxes)
    if not plan:
        return []
    part = root.find("part")
    # Copy backwards so original crops remain available until read.
    final = []
    for j, (index, measure, c, im) in enumerate(plan):
        final.append(index + j)
        coords.insert(index + j, c)
        part.insert(index + j, measure)
    dest = folder / "source"
    pending = dict(zip(final, [p[3] for p in plan]))
    shift = len(plan)
    for i in reversed(range(len(coords))):
        if not shift:
            break
        check()
        path = dest / f"bar{i}.png"
        if i in pending:
            pending[i].save(path)
            shift -= 1
        else:
            path.write_bytes(adapters.safe(dest / f"bar{i - shift}.png").read_bytes())
    # Keep imported numbers and rehearsal references stable across system boundaries.
    for i in final:
        previous = part[i - 1].get("number", str(i))
        part[i].set("number", previous + "a")
    return final


def join_stems(folder, root, coords, paths, extra, check):
    """A stem touching a low head can split off an empty sliver before an H rest."""
    from .layout import rest_number

    part = root.find("part")
    dest = folder / "source"
    dropped = set()
    for i, m in enumerate(part):
        if not 0 < i < len(part) - 1 or len(m) or i in extra or part[i - 1].find("note/pitch") is None:
            continue
        check()
        a, b, c = coords[i - 1 : i + 2]
        x, y, end, low = a["box"]
        u, v, right, _ = b["box"]
        space = (low - y) / 12
        if not (
            a["page"] == b["page"] == c["page"]
            and u == end
            and right == c["box"][0]
            and abs(y - v) < 4
            and abs(y - c["box"][1]) < 6
            and 2 * space < right - u < 6 * space
            and part[i + 1].find("note/rest[@measure='yes']") is not None
            and rest_number(adapters.load(dest / f"bar{i + 1}.png")) is not None
        ):
            continue
        page = adapters.load(paths[a["page"] - 1])
        region = page.crop((x, y, right, low)).resize((round(16 * (right - x) / space), 192))
        boundary = round(16 * (end - x) / space)
        if not 24 <= boundary < region.width - 10:
            continue

        def ink(x, y, region=region):
            return region.getpixel((x, y)) < 145

        # A full barline reaches the top rule. A stem starts below it, on a notehead.
        if (
            any(ink(k, l) for k in range(boundary - 3, boundary + 4) for l in range(66, 69))
            or not any(
                sum(ink(k, l) for l in range(73, 125)) >= 48 for k in range(boundary - 3, boundary + 4)
            )
            or sum(ink(k, l) for k in range(boundary - 21, boundary - 3) for l in (122, 123, 132, 133)) < 14
            or not any(
                sum(ink(k, l) for l in range(65, 128)) >= 59 for k in range(region.width - 5, region.width)
            )
        ):
            continue
        a["box"] = [x, y, right, low]
        a["stem_split"] = end
        region.save(dest / f"bar{i - 1}.png")
        dropped.add(i)
    if dropped:
        part[:] = [m for i, m in enumerate(part) if i not in dropped]
        extra[:] = [n - sum(i < n for i in dropped) for n in extra]
        keep = []
        for i, c in enumerate(coords):
            if i in dropped:
                continue
            if len(keep) != i:
                check()
                (dest / f"bar{len(keep)}.png").write_bytes(adapters.safe(dest / f"bar{i}.png").read_bytes())
            keep.append(c)
        coords[:] = keep
