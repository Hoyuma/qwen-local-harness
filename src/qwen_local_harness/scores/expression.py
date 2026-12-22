"""Corroborate a bounded set of printed signs. Discrepancies only defer, never repair."""

import re
import zipfile
from xml.etree import ElementTree as ET
from collections import defaultdict

from . import single_tremolo
from .music import require

_DYNAMIC = ("pp", "p", "mp", "mf", "f", "ff")
_WORDS = ("arco", "pizz.", "dolce", "cantabile", "con sord.", "senza sord.")
_SHAPES = {
    **{("dynamics", "DYNAMICS_"+v.upper()): v for v in _DYNAMIC},
    ("articulation", "ACCENT"): "accent", ("articulation", "TENUTO"): "tenuto",
    ("articulation", "STACCATO"): "staccato", ("ornament", "TR"): "trill-mark",
    ("bow", "BOW_UP"): "up-bow", ("bow", "BOW_DOWN"): "down-bow",
    ("tuplet", "TUPLET_THREE"): "triplet",
}
_NAMES = {
    "fermata": "フェルマータ", "accent": "アクセント", "staccato": "スタッカート",
    "tenuto": "テヌート", "trill-mark": "トリル", "up-bow": "上げ弓",
    "down-bow": "下げ弓", "harmonic": "ハーモニクス", "triplet": "3連符",
}


def bounds(node):
    b = node.find("bounds")
    x, y, w, h = (int(b.get(k)) for k in ("x", "y", "w", "h"))
    require(w > 0 and h > 0)
    return x, y, x+w, y+h


def center(box):
    l, t, r, b = box
    return (l+r)/2, (t+b)/2


