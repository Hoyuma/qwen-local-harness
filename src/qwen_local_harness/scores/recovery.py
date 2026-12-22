"""Recover dropped suffixes from Audiveris' pre-export graph, never from model-generated notes."""

import copy
import json
import re
import zipfile
from fractions import Fraction as Q
from xml.etree import ElementTree as ET

from . import adapters, compare, geometry, grace, music, notation, rescan
from .music import require


def staff_pitch(position, clef):
    octave, step = divmod((34 if clef == "G2" else 22) - position, 7)
    require(0 <= octave <= 8)
    return "CDEFGAB"[step] + str(octave)


def graph_rows(sheet, boxes, omitted=None, splits=None):
    """Bind by page, staff and both edges. Never match by printed measure number."""
    rows = []
    for system in sheet.findall(".//system"):
        require(len(system.findall("part/staff")) == 1)
        nodes = {n.get("id"): n for n in system.findall(".//inters/*")}
        alters = {}
        for rel in system.findall(".//relation"):
            if rel.find("alter-head") is not None:
                target = rel.get("target")
                require(target not in alters)
                alters[target] = nodes[rel.get("source")].get("shape")
        symbols = []
        for n in nodes.values():
            if n.tag not in ("head", "alter", "rest", "beam", "flag", "time-whole", "augmentation-dot"):
                continue
            box = n.find("bounds")
            if box is not None:
                x, y, w, h = (int(box.get(k)) for k in ("x", "y", "w", "h"))
                symbols.append((x + w / 2, y + h / 2, w, n))
        stacks = iter(system.findall("stack"))
        for stack in stacks:
            if stack.get("special") == "CAUTIONARY":
                x, end = (round(float(stack.get(k))) for k in ("left", "right"))
                if len(rows) < len(boxes) and boxes[len(rows)][::2] == [x, end]:
                    rows.append([])
                elif (
                    omitted is not None
                    and rows
                    and stack.get("expected") == "1"
                    and stack.get("duration") == "0"
                    and stack is system.findall("stack")[-1]
                ):
                    _, top, right, low = boxes[len(rows) - 1]
                    if x == right and (low - top) * 0.5 < end - x <= (low - top) * 2.5:
                        omitted[len(rows) - 1] = [x, top, end, low]
                continue
            require(len(rows) < len(boxes))
            left, top, right, bottom = boxes[len(rows)]
            space = (bottom - top) / 12
            edge = stack
            if splits and len(rows) in splits:
                seam = splits[len(rows)]
                edge = next(stacks, None)
                require(
                    edge is not None
                    and abs(float(stack.get("right")) - seam) <= space / 2
                    and abs(float(edge.get("left")) - seam) <= space / 2
                )
            require(
                space >= 3
                and abs(float(stack.get("left")) - left) <= space / 2
                and abs(float(edge.get("right")) - right) <= space / 2
            )
            items = []
            for x, y, w, n in symbols:
                if left <= x < right:
                    items.append(
                        (
                            n.tag,
                            n.get("shape"),
                            n.get("pitch"),
                            alters.get(n.get("id")),
                            round((x - left) * 16 / space),
                            round((y - top) * 16 / space),
                            round(w * 16 / space),
                        )
                    )
            rows.append(sorted(items, key=lambda t: t[4]))
    require(len(rows) == len(boxes))
    return rows


