"""Compare a printed transposing part label and the placement of a clef across a break.

Neither a name nor a matching note contour determines the sounding octave.
Keep the source and the MusicXML unchanged. These checks only add local warnings.
"""

import re
from fractions import Fraction

from . import compare

PART = "楽器名の調と移調指定を照合できません。パート全体の記譜音と実音・オクターブを確認してください"
EDGE = "段の切替で音部記号の位置が異なります。前の小節末と次の段頭を確認してください"


def labelled(label, box):
    (l, t, r, b), (x, y, end, low), pitch = label
    left, top, right, bottom = box
    space = (bottom-top)/12
    center = (top+bottom)/2
    return (type(pitch) is int and pitch in (3, 5, 9, 10) and space >= 4
            and 0 <= l < r < x < end < right and left <= x <= left+20*space
            and 0 < b-t <= 3*space and abs((b+t)/2-center) <= space
            and .2*space <= x-r <= 5*space and 1.4*space <= end-x <= 3.5*space
            and 2.5*space <= low-y <= 8*space and top < y < center < low < bottom)


def transposition(measure, pitch):
    declared = []
    for node in measure:
        if node.tag == "note":
            break
        if node.tag == "attributes":
            declared.extend(node.findall("transpose"))
    return matches(declared, pitch)


def matches(declared, pitch):
    if len(declared) != 1:
        return False
    item = declared[0]
    raw = item.findtext("chromatic", "").strip()
    if (len(raw) > 32 or not re.fullmatch(r"[+-]?[0-9]{1,3}(?:\.0*)?", raw)
            or item.attrib.keys() - {"number"} or not re.fullmatch(r"\+?0*1", item.get("number", "1").strip())
            or len(item.findall("chromatic")) != 1 or item.find("double") is not None):
        return False
    value = int(raw.partition(".")[0])
    return -48 <= value <= 48 and value % 12 == pitch


def openings(measures):
    active = None
    for m in measures:
        first = None
        for node in m:
            if node.tag == "attributes" and node.find("clef") is not None:
                clef = node.find("clef")
                active = None
                if (len(node.findall("clef")) == 1 and clef.get("number", "1") == "1"
                        and clef.find("clef-octave-change") is None):
                    active = clef.findtext("sign", "") + clef.findtext("line", "")
            if node.tag == "note" and first is None:
                first = active or ""
        yield first


def clef(image, *, opening):
    """Find a G loop or an F body with both dots. A changing clef may be cue sized."""
    if image is None or image.height != 192 or image.width >= 1600:
        return None
    sample = image.copy()
    if opening:
        # The printed measure number can be directly above the clef.
        sample.paste(255, (0, 0, sample.width, 32))
    boxes = list(compare.symbols(sample, min_width=3, edges=True))
    for j, (x, top, end, bottom) in enumerate(boxes):
        if opening:
            if x > 32:
                break
            if 32 <= end-x <= 50 and 34 <= top <= 52 and 143 <= bottom <= 165:
                return "G2"
        elif (end < image.width-58 or x < 20):
            continue
        elif 25 <= end-x <= 38 and 50 <= top <= 60 and 140 <= bottom <= 151:
            return "G2"
        if (not 21 <= end-x <= 45 or not 62 <= top <= 72 or not 105 <= bottom <= 125
                or j+1 == len(boxes)):
            continue
        a, t, r, b = boxes[j+1]
        if 0 <= a-end <= 9 and 3 <= r-a <= 10 and 65 <= t < b <= 96:
            dots = compare.groups(y for y in range(t, b) if 2 < y % 16 < 14
                                  and any(sample.getpixel((i, y)) < 145 for i in range(a, r)))
            if len(dots) == 2 and dots[0][-1] < 80 < dots[1][0]:
                return "F4"


def sounding_scope(measures, pitch, check):
    """Resolve a suspect first label in score time, including rewound voices."""
    pending = True
    divisions = 1
    for index, measure in enumerate(measures):
        check()
        now, anchor = Fraction(), None
        changes, notes = {}, []
        try:
            for node in measure:
                if node.tag == "attributes":
                    if node.find("divisions") is not None:
                        divisions = int(node.findtext("divisions"))
                        if not 0 < divisions <= 10000000:
                            raise ValueError
                    for trans in node.findall("transpose"):
                        changes.setdefault(now, []).append(trans)
                elif node.tag in ("backup", "forward", "note"):
                    if node.tag == "note":
                        if node.find("chord") is None:
                            anchor = now
                        elif anchor is None:
                            raise ValueError
                        if node.find("pitch") is not None:
                            notes.append((anchor, node.findtext("staff", "1").strip()))
                        if node.find("chord") is not None or node.find("grace") is not None:
                            continue
                    else:
                        anchor = None
                    value = int(node.findtext("duration"))
                    if value <= 0:
                        raise ValueError
                    now += Fraction(-value if node.tag == "backup" else value, divisions)
                    if now < 0:
                        raise ValueError
        except (ValueError, TypeError, ArithmeticError):
            pending = True
            if index and measure.find("note/pitch") is not None:
                yield index
            continue
        events = iter(sorted(changes))
        at = next(events, None)
        affected = False
        for onset, staff in sorted(notes):
            while at is not None and at <= onset:
                pending = not matches(changes[at], pitch)
                at = next(events, None)
            if pending or not re.fullmatch(r"\+?0*1", staff):
                affected = True
        if at is not None:
            pending = not matches(changes[max(changes)], pitch)
        if index and affected:
            yield index


def label_holds(root, pages, coords, check):
    """A printed transposing instrument without its transposition in the score."""
    if len(root.findall("part")) != 1:
        return
    measures = root.findall("part/measure")
    if len(coords) != len(measures) or not measures or root.find(".//multiple-rest") is not None:
        return
    if coords[0]["page"] > len(pages):
        return
    page = pages[coords[0]["page"]-1]
    label = page.get("transposing_label")
    if label and labelled(label, coords[0]["box"]) and not transposition(measures[0], label[2]):
        yield 0, PART
        for i in sounding_scope(measures, label[2], check):
            yield i, PART


def holds(root, pages, coords, source, drawn, check):
    """Compare both sides of the same system/page transition, not the XML offset alone."""
    if len(root.findall("part")) != 1:
        return
    measures = root.findall("part/measure")
    if len(coords) != len(measures) or not measures or root.find(".//multiple-rest") is not None:
        return
    yield from label_holds(root, pages, coords, check)
    if any(node.text != "1" for node in root.findall(".//staves")):
        return
    active = list(openings(measures))
    for i in range(1, len(measures)):
        a, b = coords[i-1], coords[i]
        if a["page"] == b["page"] and abs(a["box"][1]-b["box"][1]) < (a["box"][3]-a["box"][1])/3:
            continue
        check()
        changed = {active[i-1], active[i]} == {"F4", "G2"}
        for index, opening in ((i, True), (i-1, False)):
            if not opening and not changed:
                continue
            before = clef(source(index), opening=opening)
            after = clef(drawn(index), opening=opening)
            if (before != after and changed) or {before, after} == {"F4", "G2"}:
                yield i-1, EDGE
                yield i, EDGE
                break
