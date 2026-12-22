"""Keep one address per visible interval while exporting every sounding or silent measure."""

import copy
from functools import lru_cache
import itertools
import math
import re
import zipfile
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import adapters, compare, music
from .music import require


def systems(coords):
    """Use the return to the left edge and a new staff, tolerating skew along a line."""
    starts = {}
    previous = None
    for i, row in enumerate(coords):
        x, y, right, bottom = row["box"]
        if x >= right or y >= bottom:
            return None
        if previous:
            left, top, end, low = previous["box"]
            if row["page"] != previous["page"]:
                starts[i] = "new-page"
            elif y - top > (low - top) / 2 and x < end:
                starts[i] = "new-system"
            elif abs(y - top) > (low - top) / 3 or x < left:
                return None
        previous = row
    return starts


def rest_number(im, *, on_bar=None):
    """Locate the thick H bar and both caps, then isolate its centred numeral above the staff."""
    if im is None or im.height != 192 or im.width < 65:
        return None

    def ink(x, y):
        return im.getpixel((x, y)) < 145

    runs = [
        g
        for g in compare.groups(x for x in range(im.width) if sum(ink(x, y) for y in range(90, 103)) >= 6)
        if len(g) >= 50
    ]
    if len(runs) != 1:
        return None
    run = runs[0]
    if run[0] < 5 or run[-1] >= im.width - 5:
        return None
    for edge in (run[0], run[-1]):
        if not any(sum(ink(x, y) for y in range(81, 112)) >= 26 for x in range(edge - 3, edge + 4)):
            return None
    if (
        sum(sum(ink(x, y) for y in range(89, 104)) >= 6 and not ink(x, 86) and not ink(x, 106) for x in run)
        < len(run) * 0.83
    ):
        return None
    if on_bar is not None:
        on_bar()
    mid = (run[0] + run[-1]) // 2
    # Numerals often straddle the top line (y=64). Keep the lower half
    # and interpolate only continuous staff rows from their neighbours.
    image = im.crop((max(0, mid - 44), 0, min(im.width, mid + 44), 79))
    mask = ImageOps.invert(image).point(lambda p: 255 if p > 125 else 0)
    for y in range(75, mask.height):
        if sum(mask.getpixel((x, y)) > 0 for x in range(mask.width)) > mask.width * .38:
            mask.paste(0, (0, y, mask.width, mask.height))
            break
    rows = [y for y in range(58, 71) if sum(mask.getpixel((x, y)) > 0 for x in range(mask.width)) > mask.width * .52]
    if rows:
        if len(rows) > 5:
            return None
        for x in range(mask.width):
            value = min(mask.getpixel((x, rows[0]-1)), mask.getpixel((x, rows[-1]+1)))
            for y in rows:
                mask.putpixel((x, y), value)
    centre = mask.width // 2
    bands = compare.groups((y for y in range(mask.height)
                           if mask.crop((centre-12, y, centre+12, y+1)).getbbox()), 3)
    for band in reversed(bands):
        if band[-1] < 35 or not 16 <= len(band) <= 50:
            continue
        strip = mask.crop((0, band[0], mask.width, band[-1]+1))
        columns = compare.groups((x for x in range(strip.width)
                                  if sum(strip.getpixel((x, y)) > 0 for y in range(strip.height)) >= 2), 9)
        for cols in columns:
            if not (cols[0] and cols[-1] < strip.width-1 and 8 <= len(cols) <= 68
                    and abs(cols[0]+cols[-1]+1-strip.width) <= 10):
                continue
            return strip.crop((cols[0], 0, cols[-1]+1, strip.height))
    return None


def _bitmap(m):
    return bytes(v > 120 for v in m.resize((18, 24), Image.Resampling.BOX).tobytes())


@lru_cache(maxsize=1)
def _templates():
    fonts = [ImageFont.load_default(size=s) for s in (38, 42)]
    for name in ("timesbd.ttf", "georgiab.ttf", "arialbd.ttf", "DejaVuSerif-Bold.ttf"):
        try:
            fonts.append(ImageFont.truetype(name, 44))
        except OSError:
            pass
    shapes = []
    for font in fonts:
        for d in range(10):
            image = Image.new("L", (80, 80), 0)
            ImageDraw.Draw(image).text((5, 5), str(d), font=font, fill=255)
            shapes.append((d, _bitmap(image.crop(image.getbbox()))))
    return shapes