def pages(folder, state, check, *, grace_rows=None, expression_rows=None):
    work = adapters.safe(folder.parent / "segments")
    coords = json.loads(adapters.safe(folder / "source/map.json").read_bytes())
    require(len(coords) == state["measures"])
    offset = 0
    for marker in sorted(work.glob("*.json"), key=lambda p: int(p.stem.split("-")[0])):
        record = json.loads(adapters.safe(marker).read_bytes())
        if record.get("split"):
            continue
        require(
            record["fingerprint"] == state["fingerprint"]
            and re.fullmatch("part-[a-z0-9_]+", record["folder"])
        )
        part = adapters.safe(work / record["folder"])
        books = list(part.glob("omr/**/*.omr"))
        if len(books) != 1:
            offset += record["total"]
            continue
        with zipfile.ZipFile(adapters.safe(books[0])) as archive:
            music.members(archive, 256 << 20)
            for j, page in enumerate(record["pages"], 1):
                check()
                boxes = [c["box"] for c in record["coords"] if c["page"] == j]
                actual = coords[offset : offset + len(boxes)]
                require(
                    boxes == [c["box"] for c in actual]
                    and all(state["page"][c["page"] - 1] == page["page"] for c in actual)
                )
                name = f"sheet#{j}/sheet#{j}.xml"
                require(archive.getinfo(name).file_size <= music.LIMIT)
                sheet = music.parse(archive.read(name), geometry=True)
                if expression_rows is not None:
                    from . import expression
                    expression.collect(offset, sheet, boxes, page, expression_rows)
                    offset += len(boxes)
                    continue
                try:
                    if boxes and actual[-1].get("courtesy"):
                        # Keep the page-end stack for the original OMR check,
                        # then omit exactly its row from the compacted draft.
                        edge = actual[-1]["courtesy"]
                        require(edge[0] == boxes[-1][2] and abs(edge[1]-boxes[-1][1]) <= 4)
                        stacks = sheet.findall(".//stack")
                        require(len(stacks) == len(boxes)+1 and not any(s.get("special") for s in stacks))
                        opening = float(stacks[0].get("left"))
                        aligned = boxes + [edge]
                        # Printed part names can lie outside Audiveris's first
                        # stack. Exclude that bar from graph recovery entirely.
                        excluded = boxes[0][0] < opening < boxes[0][2]
                        if excluded:
                            aligned[0] = [opening, *boxes[0][1:]]
                        rows = graph_rows(sheet, aligned)[:-1]
                        if excluded:
                            rows[0] = []
                        yield offset, rows, boxes, part / f"p{j - 1}.png", {}
                        offset += len(boxes)
                        continue
                    counts = {k: c["split_count"] for k, c in enumerate(actual) if "split_count" in c}
                    geometry.split_stacks(sheet, boxes, counts)
                    omitted = {}
                    splits = {k: c["stem_split"] for k, c in enumerate(actual) if "stem_split" in c}
                    rows = graph_rows(sheet, boxes, omitted, splits)
                except music.Problem:
                    rows, omitted = [[] for _ in boxes], {}
                    # A printed part name can extend the first mapped box to
                    # the left of Audiveris's first stack. Never use that bar.
                    # Keep the fallback local to grace checks, which also
                    # verify every printed head and the small slashed stem.
                    stacks = sheet.findall(".//stack")
                    if (grace_rows is not None and len(stacks) == len(boxes) and boxes
                            and not any(s.get("special") for s in stacks)):
                        try:
                            opening = float(stacks[0].get("left"))
                            require(boxes[0][0] < opening < boxes[0][2])
                            aligned = [[opening, *boxes[0][1:]], *boxes[1:]]
                            rest = graph_rows(sheet, aligned)[1:]
                            grace_rows.update(enumerate(rest, offset+1))
                        except (ValueError, TypeError, KeyError):
                            pass
                yield offset, rows, boxes, part / f"p{j - 1}.png", omitted
                offset += len(boxes)


