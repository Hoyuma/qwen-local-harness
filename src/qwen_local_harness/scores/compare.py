"""Measure correspondence by five-line geometry and barlines, independent of pagination."""

import io
import itertools
import statistics

from PIL import Image, ImageDraw, ImageOps

from .music import MAX_BARS


def groups(indices, gap=1):
    out = []
    for i in indices:
        if not out or out[-1][-1] + gap < i:
            out.append([i])
        else:
            out[-1].append(i)
    return out


def locate(im):
    rows = im.resize((1, im.height), Image.Resampling.BOX).tobytes()
    lines = [statistics.mean(g) for g in groups(i for i, b in enumerate(rows) if b < 145)]
    while len(lines) >= 5:
        y = lines[0]
        space = (lines[4] - y) / 4
        if space < 5 or any(abs(line - y - i * space) > space * 0.15 for i, line in enumerate(lines[:5])):
            lines.pop(0)
            continue
        lines = lines[5:]
        band = im.crop((0, round(y), im.width, round(y + 4 * space)))
        cols = band.resize((im.width, 1), Image.Resampling.BOX).tobytes()
        bars = [
            round(statistics.mean(g))
            for g in groups((i for i, b in enumerate(cols) if b < 12), round(space * 0.65))
        ]
        left, _, right, _ = ImageOps.invert(band).point(lambda b: 255 if b > 140 else 0).getbbox()
        edges = [left] + [b for b in bars if left + 6 * space < b < right - 3.2 * space] + [right]
        for x, end in itertools.pairwise(edges):
            if end - x < 2 * space:
                continue
            box = [x, round(y - 4 * space), end, round(y + 8 * space)]
            crop = Image.new("L", (end - x, box[3] - box[1]), 255)
            crop.paste(im, (-x, -box[1]))
            width = min(1600, round((end - x) * 16 / space))
            yield box, crop.resize((width, 192), Image.Resampling.LANCZOS)


def symbols(crop, *, edges=False, min_width=6):
    """Vertical ink runs after removing only the narrow bands at staff lines."""
    clean = crop.copy()
    draw = ImageDraw.Draw(clean)
    for y in range(64, 129, 16):
        draw.rectangle((0, y - 2, clean.width, y + 2), fill=255)
    clean = clean.point(lambda v: 255 if v < 130 else 0)
    cols = clean.resize((clean.width, 1), Image.Resampling.BOX).tobytes()
    for g in groups((i for i, b in enumerate(cols) if b >= 2), 2):
        x, end = g[0], g[-1] + 1
        if end - x < min_width or (not edges and (x < 4 or end > clean.width - 4)):
            continue
        box = clean.crop((x, 0, end, 192)).getbbox()
        if box:
            yield x, box[1], end, box[3]


def time_digits(crop, box):
    x, top, end, bottom = box
    if not (64 <= top <= 69 and 123 <= bottom <= 129):
        return False
    # Both digits carry ink away from either edge, unlike the stem of an isolated note.
    return all(
        sum(crop.getpixel((i, j)) < 135 for i in range(x + 4, end - 4) for j in range(y, y + 12)) >= 35
        for y in (68, 80, 100, 112)
    )


def isolated_box(crop, box):
    """Trim only thin ledger overhangs, on the normalized 16-pixel staff grid."""
    x, top, end, bottom = box
    if not (26 <= end - x <= 43 and (top < 52 or bottom > 140)):
        return box
    # A ledger extends on BOTH sides of a head. Discard staff/ledger ink
    # for segmentation only. Preserve the original for density and sharps.
    def body(i):
        return [j for j in range(top, bottom) if 2 < j % 16 < 14 and crop.getpixel((i, j)) < 145]

    columns = [i for i in range(x, end) if len(body(i)) >= 3]
    if not columns or len(groups(columns, 2)) != 1:
        return box
    left, right = columns[0], columns[-1] + 1
    if not (2 <= left - x <= 11 and 2 <= end - right <= 11 and 15 <= right - left <= 24):
        return box
    if not any(
        all(any(crop.getpixel((i, j)) < 145 for j in range(y - 2, y + 3))
            for i in (left - 2, right + 1))
        for y in (16, 32, 48, 144, 160, 176)
    ):
        return box
    return left, top, right, bottom


