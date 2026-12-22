"""Check an isolated two-stroke single-note tremolo without deleting an apparent chord."""

from . import compare, music
from .music import require


def chords(nodes, members, links, bounds):
    """Use Audiveris links even for chords. A stripe may itself be a spurious notehead."""
    stems = {}
    for target, owners in links.items():
        if nodes[target].tag == "stem" and len(owners) == 1:
            stems.setdefault(owners[0], []).append(target)
    rows = []
    for chord, children in members.items():
        if not children:
            continue
        try:
            heads = sorted((bounds(nodes[k]), k) for k in children)
            l, t, r, b = max((box for box, _ in heads), key=lambda box: box[3])
            stem = None
            if (len(heads) <= 2 and all(nodes[k].get("shape") == "NOTEHEAD_VOID" for _, k in heads)
                    and len(stems.get(chord, ())) == 1):
                stem = bounds(nodes[stems[chord][0]])
            rows.append(((l+r)/2, (t+b)/2, stem, len(heads)))
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            return []
    return sorted(rows, key=lambda tup: tup[0])


def targets(chords, left, top, right, bottom):
    scale = (bottom-top)/192
    here = [(x, y, stem, n) for x, y, stem, n in chords if left <= x < right and top < y < bottom]
    if not 1 <= len(here) <= 64 or not (scale > 0 and 80 <= (right-left)/scale < 1600):
        return []
    result = []
    for j, (x, y, stem, count) in enumerate(here):
        if not stem:
            continue
        a, t, b, low = stem
        cx = (a+b)/2
        if not (6 <= (cx-x)/scale <= 13 and 43 <= (y-t)/scale <= 62
                and abs(low-y)/scale <= 11 and (b-a)/scale <= 6):
            continue
        pos = round((cx-left)/scale)
        height = round((y-top)/scale)
        prev = (here[j-1][0]-left)/scale if j else -48
        following = (here[j+1][0]-left)/scale if j+1 < len(here) else (right-left)/scale+48
        if min(pos-prev, following-pos) < 30:
            continue
        result.append((j, len(here), count, pos, height, prev, following))
    return result


def strokes(image, x, y):
    """Two disconnected slashes crossing the stem of an otherwise hollow half note."""
    require(25 <= x <= image.width-14 and 68 <= y <= 156)

    def dark(dx, dy):
        return image.getpixel((x+dx, y+dy)) < 135

    require(sum(dark(0, t) for t in range(-54, -6)) >= 45)
    require(sum(dark(d, t) for d in range(-14, -6) for t in range(-4, 5)) < 40)
    require(all(sum(dark(d, t) for d in range(-14, -6)) >= 4 for t in (-5, 5)))
    require(all(sum(dark(d, t) for t in range(-5, 6)) >= 5 for d in (-18, -1)))
    require(not any(dark(d, t) for d in (*range(-21, -12), 12, 13) for t in range(-56, -12)
                    if y+t < 62 or y+t > 130 or 2 < (y+t) % 16 < 14))
    # A third slash may sit just above the head, below both measured runs.
    require(not any(dark(d, t) for d in (*range(-8, -2), *range(3, 9)) for t in range(-17, -8)
                    if y+t < 62 or y+t > 130 or 2 < (y+t) % 16 < 14))

    def lines(dx):
        runs = [r for r in compare.groups(t for t in range(-55, -15) if dark(dx, t)) if len(r) > 3]
        require(len(runs) == 2 and all(5 <= len(r) <= 11 for r in runs))
        require(10 <= runs[1][0]-runs[0][0] <= 16 and runs[0][-1]+(3 if abs(dx) >= 5 else 1) < runs[1][0])
        return [sum(r)/len(r) for r in runs]

    for d in (-4, -3, -2, 2, 3, 4):
        lines(d)
    for d in (5, 6, 7):
        require(all(2 <= l-r <= 8 for l, r in zip(lines(-d), lines(d))))


