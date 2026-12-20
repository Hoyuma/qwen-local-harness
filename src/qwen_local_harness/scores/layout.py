"""Keep one address per visible interval while exporting every sounding or silent measure."""

import copy
import itertools
import math
import re
import zipfile
from xml.etree import ElementTree as ET

from PIL import Image, ImageOps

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


def rest_number(im):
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
        sum(all(ink(x, y) for y in range(94, 99)) and not ink(x, 86) and not ink(x, 106) for x in run)
        < len(run) * 0.83
    ):
        return None
    mid = (run[0] + run[-1]) // 2
    image = im.crop((max(0, mid - 38), 0, min(im.width, mid + 38), 61))
    mask = ImageOps.invert(image).point(lambda p: 255 if p > 125 else 0)
    box = mask.getbbox()
    if not box:
        return None
    l, t, r, b = box
    if not (
        l > 0
        and r < image.width
        and 17 <= b - t <= 50
        and 8 <= r - l <= 68
        and abs(l + r - image.width) <= 10
    ):
        return None
    return mask.crop(box)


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
            {"index": 0, "layout": True, "reason": "原譜の段位置を確定できません。改行を確認してください"}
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
        if len(m.findall("note")) != 1 or m.find("note/rest[@measure='yes']") is None:
            continue
        mask = rest_number(crop(i))
        if mask is None:
            continue
        count = digit(mask) or read(mask, i)
        mark = m.find("attributes/measure-style/multiple-rest")
        if (
            not count
            or not 2 <= count <= 99
            or bar["end"] != bar["expected"]
            or any(
                n.tag
                in ("backup", "forward", "grace", "tie", "chord", "time-modification", "lyric", "notations")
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
        mark.text = str(count)
        m.find("note").attrib.pop("print-object", None)
        rests[str(i)] = count
    total = len(part) + sum(n - 1 for n in rests.values())
    require(total <= music.MAX_BARS, "長休符展開後に小節数上限を超えます")
    if (
        rests
        and all(re.fullmatch(r"[0-9]{1,6}[a-z]?", m.get("number", "")) for m in part)
        and part[0].get("number") in ("0", "1")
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
    j = 0
    for i in range(count):
        n = rests.get(str(i), 1)
        require(j + n <= len(actual) and displayed.get(j, 1) == n, "長休符の表示小節数が一致しません")
        if n > 1:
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
    require(j == len(actual), "展開後の小節数が一致しません")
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