def graph(sheet, boxes, *, stems=None):
    """One staff per system. Confirm graph edges, stack bounds and each attachment."""
    rows = []
    for system in sheet.findall(".//system"):
        require(len(system.findall("part/staff")) == 1)
        nodes = {n.get("id"): n for n in system.findall(".//inters/*")}
        members, links = defaultdict(list), defaultdict(list)
        for rel in system.findall(".//relation"):
            src, dst = rel.get("source"), rel.get("target")
            if rel.find("containment") is not None and nodes[src].tag == "head-chord" and nodes[dst].tag == "head":
                members[src].append(dst)
            elif dst in nodes and rel.find("chord-" + nodes[dst].tag) is not None:
                links[dst].append(src)
        heads = {v[0]: center(bounds(nodes[v[0]])) for v in members.values() if len(v) == 1}
        marks = []
        for k, chords in links.items():
            n = nodes[k]
            value = _SHAPES.get((n.tag, n.get("shape")))
            if (not value or len(chords) != (3 if value == "triplet" else 1)
                    or len(set(chords)) != len(chords) or any(len(members[c]) != 1 for c in chords)):
                continue
            marks.append((value, bounds(n), [members[c][0] for c in chords]))
        if stems is not None:
            chords = single_tremolo.chords(nodes, members, links, bounds)
        for j, stack in enumerate(system.findall("stack")):
            require(len(rows) < len(boxes) and not stack.get("special"))
            left, top, right, low = boxes[len(rows)]
            space = (low-top)/12
            a, b = (float(stack.get(key)) for key in ("left", "right"))
            require(space >= 4 and abs(b-right) <= space/2
                    and (abs(a-left) <= space/2 or j == 0 and left <= a < right))
            row = sorted((x, y, k) for k, (x, y) in heads.items() if a <= x < b and top < y < low)
            pos = {h[2]: i for i, h in enumerate(row)}
            items = []
            for value, box, ids in marks:
                if any(k not in pos for k in ids):
                    continue
                indices = sorted(pos[k] for k in ids)
                if indices[-1]-indices[0]+1 == len(indices):
                    items.append((value, box, indices[len(indices)//2]))
            if stems is not None:
                stems[len(rows)] = single_tremolo.targets(chords, left, top, right, low)
            rows.append((row, items))
    require(len(rows) == len(boxes))
    return rows


def arch(image, x, y):
    """Large dot mistaken for staccato. Require the full arc and both white gaps."""
    if not (22 <= x <= image.width-23 and 23 <= y <= 57):
        return False

    def ink(l, t, r, b):
        return sum(image.crop((x+l, y+t, x+r, y+b)).histogram()[:160])

    return (ink(-6, -18, 6, -14) >= 35 and ink(-3, -3, 3, 2) >= 26
            and ink(-4, -10, 4, -6) <= 3 and ink(-19, -6, -14, 0) >= 10
            and ink(14, -6, 19, 0) >= 10 and ink(-13, -4, -7, 0)+ink(7, -4, 13, 0) <= 3
            and ink(-20, 5, 20, 7)+ink(-8, -23, 8, -21) <= 4)


def signs(box, row, labels, image):
    """Prefer visible glyphs to graph fragments such as the p and dot of pizz."""
    left, top, right, low = box
    scale = (low-top)/192
    heads, marks = row
    if not heads or len(heads) > 64 or len(marks) > 64 or image.height != 192:
        return
    regions = []
    for name, l, t, r, b in labels:
        if not (name in _WORDS + _DYNAMIC or name in _NAMES or re.fullmatch(r"quarter=(?:[2-9][0-9]|[12][0-9]{2}|300)", name)):
            continue
        x, y = center((l, t, r, b))
        if not (left < l < r < right and top-12*scale < t < b < low+12*scale):
            continue
        direction = name in _WORDS or name.startswith("quarter=")
        if direction and (b > top+62*scale or t < top-12*scale):
            continue
        near = sorted((abs(a-(l+10*scale if direction else x)), i) for i, (a, _, _) in enumerate(heads))
        if not direction and (near[0][0] > 16*scale or len(near) > 1 and near[1][0]-near[0][0] < 6*scale):
            continue
        if direction and not (l-8*scale <= heads[0][0] <= r+8*scale and near[0][1] == 0):
            continue
        regions.append((l, t, r, b))
        yield name, (l, t, r, b), near[0][1]
    for name, area, i in marks:
        x, y = center(area)
        if any(l-scale <= x <= r+scale and t-scale <= y <= b+scale for l, t, r, b in regions):
            continue
        if abs(heads[i][0]-x) > 16*scale:
            continue
        if name == "staccato":
            # A loose dot could be punctuation. Only the large dot under
            # a complete arch is informative without a visible PDF glyph.
            w, h=(area[2]-area[0])/scale, (area[3]-area[1])/scale
            if not (7 <= w <= 12 and 7 <= h <= 12 and arch(image, round((x-left)/scale), round((y-top)/scale))):
                continue
            name, area = "fermata", (x-20*scale, y-20*scale, x+20*scale, y+4*scale)
        yield name, area, i


def represented(name, m, native, position):
    """Compare semantics independently in both file formats."""
    directions, events = [], []
    index = 0
    for item in m:
        if item.tag == "note" and item.find("pitch") is not None:
            index += 1
        if item.tag == "direction" and index == position and item.findtext("offset", "0") == "0":
            directions.append(item)
    index = 0
    for item in native.findall("voice/*"):
        if item.tag == "Chord":
            index += 1
        elif index == position:
            events.append(item)
    if name in _DYNAMIC:
        return (any(z.find("direction-type/dynamics/" + name) is not None for z in directions),
                any(z.tag == "Dynamic" and z.findtext("subtype") == name for z in events))
    if name in _WORDS:
        return (any((z.findtext("direction-type/words") or "").strip() == name for z in directions),
                any((z.findtext("text") or "").strip() == name for z in events
                    if z.tag in ("StaffText", "SystemText", "PlayTechAnnotation")))
    if name.startswith("quarter="):
        bpm = name[8:]
        xml = any(t.findtext("beat-unit") == "quarter" and t.find("beat-unit-dot") is None
                  and t.findtext("per-minute") == bpm for z in directions
                  for t in z.findall("direction-type/metronome"))
        native_tempo = [z for z in events if z.tag == "Tempo"]
        return xml, len(native_tempo) == 1 and abs(float(native_tempo[0].findtext("tempo", "0"))*60-int(bpm)) < .01
    notes = [z for z in m.findall("note") if z.find("pitch") is not None]
    chords = native.findall(".//Chord")
    if name == "triplet":
        trio = notes[position-1:position+2]
        xml = (len(trio) == 3 and trio[0].find("notations/tuplet[@type='start']") is not None
               and trio[-1].find("notations/tuplet[@type='stop']") is not None
               and all(t.findtext("time-modification/actual-notes") == "3"
                       and t.findtext("time-modification/normal-notes") == "2" for t in trio))
        seen = 0
        for item in native.findall("voice/*"):
            if item.tag == "Chord":
                seen += 1
            if item.tag == "Tuplet" and seen == position-1:
                return xml, (item.findtext("actualNotes") == "3" and item.findtext("normalNotes") == "2"
                             and item.findtext("Number/text") == "3")
        return xml, False
    xml = notes[position].find(".//"+name) is not None
    if name == "fermata":
        return xml, any(z.tag == "Fermata" for z in events)
    signs = {"trill-mark": "ornamentTrill", "up-bow": "stringsUpBow", "down-bow": "stringsDownBow",
             "harmonic": "stringsHarmonic", "staccato": "articStaccato",
             "tenuto": "articTenuto", "accent": "articAccent"}
    return xml, any(z.text in (signs[name], signs[name]+"Above", signs[name]+"Below")
                    for z in chords[position].findall(".//subtype"))


def anchors(source_box, heads, drawn):
    """Project each mark to one chord. Avoid borrowing a neighbouring glyph."""
    from . import compare
    if drawn is None or drawn.height != 192:
        return []
    left, _, right, _ = source_box
    mid = drawn.copy()
    mid.paste(255, (0, 0, mid.width, 64))
    mid.paste(255, (0, 130, mid.width, 192))
    visible = [(l+r)//2 for l, _, r, _ in compare.head_boxes(mid)]
    if len(visible) == len(heads):
        return visible
    return [round((x-left)*drawn.width/(right-left)) for x, _, _ in heads]


def overlap(source, target, area, centers, position, shift):
    """Bounded shape comparison in the same staff-side strip, normalised to 16px/space."""
    l, t, r, b = area
    if not target or not centers or target.height != 192 or not (2 <= r-l <= 144 and 2 <= b-t <= 54):
        return None
    if t < 0 or b > 192 or l < 0 or r > source.width:
        return None
    def masks(im):
        w = im.width
        raw = im.tobytes().translate(bytes([1]*160+[0]*96))
        return [int.from_bytes(raw[i:i+w], "little") for i in range(0, len(raw), w)]
    pattern = masks(source.crop(area))
    amount = sum(v.bit_count() for v in pattern)
    if amount < 6:
        return None
    width, height = r-l, b-t
    x = centers[position] + shift - width//2
    margin = min(16, min((abs(c-centers[position])//3 for i, c in enumerate(centers) if i != position), default=16))
    x1, x2 = max(0, x-margin), min(target.width, x+width+margin)
    y1, y2 = max(0, t-27), min(192, b+27)
    if b <= 62:
        y2 = min(y2, 63)
    if t >= 130:
        y1 = max(y1, 130)
    if x2-x1 < width or y2-y1 < height:
        return None
    sample = masks(target.crop((x1, y1, x2, y2)))
    focus = (1 << (8*width))-1
    best = 0
    for x in range(0, x2-x1-width+1, 2):
        col = [(v>>(8*x)) & focus for v in sample]
        for y in range(0, len(col)-height+1, 2):
            region = col[y:y+height]
            count = sum(v.bit_count() for v in region)
            if 2*min(count, amount) <= best*(count+amount):
                continue
            common = sum((a & b).bit_count() for a, b in zip(pattern, region))
            best = max(best, 2*common/(count+amount))
            if best >= .68:
                return best
    return best


def inspect(box, row, labels, source, drawn, measure, native, *, observed=None):
    """Missing symbols are warnings; agreement is not an accuracy claim."""
    if source is None:
        return
    heads = row[0]
    if (len(heads) != len(measure.findall("note/pitch")) or len(heads) != len(native.findall(".//Chord"))
            or measure.find("backup") is not None or measure.find("note/chord") is not None):
        return
    left, top, right, low = box
    scale = (low-top)/192
    if abs(source.width-(right-left)/scale) > 2 or any(
            b[0]-a[0] < 10*scale for a, b in zip(heads, heads[1:])):
        return
    centers = anchors(box, heads, drawn)
    for name, (l, t, r, b), position in signs(box, row, labels, source):
        area = tuple(round(a/scale) for a in (l-left, t-top, r-left, b-top))
        x, y, u, v = area
        if not (0 <= x < u <= source.width and -12 <= y < v <= 204 and 2 <= u-x <= 144 and 2 <= v-y <= 54):
            continue
        if v <= 0 or y >= 192:
            continue
        patch = source.crop((x, max(0, y), u, min(192, v)))
        if sum(patch.histogram()[:160]) < max(6, patch.width*patch.height//24):
            continue
        xml, mscz = represented(name, measure, native, position)
        shift = round(((l+r)/2-heads[position][0])/scale)
        score = overlap(source, drawn, area, centers, position, shift)
        if observed is not None:
            observed.add((name, position, area))
        if not xml or not mscz or score is None or score < .48:
            label = _NAMES.get(name, name.replace("quarter=", "♩="))
            mismatches = [key for key, ok in (("MusicXML", xml), ("MuseScore", mscz),
                          ("再描画", score is not None and score >= .48)) if not ok]
            yield f"原譜の「{label}」と{'・'.join(mismatches)}の対応を確認してください"


def collect(offset, sheet, boxes, page, destination):
    try:
        labels = page.get("expressions", [])
        require(len(labels) <= 128)
        stems = {}
        for j, row in enumerate(graph(sheet, boxes, stems=stems)):
            if row[1] or labels or stems.get(j):
                destination[offset+j] = boxes[j], row, labels, stems.get(j)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError):
        return


def holds(folder, state, check, *, observations=None, strict_context=False):
    from . import pipeline, proof, recovery, staff_context

    if not (state.get("mapped") and state.get("page") and (folder.parent/"segments").is_dir()):
        return []
    pending = []
    rev = folder/state["best"]
    if state.get("kind") == "pdf" and (folder/"mapping.json").is_file():
        try:
            pages = pipeline.read_json(folder/"mapping.json")
            coords = pipeline.read_json(folder/"source/map.json")
            for i, reason in staff_context.holds(
                pipeline.score(rev), pages, coords,
                lambda k: pipeline.crop(folder/"source", k), lambda k: pipeline.crop(rev, k), check,
            ):
                pending.append(dict(index=i, reason=reason, expression=True, deferred=True))
        except (OSError, ValueError, IndexError, ArithmeticError, TypeError, KeyError, ET.ParseError):
            check()
            require(not strict_context, "段頭と移調を照合できません")
    try:
        rows = {}
        for _ in recovery.pages(folder, state, check, expression_rows=rows):
            pass
        if not rows:
            return pending
        measures = pipeline.score(rev).findall("part/measure")
        native = proof.native(rev).findall("./Score/Staff/Measure")
        require(len(measures) == len(native) == state["measures"])
        for i, (box, row, labels, stems) in rows.items():
            check()
            try:
                source = pipeline.crop(folder/"source", i)
                drawn = pipeline.crop(rev, i)
                observed = observations.setdefault(i, set()) if observations is not None else None
                for reason in single_tremolo.inspect(stems, source, drawn, measures[i], native[i], observed):
                    pending.append(dict(index=i, reason=reason, expression=True, deferred=True))
                for reason in inspect(box, row, labels, source, drawn, measures[i], native[i], observed=observed):
                    pending.append(dict(index=i, reason=reason, expression=True, deferred=True))
            except (OSError, ValueError, IndexError, ArithmeticError, TypeError, KeyError):
                pending.append(dict(index=i, reason="原譜の記号を再描画と照合できません",
                                    expression=True, deferred=True))
    except (OSError, ValueError, IndexError, ArithmeticError, TypeError, KeyError, ET.ParseError, zipfile.BadZipFile):
        check()
    return pending


def guard(folder, state, check, candidate, targets, *, clef_review=False):
    """A saved offer may predate the audit. Check both versions before use."""
    registered = [h for h in state["holds"] if h.get("expression")]
    before, after = {}, {}
    original = holds(folder, state, check, observations=before, strict_context=clef_review)
    # Only the first, independently re-rendered clef-return draft can
    # coexist with a pending part label. Never clear a registered hold.
    from . import staff_context
    if clef_review:
        require(state.get("initial") == state["best"] and not state.get("notes_audited")
                and not state.get("history") and not state.get("previous_review")
                and not state.get("checked") and not state.get("pending")
                and state.get("operation") not in ("resume", "recheck")
                and not any(h.get("scope") == "score" for h in state["holds"]))
    def independent(item):
        return clef_review and item["reason"] == staff_context.PART
    require(not any(h["index"] in targets for h in registered)
            and not any(h["index"] in targets and not independent(h) for h in original),
            "原譜の記号と再描画を確認してください")
    revised = holds(folder, dict(state, best=candidate), check, observations=after, strict_context=clef_review)
    require(all(items <= after.get(i, set()) for i, items in before.items()),
            "再描画後に原譜の記号を再照合できません")
    known = {(h["index"], h["reason"]) for h in original}
    if clef_review:
        require({h["index"] for h in revised if independent(h)}
                == {h["index"] for h in original if independent(h)}, "移調の確認範囲が変わりました")
    require(all((h["index"] not in targets or independent(h))
                and (h["index"], h["reason"]) in known for h in revised),
            "再描画後の記号と原譜が一致しません")
    return original, revised
