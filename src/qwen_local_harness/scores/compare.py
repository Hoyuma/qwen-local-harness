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


def symbols(crop):
    """Vertical ink runs after removing only the narrow bands at staff lines."""
    clean = crop.copy()
    draw = ImageDraw.Draw(clean)
    for y in range(64, 129, 16):
        draw.rectangle((0, y - 2, clean.width, y + 2), fill=255)
    clean = clean.point(lambda v: 255 if v < 130 else 0)
    cols = clean.resize((clean.width, 1), Image.Resampling.BOX).tobytes()
    for g in groups((i for i, b in enumerate(cols) if b >= 2), 2):
        x, end = g[0], g[-1] + 1
        if x < 4 or end > clean.width - 4 or end - x < 6:
            continue
        box = clean.crop((x, 0, end, 192)).getbbox()
        if box:
            yield x, box[1], end, box[3]


def glyph(crop, count):
    """Only classify isolated heads. Clefs and time signatures are not note events."""

    def time_digits(box):
        x, top, end, bottom = box
        if not (64 <= top <= 69 and 123 <= bottom <= 129):
            return False
        # Both digits carry ink away from either edge, unlike the stem of an isolated note.
        return all(
            sum(crop.getpixel((i, j)) < 135 for i in range(x + 4, end - 4) for j in range(y, y + 12)) >= 35
            for y in (68, 80, 100, 112)
        )

    shapes = [
        box
        for box in symbols(crop)
        if 14 <= box[2] - box[0] <= 27
        and not (box[2] - box[0] <= 17 and 37 <= box[3] - box[1] <= 45)
        and not time_digits(box)
    ]
    if len(shapes) < count:
        return None
    heads = shapes[-count:]
    if len(shapes) != count and heads[0][0] < 65:
        return None
    out = []
    for x, top, end, bottom in heads:
        mid = (x + end) // 2

        # The stem side is taller. Locate the head at the opposite end.
        def ink(a, b, y, z):
            return sum(crop.getpixel((i, j)) < 145 for i in range(a, b) for j in range(y, z))

        if bottom - top >= 50:
            up = ink(end - 4, end, top, bottom) > ink(x, x + 4, top, bottom)
            center = bottom - 8 if up else top + 8
            center = round(center / 8) * 8
            if not 24 <= center <= 160:
                return None
            density = ink(mid - 5, mid + 5, center - 6, center + 7) / 130
            hollow = density < 0.77
            cols = []
            for i in range(max(2, x - 24), x - 1):
                column = [
                    j
                    for j in range(center - 22, center + 23)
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


def feature(crop, bar):
    return glyph(crop, len(bar["events"])) if crop and bar["events"] and not bar["complex"] else None


def evidence(bar, source, drawn):
    """Independent, intentionally narrow corroboration for an explicit sharp or half note."""
    if not source or not drawn or bar["key"] != "0":
        return
    for index, (original, printed, event) in enumerate(zip(source, drawn, bar["events"])):
        if original[0] != printed[0] or event["pitch"] == "rest":
            continue
        if (
            original[2]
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


def pair_image(pairs):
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