def numeral(mask):
    """Match one or two separated, centred digits. Abstain on ambiguous shapes."""
    cols = compare.groups(x for x in range(mask.width) if mask.crop((x, 0, x+1, mask.height)).getbbox())
    if len(cols) not in (1, 2):
        return None
    value = 0
    for group in cols:
        m = mask.crop((group[0], 0, group[-1]+1, mask.height))
        if not .24 <= m.width / m.height <= .98 or m.getbbox()[3] - m.getbbox()[1] < .85 * m.height:
            return None
        pixels = _bitmap(m)
        scores = [1.] * 10
        for d, shape in _templates():
            diff = sum(a != b for a, b in zip(shape, pixels)) / len(shape)
            scores[d] = min(scores[d], diff)
        padded = ImageOps.expand(m, 1)
        ImageDraw.floodfill(padded, (0, 0), 255)
        holes = ImageOps.invert(padded).getbbox()
        if holes and holes[1] > .4 * m.height and holes[3] > .7 * m.height:
            for d in (0, 8, 9, 3):
                scores[d] += .07
        if not holes:
            for d in (0, 6, 8, 9):
                scores[d] += .07
        # A broad crossbar in the lower half distinguishes a printed 4 from 1.
        if any(sum(pixels[y*18:(y+1)*18]) >= 16 for y in range(13, 19)):
            scores[1] += .08
            scores[4] -= .035
        best, second = sorted(range(10), key=scores.__getitem__)[:2]
        if scores[best] > .245 or scores[second] - scores[best] < .045 or (value == 0 and not best):
            return None
        value = 10 * value + best
    return value if value >= 2 else None


def digit(mask):
    """Conservative 2/3 read. The foot of a 2 is flat, a 3 has two right-hand lobes."""
    if not 0.49 <= mask.width / mask.height <= 0.88:
        return None
    glyph = mask.resize((12, 14), Image.Resampling.BOX)

    def filled(left, top, right, bottom):
        return sum(glyph.getpixel((x, y)) > 110 for x in range(left, right) for y in range(top, bottom))

    if filled(0, 4, 4, 9) > 3 or filled(4, 0, 9, 2) < 6 or filled(7, 2, 12, 5) < 5:
        return None
    if filled(2, 11, 10, 14) >= 19 and filled(3, 8, 7, 11) >= 4 and filled(8, 6, 12, 9) <= 3:
        return 2
    if (
        filled(8, 7, 12, 11) >= 8
        and filled(0, 10, 5, 13) >= 4
        and filled(4, 5, 8, 8) >= 4
        and filled(4, 8, 8, 11) <= 2
        and filled(4, 12, 9, 14) >= 4
    ):
        return 3
    return None


def prepare(root, coords, crop, read):
    part = root.find("part")
    starts = systems(coords)
    if starts is None:
        return {}, [
            {"index": 0, "scope": "score", "layout": True, "reason": "原譜の段位置を確定できません。改行を確認してください"}
        ]
    rests, issues = {}, []
    for i, (m, bar) in enumerate(zip(part, music.inspect(root), strict=True)):
        if i:
            item = m.find("print")
            if item is None and i in starts:
                item = ET.Element("print")
                m.insert(0, item)
            if item is not None:
                for attr in ("new-page", "new-system"):
                    item.attrib.pop(attr, None)
                if i in starts:
                    item.set(starts[i], "yes")
        rest = m.find("note/rest")
        if len(m.findall("note")) != 1 or rest is None:
            if m.find(".//multiple-rest") is not None:
                issues.append({"index": i, "reason": "長休符と音符の対応を確認してください", "layout": True})
            continue
        found = []
        mask = rest_number(crop(i), on_bar=lambda: found.append(True))
        if mask is None:
            if found or m.find("attributes/measure-style/multiple-rest") is not None:
                issues.append({"index": i, "reason": "長休符の数字と次の小節位置を確認してください", "layout": True})
            continue
        template, contour = numeral(mask), digit(mask)
        count = template or contour or read(mask, i)
        mark = m.find("attributes/measure-style/multiple-rest")
        if (
            not count
            or (template and contour and template != contour)
            or rest.get("measure") not in (None, "yes")
            or m.get("implicit") == "yes"
            or set(bar["issues"]) - {"長休符の小節数"}
            or not 2 <= count <= 99
            or bar["end"] != bar["expected"]
            or any(
                n.tag
                in ("backup", "forward", "grace", "tie", "chord", "time-modification", "lyric", "notations", "pitch", "unpitched")
                for n in m.iter()
            )
            or (mark is not None and mark.text not in ("1", str(count)))
        ):
            issues.append({"index": i, "reason": "長休符の数字と拍数を確認してください", "layout": True})
            continue
        if mark is None:
            attr = m.find("attributes")
            if attr is None:
                attr = ET.Element("attributes")
                m.insert(int(m.find("print") is not None), attr)
            mark = ET.SubElement(ET.SubElement(attr, "measure-style"), "multiple-rest")
        rest.set("measure", "yes")
        mark.text = str(count)
        m.find("note").attrib.pop("print-object", None)
        rests[str(i)] = count
    total = len(part) + sum(n - 1 for n in rests.values())
    require(total <= music.MAX_BARS, "長休符展開後に小節数上限を超えます")
    if (
        rests
        and part[0].get("number") in ("0", "1")
        and all(m.get("number") == str(int(part[0].get("number")) + i) for i, m in enumerate(part))
    ):
        number = int(part[0].get("number"))
        for i, m in enumerate(part):
            m.set("number", str(number))
            number += rests.get(str(i), 1)
    return {
        "rows": [b - a for a, b in itertools.pairwise([0, *starts, len(part)])],
        "rests": rests,
        "total": total,
    }, issues