def same_digits(image, x, width):
    """Compare the two printed time digits without the staff lines."""
    if not 16 <= width <= 32 or not width // 2 <= x < image.width - width // 2:
        return False
    top = [(i, y) for i in range(x - width // 2, x + width // 2) for y in range(67, 94) if 2 < y % 16 < 14]
    a, b = ({p for p in top if image.getpixel((p[0], p[1] + dy)) < 135} for dy in (0, 32))
    return (
        100 <= min(len(a), len(b))
        and max(len(a), len(b)) < 0.8 * len(top)
        and len(a & b) >= 0.78 * len(a | b)
    )


def brackets(image, xs):
    """Require two separate, centred triplet brackets with a gap for the numeral."""
    for j in (0, 3):
        a, mid, b = xs[j : j + 3]
        if not (14 < a < mid - 12 < mid + 12 < b < image.width - 14):
            return False

        def dark(x, y):
            return image.getpixel((x, y)) < 135

        def line(start, end, y):
            return sum(any(dark(x, k) for k in range(y - 3, y + 4)) for x in range(start, end)) > 0.76 * (
                end - start
            )

        if not any(
            line(a, mid - 12, y)
            and line(mid + 12, b, y)
            and sum(dark(x, k) for x in range(mid - 10, mid + 11) for k in range(y - 10, y + 11)) > 50
            and all(
                any(sum(dark(x, k) for k in range(y - 3, y + 18)) >= 11 for x in range(edge - 14, edge + 15))
                for edge in (a, b)
            )
            for y in range(12, 45)
        ):
            return False
    return True


def sequence(items, bar):
    """Only unambiguous single-line rhythms. Preserve every existing note and rest."""
    clef = bar["clef"]
    require(clef in ("G2", "F4") and not bar["transpose"])
    require(sum(t[0] == "alter" for t in items) == sum(t[3] is not None for t in items))
    prior = {}
    result = []
    last = -20
    for tag, shape, pitch, alter, x, y, _ in items:
        if tag in ("alter", "time-whole", "flag"):
            continue
        require(tag in ("head", "rest") and x - last >= 18)
        last = x
        if tag == "rest":
            result.append(("rest", {"HALF_REST": 2, "QUARTER_REST": 1, "EIGHTH_REST": Q(1, 2)}[shape], x))
        else:
            pos = int(pitch)
            require(abs(y - 96 - pos * 8) <= 4)
            p = staff_pitch(pos, clef)
            if alter:
                prior[p] = {"SHARP": "#", "FLAT": "b", "NATURAL": ""}[alter]
            duration = {"NOTEHEAD_BLACK": 1, "NOTEHEAD_VOID": 2}[shape]
            if any(
                t[0] == "flag" and t[1] in ("FLAG_1_UP", "FLAG_1_DOWN") and abs(t[4] - x) < 16 for t in items
            ):
                require(duration == 1)
                duration = Q(1, 2)
            result.append((p[0] + prior.get(p, "") + p[1], duration, x))
    return result


def note_for(pitch, duration, bar):
    n = ET.Element("note")
    if pitch == "rest":
        ET.SubElement(n, "rest")
    else:
        target = ET.SubElement(n, "pitch")
        ET.SubElement(target, "step").text = pitch[0]
        if len(pitch) == 3:
            ET.SubElement(target, "alter").text = "1" if pitch[1] == "#" else "-1"
        ET.SubElement(target, "octave").text = pitch[-1]
    ticks = duration * Q(bar["divisions"])
    require(ticks.denominator == 1)
    ET.SubElement(n, "duration").text = str(ticks)
    ET.SubElement(n, "voice").text = bar["events"][0]["voice"]
    ET.SubElement(n, "type").text = music.VALUES[str(duration)][0]
    if len(pitch) == 3:
        ET.SubElement(n, "accidental").text = "sharp" if pitch[1] == "#" else "flat"
    return n


def suffix(m, bar, row, image):
    events = bar["events"]
    require(events and len({e["voice"] for e in events}) == 1 and bar["end"] == bar["expected"])
    tail = -2 if m[-1].tag == "barline" else -1
    require(
        len(m.findall("backup")) == 1
        and m[tail].tag == "backup"
        and Q(m[tail].findtext("duration")) == Q(bar["expected"]) * Q(bar["divisions"])
    )
    require(
        not any(
            n.tag
            in (
                "forward",
                "tie",
                "tied",
                "chord",
                "grace",
                "cue",
                "beam",
                "time-modification",
                "offset",
                "dot",
            )
            for n in m.iter()
        )
    )
    seq = sequence(row, bar)
    require(
        len(events) < len(seq) and all((e["pitch"], Q(e["duration"])) == s[:2] for e, s in zip(events, seq))
    )
    require(all(t[0] != "flag" or t[4] < seq[len(events)][2] - 12 for t in row))
    triplets = bar["meter"] == [("4", "4")]
    if triplets:
        require(
            len(seq) == 6
            and all(p != "rest" and d == 1 for p, d, _ in seq)
            and brackets(image, [s[2] for s in seq])
        )
    else:
        require(bar["meter"] == [("2", "4")] and sum(s[1] for s in seq) == 4)
    out = copy.deepcopy(m)
    require(bar["key"] == "0" or all(p == "rest" for p, _, _ in seq[len(events) :]))
    out.remove(out[tail])
    for p, d, _ in seq[len(events) :]:
        out.insert(len(out) - (tail == -2), note_for(p, d, bar))
    if triplets:
        for start in (0, 3):
            notation.add_group(out, bar, start, 3, 2)
    return out


def hollow(im, x, y):
    if not (12 <= x < im.width - 12 and 7 <= y <= 176):
        return False

    def ink(dx):
        return sum(im.getpixel((x + dx, k)) < 135 for k in range(y - 5, y + 6))

    return (
        min(ink(-10), ink(10)) >= 8
        and ink(0) <= 5
        and all(
            any(im.getpixel((x, k)) < 135 for k in range(max(0, j - 3), j + 3))
            for j in (y - 8, y + 8)
            if j > 0
        )
    )


def stacked_strokes(im, x, y):
    # Three short diagonal strokes below the lowest head. Ignore staff lines.
    def runs(dx):
        return [
            r
            for r in compare.groups(
                k
                for k in range(y + 9, y + 57)
                if k % 16 not in (0, 1, 14, 15) and im.getpixel((x + dx, k)) < 135
            )
            if len(r) >= 3
        ]

    return any(slanted(runs(-d), runs(d)) for d in (5, 7))


def slanted(left, right):
    return len(left) == len(right) == 3 and all(
        1 <= sum(a) / len(a) - sum(b) / len(b) <= 12 for a, b in zip(left, right)
    )


def tremolo(m, bar, row, image):
    require(bar["clef"] == "G2" and bar["key"] == "0" and not bar["transpose"] and bar["expected"] == "4")
    require(all(n.findtext("type") == "whole" and n.find("pitch") is not None for n in m.findall("note")))
    require(
        not any(
            n.tag
            in ("time-modification", "forward", "grace", "offset", "tremolo", "tie", "tied", "accidental")
            for n in m.iter()
        )
    )
    heads = [t for t in row if t[0] == "head"]
    require(heads and all(t[1] == "WHOLE_NOTE" or t[0] == "augmentation-dot" for t in row))
    require(
        all(abs(t[5] - 96 - int(t[2]) * 8) <= 4 and hollow(image, t[4], 96 + int(t[2]) * 8) for t in heads)
    )
    out = copy.deepcopy(m)
    notes = out.findall("note")
    original = [music.pitch(n) for n in notes]
    strokes = compare.tremolo_strokes(image)
    if strokes:
        require(len(notes) == 1 and len(heads) == 2 and heads[0][4] < strokes[0] < strokes[1] < heads[1][4])
        pitches = [staff_pitch(int(t[2]), "G2") for t in heads]
        require(original[0] == pitches[0] and out[-1].tag == "backup" and len(out.findall("backup")) == 1)
        out.remove(out[-1])
        duration = 2
    else:
        x = heads[0][4]
        require(len(heads) == len(notes) and all(t[4] == x for t in heads))
        require(out.find("backup") is None and all(n.find("chord") is not None for n in notes[1:]))
        ys = [y for y in range(8, 121, 8) if hollow(image, x, y)]
        require(len(ys) == len(notes) + 1 and stacked_strokes(image, x, max(ys)))
        seen = [staff_pitch((y - 96) // 8, "G2") for y in ys]
        require(set(original) < set(seen) and len(set(original)) == len(notes))
        pitches = [*original, next(p for p in seen if p not in original)]
        duration = 4
    for n in notes:
        for dot in n.findall("dot"):
            n.remove(dot)
        n.find("duration").text = str(duration * Q(bar["divisions"]))
        n.find("type").text = music.VALUES[str(duration)][0]
    extra = note_for(pitches[-1], duration, bar)
    if not strokes:
        extra.insert(0, ET.Element("chord"))
    out.insert(list(out).index(notes[-1]) + 1, extra)
    notation.insert(out, bar, "pair:1:3" if strokes else "tremolo:1:3")
    return out


def sustained_bass(m, bar, row, image):
    """A separate whole below four stem-up quarter notes."""
    require(not (bar["complex"] or bar.get("protected_pitch") or bar["marks"] or bar["issues"]))
    require(bar["meter"] == [("4", "4")] and bar["clef"] in ("G2", "F4")
            and len(row) == len(bar["events"]) == 4 and image is not None and image.height == 192)
    key = int(bar["key"])
    require(-7 <= key <= 7)
    altered = ("FCGDAEB" if key > 0 else "BEADGCF")[:abs(key)]
    require(all(n.findtext("stem") == "up" and music.plain_note(n)
                and n.findtext("voice", "1") == "1" for n in m.findall("note")))
    require(len(m.findall("note")) == 4 and list(m)[-4:] == m.findall("note"))
    for mark, event in zip(row, bar["events"]):
        require(mark[0:2] == ("head", "NOTEHEAD_BLACK") and mark[3] is None
                and event["duration"] == "1" and event["pitch"] != "rest")
        pitch = staff_pitch(int(mark[2]), bar["clef"])
        sign = ("#" if key > 0 else "b") if pitch[0] in altered else ""
        require(pitch[0]+sign+pitch[-1] == event["pitch"]
                and abs(mark[5] - (96 + int(mark[2])*8)) <= 3)
    x = row[0][4]
    require(40 <= x <= image.width-40 and all(b[4]-a[4] > 44 for a, b in zip(row, row[1:])))
    # A separate, unstemmed whole head on a staff position. Keep ink from
    # surrounding stems, dots or accidentals out of its clear margin.
    candidates = [(u, v) for v in range(64, 129, 8) if v-max(t[5] for t in row) >= 27
                  for u in range(x-3, x+4) if hollow(image, u, v)]
    require(candidates and len({v for _, v in candidates}) == 1)
    cx, cy = candidates[len(candidates)//2]
    require(not any(
        image.getpixel((u, v)) < 145 for u in range(cx-31, cx+30) for v in range(cy-16, cy+25)
        if (abs(u-cx) > 13 or abs(v-cy) > 10) and (v > 131 or v < 61 or 2 < v % 16 < 14)
    ))
    name = staff_pitch((cy-96)//8, bar["clef"])
    require(name[0] not in altered)
    out = copy.deepcopy(m)
    whole = note_for(name, Q(4), bar)
    whole.find("voice").text = "2"
    ET.SubElement(ET.SubElement(out, "backup"), "duration").text = whole.findtext("duration")
    out.append(whole)
    return out


def verify_bass(measure, native, bar, source, image):
    """Verify the added whole as its own voice, not a fifth note in the upper voice."""
    voices = native.findall("voice")
    require(len(voices) == 2 and source is not None and image is not None)
    for voice, count, duration in zip(voices, (4, 1), ("quarter", "whole")):
        chords = voice.findall("Chord")
        require(len(chords) == count and all(
            len(c.findall("Note")) == len(c.findall("durationType")) == 1 and c.findtext("durationType") == duration
            for c in chords
        ))
        require(not any(n.tag in {"Rest", "Tuplet", "endTuplet", "dots", "duration", "location", "tick", "grace"}
                        for n in voice.iter()))
    bass = voices[1].findall("Chord")
    note = measure.findall("note")[-1]
    require(len(bass) == 1 and bass[0].findtext("durationType") == "whole"
            and len(bass[0].findall("Note")) == 1 and not voices[1].findall("Rest")
            and bass[0].findtext("Note/pitch") == str(midi_pitch(music.pitch(note)))
            and [n.text for n in voices[0].findall("Chord/Note/pitch")] ==
                [str(midi_pitch(e["pitch"])) for e in bar["events"]])
    pitch = music.pitch(note)
    y = 96 + ((34 if bar["clef"] == "G2" else 22) - int(pitch[-1])*7 - "CDEFGAB".index(pitch[0])) * 8
    def shape(view):
        centers = [x for x in range(18, view.width//2) if hollow(view, x, y)]
        require(centers and centers[-1]-centers[0] <= 5, "下の声部の全音符を分離できません")
        x = centers[len(centers)//2]
        return {(u, v) for u in range(-15, 16) for v in range(-11, 12)
                if (y+v > 131 or y+v < 61 or 2 < (y+v) % 16 < 14) and view.getpixel((x+u, y+v)) < 145}

    a, b = shape(source), shape(image)
    require(len(a & b) >= .68*len(a | b) and min(len(a), len(b)) >= 100,
            "再描画と原譜の下声が一致しません")


def replacements(measures, bars, offset, rows, crop, *, new_import=False, held=()):
    result = {}
    for j, row in enumerate(rows):
        i = offset + j
        m, bar = measures[i], bars[i]
        if not bar["events"]:
            continue
        try:
            if m.findtext("note/type") == "whole" and not m.findall(".//tremolo"):
                image = crop(i)
                pair = compare.ledger_pair(image, bar)
                if pair and not bar["marks"]:
                    expanded = copy.deepcopy(m)
                    notation.expand_pair(expanded, bar, pair)
                    result[i] = expanded
                else:
                    result[i] = tremolo(m, bar, row, image)
            elif m.find("backup") is not None and bar["meter"] == [("4", "4")]:
                result[i] = suffix(m, bar, row, crop(i))
            elif m.find("attributes/time") is not None and bar["meter"] == [("2", "4")]:
                # A wrong denominator affects the entire run. Never infer across a page break.
                require(any(t[1] == "TIME_TWO_FOUR" and same_digits(crop(i), t[4], t[6]) for t in row))
                end = next(
                    (
                        k
                        for k in range(i + 1, offset + len(rows) + 1)
                        if k == len(bars) or measures[k].find("attributes/time") is not None
                    ),
                    None,
                )
                require(end is not None)
                run = {}
                recovered = 0
                for k in range(i, end):
                    current = measures[k]
                    require(bars[k]["meter"] == [("2", "4")])
                    if current.find("backup") is not None:
                        run[k] = suffix(current, bars[k], rows[k - offset], None)
                        recovered += 1
                    else:
                        run[k] = copy.deepcopy(current)
                        if current.find("note/rest[@measure='yes']") is not None:
                            require(len(current.findall("note")) == 1)
                            run[k].find("note/duration").text = str(Q(bars[k]["divisions"]) * 4)
                        else:
                            require(not bars[k]["events"] or bars[k]["end"] == "2")
                require(recovered >= 2)
                run[i].find("attributes/time/beat-type").text = "2"
                result.update(run)
            elif new_import and i not in held and len(row) == 4 and len(bar["events"]) == 4:
                result[i] = sustained_bass(m, bar, row, crop(i))
        except (ValueError, KeyError, ArithmeticError, TypeError):
            continue
    return result


def plan(folder, state, root, check, update=None, confirm=None, cache=None, *, new_import=False, returns=None):
    measures = root.findall("part/measure")
    bars = music.inspect(root)
    require(len(root.findall("part")) == 1 and len(measures) == state["measures"])
    changes = {}
    gaps = {}
    held = {h["index"] for h in state.get("holds", [])}
    fresh = (new_import and state.get("initial") and state.get("initial") == state.get("best")
             and state.get("operation") not in ("resume", "recheck") and not state.get("checked")
             and not any(h.get("scope") == "score" for h in state.get("holds", []))
             and not state.get("notes_audited") and not state.get("history") and not state.get("previous_review"))
    grace_rows = {} if fresh else None
    for offset, rows, boxes, path, omitted in pages(folder, state, check, grace_rows=grace_rows):

        def crop(i):
            check()
            return adapters.load(folder / "source" / f"bar{i}.png")

        for j, row in enumerate(rows):
            i = offset + j
            count = sum(t[0] == "head" for t in row)
            actual = len(measures[i].findall("note/pitch"))
            if count > actual:
                gaps[i] = f"音抜けの疑い　認識途中の符頭 {count} ／ 出力 {actual} 音"
        for j in omitted:
            gaps[offset + j] = "直後の段末に未出力の区間があります。原譜を再取り込みして確認"
        changes.update(replacements(measures, bars, offset, rows, crop, new_import=fresh, held=held))
        if fresh:
            for j, row in enumerate(rows):
                i = offset+j
                if i in changes or i in gaps or not bars[i].get("grace_check"):
                    continue
                if i in held:
                    # The initial half-beat overflow itself is under test.
                    # Never discard any other hold, including a user deferral.
                    own = {"index": i, "reason": "、".join(bars[i]["issues"]), "structure": True}
                    if any(h != own for h in state["holds"] if h["index"] == i):
                        continue
                try:
                    changes[i] = grace.candidate(measures[i], bars[i], row or grace_rows.get(i), crop(i))
                except (ValueError, TypeError, KeyError, ArithmeticError):
                    continue
        if update and path.is_file():
            try:
                readings = cache.pop(path, None) if cache else None
                if readings is None:
                    readings = rescan.reads(path, state["choices"], check, update)
                rescan.reconcile(readings, boxes, offset, measures, bars, changes, gaps, note_for, confirm)
            except (
                ValueError,
                ArithmeticError,
                KeyError,
                TypeError,
                OSError,
                zipfile.BadZipFile,
                ET.ParseError,
            ):
                check()
                gaps.setdefault(offset, "別解像度の照合を完了できません")

        if (returns is not None and fresh and not changes and offset+len(rows) == len(bars)
                and not omitted and not state.get("rejected") and not state.get("pending")
                and not state.get("calls") and not state.get("survey_rev") and not state.get("focus")
                and not (state.get("layout") or {}).get("rests")):
            from . import clef_return

            try:
                proposed, evidence = clef_return.plan(measures, bars, rows, boxes, crop, state["holds"])
                changes.update(proposed)
                returns.update(evidence)
            except (ValueError, TypeError, KeyError, ArithmeticError, IndexError):
                pass

    for i, m in enumerate(measures):
        if m.find("note/rest[@measure='yes']") is not None and m.find("note/pitch") is not None:
            gaps.setdefault(i, "全休符と音符が重なっています。声部と音抜けを確認")
    return changes, gaps


def midi_pitch(p):
    return 12 * (int(p[-1]) + 1) + "C D EF G A B".index(p[0]) + int("#" in p) - int("b" in p)


def verify(before, after, changes):
    prior = before.findall("./Score/Staff/Measure")
    current = after.findall("./Score/Staff/Measure")
    require(len(prior) == len(current) and max(changes) < len(current))
    for i, m in enumerate(current):
        pitches = [int(n.text) for n in m.findall(".//Note/pitch")]
        if i not in changes:
            require(
                pitches == [int(n.text) for n in prior[i].findall(".//Note/pitch")],
                "対象外の音符が変化しました",
            )
            continue
        expected = []
        for n in changes[i].findall("note"):
            p = music.pitch(n)
            if p != "rest":
                expected.append(midi_pitch(p))
        require(
            len(pitches) >= len(prior[i].findall(".//Note/pitch")) and sorted(pitches) == sorted(expected),
            "補完後の音高・音数が一致しません",
        )
        if changes[i].find(".//tuplet") is not None:
            require(
                len(m.findall(".//Tuplet")) == len(changes[i].findall(".//tuplet[@type='start']")),
                "連符を再読込できません",
            )
        if changes[i].find(".//tremolo") is not None:
            require(
                any(
                    m.findtext(".//" + tag + "/subtype") == subtype
                    for tag, subtype in (("TremoloTwoChord", "c32"), ("TremoloSingleChord", "r32"))
                ),
                "トレモロを再読込できません",
            )


def additions(before, after):
    labels = []
    if before["meter"] != after["meter"] and after["meter"]:
        labels.append("拍子 " + "／".join(after["meter"][0]))
    prior = [e["pitch"] for e in before["events"]]
    for event in after["events"]:
        p = event["pitch"]
        if p in prior:
            prior.remove(p)
        elif p != "rest":
            labels.append("音符 " + p)
    require(not any(p != "rest" for p in prior))
    return labels + [m for m in after["marks"] if m not in before["marks"]]


def guard(before, after, index):
    """A mark or pitch edit must never delete another note during native import."""
    previous = before.findall("./Score/Staff/Measure")
    current = after.findall("./Score/Staff/Measure")
    require(len(previous) == len(current), "再描画で小節数が変化しました")
    for i, (a, b) in enumerate(zip(previous, current)):
        old = [n.text for n in a.findall(".//Note/pitch")]
        new = [n.text for n in b.findall(".//Note/pitch")]
        require(
            (len(new) >= len(old) if i == index else new == old),
            "再描画で音符が欠落または対象外の音高が変化しました",
        )


def disconnected_tuplets(root):
    """Last resort after native readback failed. Keep every note and its written value.

    Only handle one isolated stop/start inversion across voices with explicit full rewinds.
    Valid tuplets, partial rewinds and possible cross-measure spans are left untouched.
    """
    require(len(root.findall("part")) == 1, "再読込できない複数パートの楽譜です")
    measures = root.findall("part/measure")
    changes = {}
    for i, (m, bar) in enumerate(zip(measures, music.inspect(root))):
        if not 0 < i < len(measures) - 1 or m.find("backup") is None:
            continue
        if any(measures[k].find(".//time-modification") is not None for k in (i - 1, i + 1)):
            continue
        ends = [
            (n.findtext("voice", "1"), t.get("type"), t.get("number", "1"))
            for n in m.findall("note")
            for t in n.findall("notations/tuplet")
        ]
        if not (
            len(ends) == 2
            and ends[0][1] == "stop"
            and ends[1][1] == "start"
            and ends[0][0] != ends[1][0]
            and ends[0][2] == ends[1][2]
        ):
            continue
        if any(n.tag in ("attributes", "grace", "tie", "tied", "offset") for n in m.iter()):
            continue
        try:
            candidate = copy.deepcopy(m)
            ratios = set()
            before = after = 0
            for node in candidate:
                if node.tag == "backup":
                    require(int(node.findtext("duration")) == before)
                    node.find("duration").text = str(after)
                    before = after = 0
                    continue
                if node.tag not in ("note", "forward"):
                    continue
                value = int(node.findtext("duration"))
                written = value
                mod = node.find("time-modification")
                if mod is not None:
                    require(node.findtext("voice", "1") in (ends[0][0], ends[1][0]))
                    ratios.add((mod.findtext("actual-notes"), mod.findtext("normal-notes")))
                    require(node.find("notations/tuplet") is not None or node.find("chord") is not None)
                    dots = len(node.findall("dot"))
                    written = Q(bar["divisions"]) * music.TYPES[node.findtext("type")] * (2 - Q(1, 2**dots))
                    require(
                        written.denominator == 1
                        and written * int(mod.findtext("normal-notes"))
                        == value * int(mod.findtext("actual-notes"))
                    )
                    node.remove(mod)
                    node.find("duration").text = str(written)
                    for tuplet in node.findall("notations/tuplet"):
                        node.find("notations").remove(tuplet)
                if node.find("chord") is None:
                    before += value
                    after += written
            require(candidate.find(".//tuplet") is None and len(ratios) == 1)
            changes[i] = candidate
        except (ValueError, KeyError, TypeError, ArithmeticError):
            continue
    return changes