def find(image):
    if image is None or image.height != 192 or not 80 <= image.width < 1600:
        return []
    result = []
    for left, top, end, low in compare.symbols(image):
        if not 26 <= end-left <= 34 or not 56 <= low-top <= 68:
            continue
        y = round((low-8)/8)*8
        for x in range(left+17, min(left+23, end-6)):
            try:
                strokes(image, x, y)
                result.append((x, y))
                break
            except music.Problem:
                continue
    return result


def simple(node, allowed, nested=()):
    tags = [child.tag for child in node]
    return (len(tags) == len(set(tags)) and set(tags) <= allowed
            and all(not len(child) or child.tag in nested for child in node))


def represented(measure, native, index, count):
    notes = measure.findall("note")
    chords = native.findall("voice/Chord")
    xml = len(notes) == count and not any(
        n.tag in ("chord", "backup", "rest", "grace", "forward", "cue") for n in measure.iter()
    )
    mscz = (len(native.findall("voice")) == 1 and len(chords) == count
            and native.find("voice/Rest") is None)
    if xml:
        note = notes[index]
        marks = note.findall("notations/ornaments/tremolo")
        ticks = note.findtext("duration", "")
        xml = (simple(note, {"pitch", "duration", "voice", "type", "staff", "stem", "notations"},
                      {"pitch", "notations"})
               and ticks.isascii() and ticks.isdigit() and bool(ticks.strip("0"))
               and note.findtext("type") == "half" and note.find("pitch") is not None
               and simple(note.find("pitch"), {"step", "alter", "octave"})
               and note.findtext("pitch/step") in tuple("CDEFGAB")
               and note.findtext("pitch/octave") in tuple("012345678")
               and all(n.get("print-object", "yes") == "yes" for n in note.iter())
               and note.findtext("stem", "up") == "up"
               and len(marks) == 1 and not len(marks[0])
               and len(note.find("notations")) == len(note.find("notations/ornaments")) == 1
               and marks[0].get("type") == "single" and marks[0].text == "2")
    if mscz:
        chord = chords[index]
        mscz = (simple(chord, {"eid", "durationType", "StemDirection", "TremoloSingleChord", "Note"},
                       {"Note", "TremoloSingleChord"})
                and chord.findtext("durationType") == "half" and chord.findtext("StemDirection", "up") == "up"
                and chord.find("Note") is not None and simple(chord.find("Note"), {"eid", "pitch", "tpc"})
                and chord.find("Note/pitch") is not None
                and all(v.text == "1" for v in chord.findall(".//visible"))
                and chord.find("TremoloSingleChord") is not None
                and simple(chord.find("TremoloSingleChord"), {"eid", "subtype"})
                and chord.findtext("TremoloSingleChord/subtype") == "r16")
    return xml, mscz


def inspect(candidates, source, drawn, measure, native, observed=None):
    """Only report correspondence problems. Never infer permission to remove a chord tone."""
    if not candidates:
        return
    printed = find(source)
    if not printed:
        return
    visible = find(drawn)
    for index, count, heads, x, y, prev, following in candidates:
        matches = [(cx, cy) for cx, cy in printed if abs(cx-x) <= 3 and abs(cy-y) <= 3]
        if len(matches) != 1:
            continue
        if observed is not None:
            observed.add(("single16", index, matches[0]))
        if heads > 1:
            yield "原譜の2本線のトレモロと和音の符頭が重なる可能性があります。構成音を確認してください"
            continue
        xml, mscz = represented(measure, native, index, count)
        radius = min(24, (x-prev)/3, (following-x)/3)
        picture = sum(abs(cx*source.width/drawn.width-x) <= radius and abs(cy-y) <= 3 for cx, cy in visible) == 1
        errors = [key for key, ok in (("MusicXML", xml), ("MuseScore", mscz), ("再描画", picture)) if not ok]
        if errors:
            yield f"原譜の2本線のトレモロと{'・'.join(errors)}の対応を確認してください"