def spans(size, rests):
    """Positions in the exported XML, independent of page geometry and printed labels."""
    require(type(size) is int and 0 < size <= music.MAX_BARS and isinstance(rests, dict))
    require(rests.keys() <= {str(i) for i in range(size)})
    start = 0
    positions = []
    for index in range(size):
        count = rests.get(str(index), 1)
        require(type(count) is int and 1 <= count <= 99 and start + count <= music.MAX_BARS)
        require(count > 1 or str(index) not in rests)
        positions.append((start, count))
        start += count
    return positions


def expand(root, rests):
    """Export a separate full rest for every beat-complete bar. Keep end barlines at the end."""
    out = copy.deepcopy(root)
    part = out.find("part")
    intervals = list(part)
    part[:] = []
    for i, m in enumerate(intervals):
        part.append(m)
        count = rests.get(str(i))
        if not count:
            continue
        require(
            2 <= count <= 99
            and m.findtext(".//multiple-rest") == str(count)
            and len(m.findall("note")) == 1
            and m.find("note/rest[@measure='yes']") is not None
        )
        for k in range(1, count):
            num = m.get("number", "")
            extra = ET.SubElement(
                part, "measure", number=str(int(num) + k) if re.fullmatch("[0-9]{1,7}", num) else f"{num}.{k}"
            )
            note = ET.SubElement(extra, "note")
            ET.SubElement(note, "rest", measure="yes")
            ET.SubElement(note, "duration").text = m.findtext("note/duration")
        for line in m.findall("barline"):
            if line.get("location", "right") == "right":
                m.remove(line)
                extra.append(line)
    require(len(part) <= music.MAX_BARS)
    return out


def project(native, rests, count):
    """MuseScore serializes an extra display measure after the first rest in each group."""
    staff = native.find("Score/Staff")
    require(staff is not None)
    actual = []
    displayed = {}
    for m in staff.findall("Measure"):
        mark = m.findtext("multiMeasureRest")
        if mark is None:
            actual.append(m)
        else:
            require(actual and m.find(".//Note") is None and len(actual) - 1 not in displayed)
            displayed[len(actual) - 1] = int(mark)
    keep = []
    j = merged = 0
    for i in range(count):
        n = rests.get(str(i), 1)
        shown = displayed.get(j, 1)
        silent = merged > 0
        if not merged and shown > n:
            # Neighbouring silent intervals are drawn as one long rest.
            merged, silent = shown, True
        require(j + n <= len(actual) and (n <= merged if merged else shown == n), "長休符の表示小節数が一致しません")
        merged = max(0, merged - n)
        if n > 1 or silent:
            require(
                all(
                    m.find(".//Note") is None and m.findtext(".//Rest/durationType") == "measure"
                    for m in actual[j : j + n]
                )
                and not any(x in displayed for x in range(j + 1, j + n)),
                "長休符に別の音符・休符が含まれます",
            )
        keep.append(actual[j])
        j += n
    require(j == len(actual) and not merged, "展開後の小節数が一致しません")
    staff[:] = keep
    return native


def rows(path):
    if not path.is_file():
        return []
    elements = music.parse(adapters.safe(path).read_bytes(), geometry=True).findall("elements/element")
    return [
        len(list(g))
        for _, g in itertools.groupby(elements, key=lambda el: (el.get("page"), round(float(el.get("y")))))
    ]


def style(folder, scale, multiple):
    """Patch only this revision's MuseScore style, never the user's import preferences."""
    path = adapters.safe(folder / "score.mscz")
    with zipfile.ZipFile(path) as src:
        names = music.members(src)
        if "score_style.mss" not in names:
            return False
        data = src.read("score_style.mss")
        m = re.search(rb"<spatium>([0-9.]+)</spatium>", data)
        if not m:
            return False
        size = float(m[1]) * scale
        if not math.isfinite(size) or size <= 0:
            return False
        data = data[: m.start(1)] + f"{size:.6f}".encode() + data[m.end(1) :]
        if multiple:
            data = data.replace(
                b"<minEmptyMeasures>1</minEmptyMeasures>", b"<minEmptyMeasures>2</minEmptyMeasures>"
            )
        other = folder / "adjusted.mscz"
        with zipfile.ZipFile(other, "x", compression=zipfile.ZIP_DEFLATED) as dst:
            for name in src.namelist():
                dst.writestr(name, data if name == "score_style.mss" else src.read(name))
    other.replace(path)
    return True


def fit(folder, plan, positions):
    """Honor explicit breaks even on dense systems, checking actual rendered measure positions."""
    multiple = bool(plan["rests"])
    if multiple:
        style(folder, 1, True)
    for factor in (1, 0.9, 0.9, 0.9):
        if factor != 1 and not style(folder, factor, False):
            break
        if not positions():
            break
        found = rows(folder / "print.mpos")
        if found == plan["rows"]:
            return True
        if sum(found) != sum(plan["rows"]) or len(found) <= len(plan["rows"]):
            break
    return False
