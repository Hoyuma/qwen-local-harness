"""Detect a repeated key and meter misread as a short extra measure at a page turn."""

from fractions import Fraction

from . import adapters, compare, music


def same_header(tail, opening):
    """Compare all ink, excluding only the five rules and the double barline."""
    if tail.height != 192 or opening.height != 192 or not 62 <= tail.width <= 160:
        return False
    lines = [sum(tail.getpixel((x, y)) < 145 for y in range(65, 128)) for x in range(8)]
    if (not 1 <= sum(n >= 59 for n in lines) <= 4 or any(14 < n < 59 for n in lines)
            or any(tail.getpixel((x, y)) < 145 for x in range(8) for y in range(192) if y < 60 or y > 132)):
        return False
    positions = []
    for im in (tail, opening):
        boxes = list(compare.symbols(im, edges=True))
        digits = [box for box in boxes if 20 <= box[2]-box[0] <= 32 and compare.time_digits(im, box)]
        if len(digits) != 1:
            return False
        x, _, right, _ = digits[0]
        if im is tail:
            if digits[0] != boxes[-1] or not 1 <= tail.width-right <= 15 or x < 30 or len(boxes) < 2:
                return False
        elif not (any(b[0] <= 15 and b[2]-b[0] >= 29 and b[3]-b[1] >= 50 for b in boxes[:2])
                  and any(b[0] >= right+12 and b[3]-b[1] >= 45 for b in boxes)):
            return False
        positions.append(x)

    def ink(im, offset):
        return {(x, y) for x in range(8, tail.width) for y in range(192)
                if (y < 60 or y > 132 or 2 < y % 16 < 14) and im.getpixel((x+offset, y)) < 145}

    def covered(a, b):
        # No unmatched component, even if the larger digits otherwise dominate.
        return sum(not any((x+i, y+j) in b for i in range(-2, 3) for j in range(-2, 3))
                   for x, y in a-b) <= 1

    a = ink(tail, 0)
    if sum(x < positions[0]-4 for x, _ in a) < 80 or any(y < 33 or y > 155 for _, y in a):
        return False
    delta = positions[1]-positions[0]
    for shift in range(delta-1, delta+2):
        if not 40 <= shift <= min(90, opening.width-tail.width):
            continue
        b = ink(opening, shift)
        if len(a & b) >= .79*len(a | b) and covered(a, b) and covered(b, a):
            return True
    return False


def candidate(previous, tail, opening, before, bar, after):
    if (tail.get("implicit") == "yes" or tail.attrib.keys() - {"number", "width"}
            or previous.findtext("barline/bar-style") != "light-light"
            or opening.find("print[@new-page='yes']") is None
            or len(previous.findall("barline")) != 1 or previous.find("barline").get("location", "right") != "right"
            or len(previous.find("barline")) != 1
            or any(b.get("alternate_staff") or b["clef"] not in ("G2", "F4") for b in (before, bar, after))
            or bar["clef"] != after["clef"] or any(e["start"] != "0" for e in bar["events"])
            or any(not issue.startswith("拍数 ") for issue in bar["issues"])
            or before["issues"] or after["issues"] or before["end"] != before["expected"]
            or after["end"] != after["expected"] or bar["marks"] or bar["transpose"]
            or not 0 < Fraction(bar["end"]) < Fraction(bar["expected"])
            or not 1 <= len(bar["events"]) <= 2):
        return False
    key = tail.findtext("attributes/key/fifths")
    if (key not in {str(n) for n in range(-7, 8) if n} or key == before["key"]
            or any(len(m.findall("attributes/key")) != 1 or len(m.findall("attributes/key/fifths")) != 1
                   for m in (tail, opening))
            or key != opening.findtext("attributes/key/fifths")
            or len(opening.findall("attributes/time")) != 1 or after["meter"] == before["meter"]):
        return False
    if tail.find("backup") is not None:
        if ([n.tag for n in tail] != ["attributes", "note", "backup", "note"]
                or tail.findtext("backup/duration") != tail.findtext("note/duration")):
            return False
    allowed = {"attributes", "key", "fifths", "note", "pitch", "rest", "display-step", "display-octave",
               "step", "alter", "octave", "duration", "voice", "type", "dot", "stem", "backup", "chord"}
    return (len(tail.findall("attributes")) == len(tail.findall("attributes/key")) == 1
            and all(e.tag in allowed and not e.attrib.keys() - {"default-x", "default-y"}
                    for child in tail for e in child.iter()))


def compact(folder, root, coords, check):
    """Only a freshly generated initial draft can omit this duplicate. Keep the raw XML."""
    part = root.find("part")
    if len(part) != len(coords) or any(m.tag != "measure" for m in part):
        return []
    bars = music.inspect(root)
    source = folder / "source"
    drop = set()
    for i in range(1, len(coords)-1):
        left, tail, opening = coords[i-1:i+2]
        if not (left["page"] == tail["page"] == opening["page"]-1
                and left["box"][2] == tail["box"][0] and abs(left["box"][1]-tail["box"][1]) <= 4
                and part[i-1].findtext("barline/bar-style") == "light-light"
                and part[i+1].find("attributes/key") is not None and part[i+1].find("attributes/time") is not None
                and bars[i-1]["meter"] != bars[i+1]["meter"] and bars[i-1]["key"] != bars[i+1]["key"]):
            continue
        check()
        if same_header(*(adapters.load(source / f"bar{j}.png") for j in (i, i+1))):
            if candidate(*part[i-1:i+2], *bars[i-1:i+2]):
                drop.add(i)
            else:
                # A complete chord or missing key in OMR is not permission
                # to discard a measure, even when the two images look alike.
                tail["possible_courtesy"] = True
    if not drop:
        return []
    keep, warnings = [], []
    for i, coord in enumerate(coords):
        if i in drop:
            keep[-1]["courtesy"] = coord["box"]
            warnings.append(len(keep)-1)
            continue
        if len(keep) != i:
            check()
            (source / f"bar{len(keep)}.png").write_bytes(adapters.safe(source / f"bar{i}.png").read_bytes())
        keep.append(coord)
    if all(m.get("number") == str(n) for n, m in enumerate(part, 1)):
        for n, m in enumerate((m for i, m in enumerate(part) if i not in drop), 1):
            m.set("number", str(n))
    part[:] = [m for i, m in enumerate(part) if i not in drop]
    coords[:] = keep
    return warnings