def head_boxes(crop):
    return [
        box
        for box in (isolated_box(crop, raw) for raw in symbols(crop))
        if 14 <= box[2] - box[0] <= 27
        and not (box[2] - box[0] <= 17 and 37 <= box[3] - box[1] <= 45)
        and not time_digits(crop, box)
    ]


def focused_head(crop, count, index):
    shapes = head_boxes(crop)
    if len(shapes) != count or not 0 <= index < count:
        return None
    x, _, end, _ = shapes[index]
    mid = (x+end)//2
    previous = shapes[index-1][2] if index else 0
    following = shapes[index+1][0] if index+1 < count else crop.width
    # Use horizontal position only. Both images retain the entire staff and
    # ledger region, so the crop does not encode the expected height.
    a, b = max(mid-60, (previous+x)//2), min(mid+60, (following+end)//2)
    if x-a < 6 or b-end < 6:
        return None
    return crop.crop((a, 0, b, crop.height))


def glyph(crop, count):
    """Only classify isolated heads. Clefs and time signatures are not note events."""
    shapes = head_boxes(crop)
    if not count or len(shapes) != count:
        return None
    heads = shapes
    out = []
    for x, top, end, bottom in heads:
        mid = (x + end) // 2

        # The stem side is taller. Locate the head at the opposite end.
        def ink(a, b, y, z):
            return sum(crop.getpixel((i, j)) < 145 for i in range(a, b) for j in range(y, z))

        if bottom - top >= 50:
            left, right = ink(x, x + 4, top, bottom), ink(end - 4, end, top, bottom)
            if max(left, right) < 35 or abs(right - left) < 15:
                return None
            up = right > left
            center = bottom - 8 if up else top + 8
            center = round(center / 8) * 8
            if not 16 <= center <= 176 or top == 0 or bottom == 192:
                return None
            density = ink(mid - 5, mid + 5, center - 6, center + 7) / 130
            # A second dense head on this stem is not an isolated note.
            if density < 0.2 or any(
                ink(mid - 5, mid + 5, y - 5, y + 6) > 75
                for y in range(8, 185, 8) if abs(y - center) >= 16
            ):
                return None
            hollow = density < 0.77
            cols = []
            for i in range(max(2, x - 24), x - 1):
                column = [
                    j
                    for j in range(max(0, center - 22), min(192, center + 23))
                    if (j < 61 or j > 131 or 2 < j % 16 < 14) and crop.getpixel((i, j)) < 145
                ]
                if len(column) >= 16 and min(column) < center - 9 and max(column) > center + 9:
                    cols.append(i)
            strokes = groups(cols)
            sharp = (
                len(strokes) == 2
                and all(len(group) <= 4 for group in strokes)
                and 4 <= strokes[1][0] - strokes[0][0] <= 10
                and all(
                    ink(i, i + 1, center - 13, center + 14) >= 3 for i in range(strokes[0][-1], strokes[1][0])
                )
            )
            out.append((center, "half" if hollow else "filled", sharp))
        elif 12 <= bottom - top <= 21 and 19 <= end - x <= 27:
            out.append((round((top + bottom) / 16) * 8, "whole", False))
        else:
            out.append((round((top + bottom) / 16) * 8, "other", False))
    return out


def right_stroke(crop, top, end, bottom, width):
    # Reject a stem or flat merged with a narrower clef.
    for i in range(end-width, end):
        # Two small gaps in a scan must not turn a stem into part of a clef.
        span = 29 if i >= end-9 else 35 if i >= end-15 else 45
        run = 0
        for y in range(top, bottom):
            run += crop.getpixel((i, y)) < 145
            if y >= top+span:
                run -= crop.getpixel((i, y-span)) < 145
            if run >= span-2:
                return True
    return False


def wide_treble(crop, boxes):
    # A complete treble clef at a system start can span 3.3 staff spaces.
    # Only accept the extended width at the crop edge, with isolated ink,
    # a narrow ascender and a substantially wider loop around the G line.
    x, top, end, bottom = boxes[0]
    if not (len(boxes) > 1 and x <= 3 and 50 < end-x <= 56
            and 6 <= top <= 30 and 146 <= bottom <= 170 and boxes[1][0]-end >= 16):
        return False

    def width_at(y):
        return sum(crop.getpixel((i, y)) < 145 for i in range(x, end))

    if right_stroke(crop, top, end, bottom, 25):
        return False
    high = [width_at(y) for y in range(30, 57)]
    loop = [width_at(y) for y in range(99, 110)]
    return (max(high) <= 19 and sum(n >= 3 for n in high) >= 14
            and sum(20 <= n <= 43 for n in loop) >= 4 and 1 <= width_at(135) <= 12)


def first_staff(crop, bar):
    # Keep the original visible to the model. On the first measure an
    # instrument label can precede both the clef and the printed 4/4.
    if (bar.get("measure_index") != 1 or bar.get("clef") != "G2"
            or bar.get("meter") != [("4", "4")] or bar.get("key") != "0"):
        return crop
    boxes = list(symbols(crop, edges=True))
    for j in range(1, min(6, len(boxes)-2)):
        x, top, end, bottom = boxes[j]
        meter = boxes[j+1]
        if (32 < x <= 145 and 34 <= end-x <= 47 and 30 < top < 50 and 145 < bottom < 165
                and boxes[j-1][2] <= x-14 and all(78 <= a < b <= 114 for _, a, _, b in boxes[:j])
                and 8 <= meter[0]-end <= 25 and 18 <= meter[2]-meter[0] <= 31
                and time_digits(crop, meter) and boxes[j+2][0]-meter[2] >= 12
                and not right_stroke(crop, top, end, bottom, 9)
                and not any(sum(crop.getpixel((col, row)) < 145 for row in range(87, 105)) >= 16
                            for col in range(meter[0], meter[2])
                            if min(col-meter[0], meter[2]-1-col) < 9)):
            return crop.crop((x-2, 0, crop.width, crop.height))
    return crop


def solid_edge(crop, box):
    x, top, end, bottom = box
    if not ((x == 0 or end == crop.width) and 6 <= end-x <= 9
            and 65 <= top <= 69 and 123 <= bottom <= 128):
        return False
    return crop.crop((x, top, end, bottom)).getextrema()[1] < 145


def narrow_sharp(crop, boxes, heads, fragments):
    """Recover two uprights whose crossbars lie on neighbouring staff rules.

    Check the unmasked diagonal ink on BOTH rules. Two isolated strokes
    straddling a pair of horizontal staff lines are not a sharp.
    """
    sharp = [i for i, (_, _, marked) in enumerate(heads) if marked]
    if len(sharp) != 1 or len(boxes) != len(heads) or len(heads) < 3:
        return boxes
    i = sharp[0]
    center = heads[i][0]
    if not (72 <= center <= 120 and center % 16 == 8):
        return boxes
    if len(fragments) != 2:
        return boxes
    (x, top, a, bottom), (b, high, end, low) = fragments
    if (min(a-x, end-b) < 4 or not 2 <= b-a <= 5 or not 3 <= boxes[i][0]-end <= 10
            or x < 4
            or (i and boxes[i-1][2] >= x-3) or not 12 <= end-x <= 16
            or not all(16 <= h <= 23 for h in (center-top, center-high, bottom-center, low-center))):
        return boxes

    def ink(start, stop, y):
        return sum(crop.getpixel((u, y)) < 145 for u in range(start, stop))

    # A sharp rises to the right. Require ink outside the blanked bands
    # and through the gap between strokes, in opposite diagonal corners.
    for y in (center-8, center+8):
        if (ink(x, a, y+3) < 4 or ink(b, end, y-3) < 4
                or ink(x, a, y-3) > 2 or ink(b, end, y+3) > 2
                or any(ink(x-3, x-1, row) or ink(end+1, end+3, row) for row in (y-2, y+2))
                or ink(a, b, y-2) + ink(a, b, y+2) < b-a):
            return boxes
    return boxes[:i] + fragments + boxes[i:]


def feature(crop, bar):
    if not crop or not bar["events"] or bar["complex"]:
        return None
    crop = first_staff(crop, bar)
    heads = glyph(crop, len(bar["events"]))
    if heads and pitch_check(bar):
        ink = list(symbols(crop, edges=True, min_width=3))
        boxes = [box for box in ink if box[2]-box[0] >= 6 and not solid_edge(crop, box)]
        fragments = [b for b in ink if b[2]-b[0] < 6 and b[0] > 0 and b[2] < crop.width]
        if len(boxes) > len(heads):
            x, top, end, bottom = boxes[0]
            if bar.get("clef") == "G2" and wide_treble(crop, boxes):
                boxes.pop(0)
            elif x <= 32 and 30 <= end - x <= 50:
                if bar.get("clef") == "G2" and top < 55 and bottom > 135:
                    boxes.pop(0)
                elif bar.get("clef") == "F4" and 62 <= top <= 72 and 110 <= bottom <= 126:
                    boxes.pop(0)
                    a, b, c, d = boxes[0]
                    if a - end <= 8 and c - a <= 10 and 65 <= b < d <= 96:
                        boxes.pop(0)
            if len(boxes) > len(heads) and time_digits(crop, boxes[0]):
                boxes.pop(0)
        # Removing staff lines can split a sharp into two narrow uprights.
        # Account for those immediately before the matching head only.
        # A split sharp at the wrong height must not turn into an
        # apparently unchanged neighbour of an octave correction.
        if fragments:
            anchors = [(box[0], y) for (y, _, sharp), box in zip(heads, head_boxes(crop)) if sharp]
            for _, top, end, low in fragments:
                if low-top >= 25 and not any(0 < x-end <= 24 and abs((top+low)/2-y) <= 5 for x, y in anchors):
                    return None
        boxes = narrow_sharp(crop, boxes, heads, fragments)
        offset = 0
        for j, (center, _, sharp) in enumerate(heads):
            if not sharp:
                continue
            if j + offset + 1 >= len(boxes):
                return None
            x, top, end, bottom = boxes[j + offset]
            offset += 1
            if end - x <= 8:
                u, v, r, s = boxes[j + offset]
                if (j + offset + 1 < len(boxes) and r - u <= 8 and 0 <= u - end <= 5
                        and abs(top-v) <= 5 and abs(bottom-s) <= 5):
                    end = r
                    offset += 1
            gap = boxes[j + offset][0] - end
            if not (0 <= gap <= 14 and 6 <= end-x <= 20
                    and 10 <= center-top <= 26 and 10 <= bottom-center <= 26):
                return None
        if len(boxes) != len(heads) + offset:
            return None
    return heads


def pitch_check(bar):
    return not bar.get("complex") and bool(bar.get("events")) and all(
        e["pitch"] != "rest" and e["duration"] in ("1", "2") for e in bar["events"]
    )


def uncertainty(bar, source, drawn):
    if pitch_check(bar) and (not source or not drawn or any(
        shape not in ("half", "filled") for _, shape, _ in source + drawn
    )):
        return "原譜または再描画の符頭を分離できません"
    if source and drawn and source != drawn:
        return "原譜と描画で記号の位置または形が異なります"
    return ""


def octave_delta(bar, source, drawn):
    """One octave, one event, with independent anchors and known written clef."""
    return _staff_change(bar, source, drawn, octave_only=True)


def advisory_delta(bar, source, drawn):
    """One within-octave displacement or isolated sharp. Never an automatic edit."""
    return _staff_change(bar, source, drawn, octave_only=False)


def _staff_change(bar, source, drawn, *, octave_only):
    if (not pitch_check(bar) or bar.get("clef") not in ("G2", "F4") or bar.get("transpose")
            or bar.get("issues") or bar.get("key") != "0" or bar.get("marks")
            or not source or not drawn or not 2 <= len(source) == len(drawn) == len(bar["events"])):
        return
    if bar.get("protected_pitch") or (not octave_only and len(source) < 3):
        return
    change = None
    for n, (a, b, event) in enumerate(zip(source, drawn, bar["events"])):
        # Hollow chords can share a stem without a second dense ink peak.
        if event["duration"] != "1":
            return
        shape = "filled"
        if (a[1] != shape or b[1:] != (shape, False) or event["accidental"] or event.get("staff", "1") != "1"
                or event["alter"] != "0" or event.get("links") or event.get("chord")):
            return
        if any(y % 8 or not 16 <= y <= 176 for y in (a[0], b[0])):
            return
        octave, step = divmod((34 if bar["clef"] == "G2" else 22) - (b[0] - 96) // 8, 7)
        name = "CDEFGAB"[step]
        if name + str(octave) != event["pitch"]:
            return
        if a != b:
            if change:
                return
            steps = (b[0] - a[0]) // 8
            if a[2]:
                if (octave_only or steps or
                        sum(e["pitch"][0] == name for e in bar["events"]) != 1):
                    return
                change = n, "set_alter", "0", "1", "同じ高さの符頭の左にシャープの縦線と横線を検出"
                continue
            if not (abs(steps) == 7 if octave_only else 1 <= abs(steps) < 7):
                return
            target, new_step = divmod(octave * 7 + step + steps, 7)
            if not 0 <= target <= 8:
                return
            target_pitch = "CDEFGAB"[new_step] + str(target)
            change = (n, "set_pitch", event["pitch"], target_pitch,
                      f"符頭が五線上で{abs(steps)}段階ずれ、他の音と音価が一致")
    return change


def evidence(bar, source, drawn):
    """Independent corroboration for one octave, an explicit sharp or a half note."""
    octave = octave_delta(bar, source, drawn)
    if octave:
        yield octave
        return
    if not source or not drawn or bar["key"] != "0":
        return
    for index, (original, printed, event) in enumerate(zip(source, drawn, bar["events"])):
        if original[0] != printed[0] or event["pitch"] == "rest":
            continue
        if (
            original[2]
            and not bar.get("protected_pitch")
            and not bar.get("marks") and not bar.get("complex") and not bar.get("issues")
            and len(source) == len(drawn) == len(bar["events"])
            and all(a == b for j, (a, b) in enumerate(zip(source, drawn)) if j != index)
            and not printed[2]
            and original[1] == printed[1]
            and not event["accidental"]
            and event["alter"] == "0"
            and sum(e["pitch"][0] == event["pitch"][0] for e in bar["events"]) == 1
        ):
            yield (
                index,
                "set_alter",
                "0",
                "1",
                "原譜で音符左のシャープの縦線と横線を検出",
            )
        if (
            original[1] == "half"
            and printed[1] == "filled"
            and event["duration"] == "1"
            and any(i.startswith("拍数 ") for i in bar["issues"])
        ):
            yield index, "set_duration", "1", "2", "原譜の白い符頭と小節の拍不足が一致"


def pair_image(pairs, *, focus=False):
    if focus and len(pairs) == 1:
        index, left, right = pairs[0]
        width = max(left.width, right.width)
        # Retain the full ledger area. Center both staves and use available
        # image tokens for the note heads instead of blank right margins.
        factor = min(2, 700 / width)
        h, w = round(192 * factor), round(width * factor)
        sheet = Image.new("L", (2 * w + 36, h + 36), 255)
        draw = ImageDraw.Draw(sheet)
        for x, im, title in ((12, left, "SOURCE"), (24 + w, right, "RENDER")):
            draw.text((x, 5), f"{title}   #{index + 1}", fill=0)
            sheet.paste(im.resize((max(1, round(im.width * factor)), h), Image.Resampling.LANCZOS), (x, 24))
        buf = io.BytesIO()
        sheet.save(buf, format="PNG")
        return buf.getvalue()
    sheet = Image.new("L", (1440, len(pairs) * 220), 255)
    draw = ImageDraw.Draw(sheet)
    for row, (index, left, right) in enumerate(pairs):
        y = row * 220
        scale = min(1, 700 / max(left.width, right.width))
        for x, im, title in ((10, left, "SOURCE"), (730, right, "RENDER")):
            draw.text((x, y + 4), f"{title}   #{index + 1}", fill=0)
            sheet.paste(im.resize((round(im.width * scale), round(192 * scale))), (x, y + 22))
        draw.line((0, y + 219, 1440, y + 219), fill=180)
    buf = io.BytesIO()
    sheet.save(buf, format="PNG")
    return buf.getvalue()


def map_pages(images, directory, check=None):
    directory.mkdir(exist_ok=True)
    coords = []
    for page, image in enumerate(images):
        if check:
            check()
        for box, crop in locate(image):
            if len(coords) >= MAX_BARS:
                return []
            crop.save(directory / f"bar{len(coords)}.png")
            coords.append({"page": page + 1, "box": box})
    return coords


def tremolo_strokes(crop):
    """Three broad, equally spaced beams between whole notes above the staff."""
    if not crop:
        return None
    cols = []
    for x in range(30, crop.width - 30):
        runs = groups(y for y in range(60) if crop.getpixel((x, y)) < 130)
        beams = [r for r in runs if 6 <= len(r) <= 11]
        if len(beams) == 3 and all(11 <= b[0] - a[0] <= 17 for a, b in itertools.pairwise(beams)):
            cols.append(x)
    found = [g for g in groups(cols) if 29 <= len(g) <= 48]
    if len(found) == 1:
        return found[0][0], found[0][-1]


def ledger_pair(crop, bar):
    """Recover two isolated whole heads only when the beams and ledger geometry agree."""
    strokes = tremolo_strokes(crop)
    if not strokes or bar["clef"] != "G2" or bar["key"] != "0" or bar["expected"] != "4":
        return None
    if len(bar["events"]) != 1 or bar["events"][0]["duration"] != "4" or bar["complex"]:
        return None
    pitches = []
    for left, right in ((0, strokes[0]), (strokes[1] + 1, crop.width)):
        cols = [x for x in range(left, right) if sum(crop.getpixel((x, y)) < 130 for y in range(60)) > 10]
        runs = [g for g in groups([x for g in groups(cols) if len(g) >= 2 for x in g], 10) if len(g) >= 3]
        if not runs or not 23 <= runs[-1][-1] - runs[-1][0] <= 32:
            return None
        mid = (runs[-1][0] + runs[-1][-1]) // 2

        def black(x, y):
            return crop.getpixel((x, y)) < 130

        centers = [
            y
            for y in range(8, 48, 8)
            if all(sum(black(x, j) for j in range(y - 5, y + 6)) >= 8 for x in (mid - 9, mid + 9))
            and sum(black(mid, j) for j in range(y - 5, y + 6)) < 6
            and all(any(black(mid, j + k) for k in (-2, -1, 0, 1, 2)) for j in (y - 7, y + 7))
        ]
        if len(centers) != 1:
            return None
        acc = groups([x for g in runs[:-1] for x in g if sum(black(x, y) for y in range(60)) >= 21])
        sharp = len(acc) == 2 and all(2 <= len(g) <= 5 for g in acc) and 6 <= acc[1][0] - acc[0][0] <= 11
        if len(runs) > 1 and not sharp:
            return None
        step = "GFEDCBA"[centers[0] // 8]
        pitches.append(step + ("#" if sharp else "") + ("6" if step in "CDEF" else "5"))
    return pitches


def repeat_dots(crop, direction):
    """Both dots must be isolated in adjacent staff spaces at the same end of the bar."""
    if not crop or crop.width < 24:
        return False
    if direction == "backward":
        crop = ImageOps.mirror(crop)
    for x in range(5, min(crop.width - 5, 38)):
        if all(
            sum(crop.getpixel((x + dx, y + dy)) < 130 for dx in range(-2, 3) for dy in range(-2, 3)) >= 16
            and all(crop.getpixel((x + dx, y)) > 160 for dx in (-5, 5))
            and all(crop.getpixel((x, y + dy)) > 160 for dy in (-5, 5))
            for y in (88, 104)
        ):
            return True
    return False
