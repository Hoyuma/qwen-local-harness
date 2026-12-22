"""One short-lived decoder per upload. Never pass the PDF to an application or model."""

import json
import re
import sys
import unicodedata
from pathlib import Path

from PIL import Image, ImageOps


def selection(value, count):
    if not value:
        first, last = 1, count
    else:
        if not re.fullmatch(r"[1-9]\d{0,3}(-[1-9]\d{0,3})?", value):
            raise ValueError
        ends = value.split("-")
        first, last = int(ends[0]), int(ends[-1])
    if not 1 <= first <= last <= count or last > 9999:
        raise ValueError
    return range(first, last + 1)


def pdf_scale(w, h):
    """Cap actual raster memory even for a large-format scan with an unusual PDF page size."""
    if not 36 <= min(w, h) <= max(w, h) <= 14400 or max(w, h) > 20 * min(w, h):
        raise ValueError
    return min(4, 5600 / max(w, h), (16_000_000 / (w * h)) ** 0.5)


# PDF text is untrusted. Export only a bounded vocabulary and raster
# coordinates, never page text, metadata, links or executable instructions.
_COUNT = (r"(?:× ?[0-9０-９]{1,5}|[0-9０-９]{1,5} ?(?:times|volte)|"
          r"(?:(?:合計|計|全部で|全) ?)?[0-9０-９]{1,5} ?回(?:演奏|繰り返し|繰り返す)?)")
_LABEL = re.compile(
    r"(?<![^\s])(?:" + _COUNT + r"|D\.[SC]\.(?: al (?:Coda|Fine))?|To Coda|Fine|"
    r"Segno|Coda|\ue047|\ue048)(?=\s|$)"
)


def count_label(value):
    if not re.fullmatch(_COUNT, value):
        return None
    digits = re.search("[0-9]+", unicodedata.normalize("NFKC", value))[0]
    return "×" + digits


def separated(text, start, end, nearby):
    x, y, u, v = text.get_charbox(start)
    right = text.get_charbox(end-1)[2]
    gap = 5 * max(u-x, v-y)
    # A suffix or extra digit may be stored as a separate text run.
    for j, (a, b, c, d) in nearby.items():
        if not start <= j < end:
            if not (a < c and b < d and (c < x-gap or a > right+gap or d < y-gap or b > v+gap)):
                return False
    return True


def neighbours(text, content):
    candidates = [i for i, c in enumerate(content) if not c.isspace() and c not in "\ue044\ue050\ue0a4"]
    if len(candidates) > 4096:
        return None
    return {i: text.get_charbox(i) for i in candidates}


def isolated_count(text, line, matches, content, nearby=None):
    # A PDF text run may contain a page number, noteheads and a count.
    if not matches or len(matches) > 128:
        return False
    if _LABEL.sub("", line.group()).strip():
        m = matches[0]
        prefix = line.group()[:m.start()]
        if (len(matches) != 1 or line.group()[m.end():].strip() or "\ue0a4" not in prefix
                or re.search(r"[^0-9\s\ue044\ue050\ue0a4]", prefix)):
            return False
    if nearby is None:
        nearby = neighbours(text, content)
    return nearby is not None and all(
        separated(text, line.start()+m.start(), line.start()+m.end(), nearby)
        for m in matches if count_label(m.group()))


# SMuFL marks with unambiguous roles only. Never retain page text.
_SIGNS = {
    "\ue4a0": "accent", "\ue4a1": "accent", "\ue4a2": "staccato", "\ue4a3": "staccato",
    "\ue4a4": "tenuto", "\ue4a5": "tenuto", "\ue4c0": "fermata", "\ue4c1": "fermata",
    "\ue566": "trill-mark", "\ue610": "down-bow", "\ue612": "up-bow", "\ue614": "harmonic",
    "\ue520": "p", "\ue522": "f", "\ue52b": "pp", "\ue52c": "mp", "\ue52d": "mf", "\ue52f": "ff",
}
_EXPRESSION = re.compile(
    r"(?<!\S)(?:[" + "".join(_SIGNS) + r"]|dolce|cantabile|arco|pizz\.|con sord\.|senza sord\."
    r"|\ueca5 ?= ?([2-9][0-9]|[12][0-9]{2}|300))(?=\s|$)"
)


def expression_spans(text, content):
    matches = list(_EXPRESSION.finditer(content))
    if not 1 <= len(matches) <= 128:
        return []
    nearby = neighbours(text, content)
    if nearby is None:
        return []
    spans = []
    for match in matches:
        value = match.group()
        if match[1]:
            value = "quarter=" + match[1]
        else:
            value = _SIGNS.get(value, value)
        # An adjacent word, dotted tempo unit, extra digit or second
        # dynamic can change the meaning, including across PDF text runs.
        x, y, u, v = text.get_charbox(match.start())
        right = text.get_charbox(match.end()-1)[2]
        gap = 0 if match.group() in _SIGNS and value not in ("p", "pp", "mp", "mf", "f", "ff") else max(v-y, u-x)
        if any((j < match.start() or j >= match.end()) and x-gap < c and a < right+gap
               and y < d and b < v for j,(a,b,c,d) in nearby.items()):
            continue
        spans.append((value, match.start(), match.end()))
    return spans


_WIND = (r"(?:bass |alto |soprano |tenor |baritone |french )?"
         r"(?:clarinet|trumpet|horn|saxophone|cornet|クラリネット|トランペット|ホルン|サクソフォン)")
_PITCH = r"(?:[be](?:-?flat| flat|b|♭)|[af])"
_PART = re.compile(rf"(?:{_WIND} in ({_PITCH})|((?!a ){_PITCH}) {_WIND}|{_WIND} ?\(({_PITCH})\))")


def part_span(line):
    # PDFium may group a distant note on the same text line. Do not consume
    # free text after a part name, e.g. an instruction to play at concert pitch.
    value = re.sub(r"(?:\s+[\ue000-\uf8ff]+)+\s*$", "", line).strip()
    if not 2 <= len(value) <= 64:
        return None
    normal = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    normal = normal.replace("‐", "-").replace("‑", "-")
    match = _PART.fullmatch(normal)
    if not match:
        return None
    start = line.index(value)
    pitch = next(k for k in match.groups() if k)
    return start, start+len(value), {"b": 10, "e": 3, "f": 5, "a": 9}[pitch[0]]


def part_label(page, image, height, scale, text, content):
    """Keep boxes and a pitch class only. A label cannot prove the sounding octave."""
    spans = []
    for line in re.finditer(r"[^\r\n]+", content):
        if found := part_span(line.group()):
            spans.append(("part", line.start()+found[0], line.start()+found[1]))
            pitch_class = found[2]
    if len(spans) != 1:
        return
    clefs = [i for i, c in enumerate(content) if c in "\ue050\ue062"]
    if not 1 <= len(clefs) <= 128:
        return
    # Restrict the test to one clef immediately to the right of the label.
    _, start, end = spans[0]
    _, bottom, right, top = text.get_charbox(end-1)
    matches = []
    for j in clefs:
        x, y, _, high = text.get_charbox(j)
        if 0 < (x-right)*scale < 160 and y < (top+bottom)/2 < high:
            matches.append(("clef", j, j+1))
    if len(matches) != 1:
        return
    import pypdfium2 as pdf
    restore = []
    try:
        visible = visible_labels(page, image, height, scale, text, content, spans+matches,
                                 signs=True, restore=restore)
    finally:
        # Leave the decoder unchanged for navigation and expression checks.
        for obj in restore:
            if not pdf.raw.FPDFPageObj_SetIsActive(obj, 1):
                raise ValueError
    if len(visible) == 2 and visible[0][0] == "part" and visible[1][0] == "clef":
        return [visible[0][1:], visible[1][1:], pitch_class]


def printed_labels(page, image, height, scale, row=None):
    if page.get_rotation() or tuple(page.get_bbox()[:2]) != (0, 0):
        return []
    text = page.get_textpage()
    try:
        count = text.count_chars()
        if row is not None:
            row["image_only"] = count == 0
        if not 1 <= count <= 24000:
            return []
        content = text.get_text_range(0, count)
        if len(content) != count:
            return []
        if not content.strip():
            if row is not None:
                row["image_only"] = True
            return []
        if row is not None:
            label = part_label(page, image, height, scale, text, content)
            if label:
                row["transposing_label"] = label
        spans, nearby = [], None
        for line in re.finditer(r"[^\r\n]+", content):
            matches = list(_LABEL.finditer(line.group()))
            if not matches:
                if re.search(r"×\s*[0-9]|(?<![0-9])[0-9]+\s*(?:回(?!目)|more\b|extra\b|additional\b|times\b|volte\b)",
                             unicodedata.normalize("NFKC", line.group()).lower()):
                    return [["uncertain", 0, 0, 0]]
                continue
            # A suffix like "more times" changes the meaning of a count.
            if any(count_label(m.group()) for m in matches):
                if nearby is None:
                    nearby = neighbours(text, content)
                if (nearby is None or len(spans)+len(matches) > 128
                        or not isolated_count(text, line, matches, content, nearby)):
                    return [["uncertain", 0, 0, 0]]
            elif _LABEL.sub("", line.group()).strip():
                return [["uncertain", 0, 0, 0]]
            spans.extend((count_label(m.group()) or m.group(), line.start()+m.start(), line.start()+m.end())
                         for m in matches)
        if row is not None and len(spans) <= 128:
            row["navigation_read"] = True
        if not spans and row is not None:
            # Do not alter the navigation checks or remove any other
            # objects from the working page before their visibility test.
            try:
                marks = expression_spans(text, content)
                if marks:
                    visible = visible_labels(page, image, height, scale, text, content, marks, signs=True)
                    if visible and visible[0][0] != "uncertain":
                        row["expressions"] = visible
            except (ValueError, IndexError, TypeError, AttributeError, OverflowError, RuntimeError):
                pass
        if not spans or len(spans) > 128:
            return []
        return visible_labels(page, image, height, scale, text, content, spans, row)
    finally:
        text.close()


def visible_labels(page, image, height, scale, text, content, spans, row=None, *, signs=False, restore=None):
    # Remove the candidate PDF objects in this ephemeral decoder only. A
    # hidden text layer over staff lines must not be treated as visible ink.
    import ctypes
    import pypdfium2 as pdf
    from PIL import ImageChops

    objects, labels = {}, []
    uncertain = [["uncertain", 0, 0, 0]]
    for value, start, end in spans:
        boxes = []
        for j in range(start, end):
            if content[j].isspace():
                continue
            obj = pdf.raw.FPDFText_GetTextObject(text, j)
            if not obj or pdf.raw.FPDFTextObj_GetTextRenderMode(obj) not in (0, 1, 2):
                return uncertain
            objects[ctypes.cast(obj, ctypes.c_void_p).value] = obj
            l, b, r, t = text.get_charbox(j)
            x, y, u, v = (round(z * scale) for z in (l, height - t, r, height - b))
            if not (0 <= x < u <= image.width and 0 <= y < v <= image.height
                    and 2 <= u-x <= 180 and 2 <= v-y <= 180):
                return uncertain
            # The two characters of a printed 'fl' ligature can share a box.
            if (restore is not None and value == "part" and boxes
                    and boxes[-1] == (x, y, u, v) and content[j-1:j+1] == "fl"):
                continue
            boxes.append((x, y, u, v))
        if not boxes or not all(a[0] < b[0] and b[0]-a[2] < 80 and abs(a[3]-b[3]) < 50
                                for a, b in zip(boxes, boxes[1:])):
            return uncertain
        labels.append((value, boxes))
    for obj in objects.values():
        if restore is not None:
            active = pdf.raw.FPDF_BOOL()
            if not pdf.raw.FPDFPageObj_GetIsActive(obj, ctypes.byref(active)) or not active.value:
                return uncertain
        if not pdf.raw.FPDFPageObj_SetIsActive(obj, 0):
            return uncertain
        if restore is not None:
            restore.append(obj)
    second = page.render(scale=scale)
    try:
        other = second.to_pil()
        result, digits, glyphs, isolated = [], [], None, []
        for (value, boxes), (_, start, end) in zip(labels, spans):
            for box in boxes:
                diff = ImageChops.subtract(other.crop(box).convert("L"), image.crop(box).convert("L"))
                if sum(diff.histogram()[80:]) < max(2, diff.width*diff.height//25):
                    return uncertain
            if signs:
                result.append([value, boxes[0][0], min(z[1] for z in boxes),
                               boxes[-1][2], max(z[3] for z in boxes)])
                continue
            result.append([value, boxes[0][0], min(z[1] for z in boxes), boxes[-1][2]])
            # Audiveris can read the 8 in "8 times" as an open ottava.
            # Only mask this glyph in the OMR copy if the independent render
            # proves a white background and the original has a white border.
            if value == "×8" and content[start:end] in ("8 times", "8 volte"):
                l, t, r, b = boxes[0]
                area = (l-2, t-2, r+2, b+2)
                if glyphs is None:
                    glyphs = []
                    for j, c in enumerate(content):
                        if c in "\ue044\ue050\ue0a4":
                            x, y, u, v = text.get_charbox(j)
                            glyphs.append((x*scale, (height-v)*scale, u*scale, (height-y)*scale))
                # Track the lettering separately for a possible overhang
                # into the following measure. Never erase the stored image.
                left, top, right, bottom = boxes[0][0], min(q[1] for q in boxes), boxes[-1][2], max(q[3] for q in boxes)
                extent = (left-2, top-2, right+2, bottom+2)
                if (not any(not (x < u and y < v and (x > right+2 or u < left-2 or y > bottom+2 or v < top-2))
                            for x, y, u, v in glyphs)
                        and other.crop(extent).convert("L").getextrema()[0] >= 245):
                    border = image.crop(extent).convert("L")
                    border.paste(255, (1, 1, border.width-1, border.height-1))
                    if border.getextrema()[0] >= 245:
                        isolated.append([result[-1], list(extent)])
                if any(not (x < u and y < v and (x > r+2 or u < l-2 or y > b+2 or v < t-2))
                       for x, y, u, v in glyphs):
                    continue
                if other.crop(area).convert("L").getextrema()[0] >= 245:
                    border = image.crop(area).convert("L")
                    border.paste(255, (1, 1, border.width-1, border.height-1))
                    if border.getextrema()[0] >= 245:
                        digits.append([result[-1], list(area)])
        if row is not None and isolated:
            row["isolated_counts"] = isolated
        if row is not None and digits:
            row["count_ink"] = digits
        return result
    finally:
        second.close()


def scanned(page):
    """One picture covers the page: a scan, with or without a hidden text layer."""
    import pypdfium2.raw as raw

    left, bottom, right, top = page.get_bbox()
    area = (right - left) * (top - bottom)
    paths = 0
    for item in page.get_objects(max_depth=2):
        if item.type == raw.FPDF_PAGEOBJ_PATH:
            paths += 1
            if paths > 12:
                return False
        elif item.type == raw.FPDF_PAGEOBJ_IMAGE:
            x, y, end, high = item.get_bounds()
            width = min(right, end) - max(left, x)
            height = min(top, high) - max(bottom, y)
            if min(width, height) > 0 and width * height >= 0.8 * area:
                return True
    return False


def decode(folder, kind, pages, source=None):
    source = Path(source) if source else folder / "input"
    rows = []
    total = 0

    def save(im, number, size, orientation=1):
        nonlocal total
        total += im.width * im.height
        if total > 100_000_000 or min(im.size) < 100:
            raise ValueError
        if "A" in im.getbands() or "transparency" in im.info:
            rgba = im.convert("RGBA")
            im = Image.new("RGB", rgba.size, "white")
            im.paste(rgba, mask=rgba.getchannel("A"))
        im = im.convert("L")
        im.info.clear()
        im.save(folder / f"p{len(rows)}.png")
        rows.append({"page": number, "original": size, "pixels": im.size, "orientation": orientation})

    if kind in ("pdf", "plan"):
        import pypdfium2 as pdf

        doc = pdf.PdfDocument(source)
        if pdf.raw.FPDF_GetSecurityHandlerRevision(doc) != -1:
            raise ValueError
        numbers = selection(pages, len(doc))
        if kind == "plan":
            (folder / "selection.json").write_text(json.dumps(list(numbers)))
            doc.close()
            return
        for number in numbers:
            page = doc[number - 1]
            w, h = page.get_size()
            bitmap = page.render(scale=pdf_scale(w, h))
            image = bitmap.to_pil()
            save(image, number, [w, h])
            try:
                labels = printed_labels(page, image, h, pdf_scale(w, h), rows[-1])
            except (ValueError, IndexError, AttributeError, OverflowError, RuntimeError, pdf.PdfiumError):
                labels = [["uncertain", 0, 0, 0]]
            if labels:
                rows[-1]["navigation"] = labels
            try:
                rows[-1]["scanned"] = scanned(page)
            except (ValueError, RuntimeError, pdf.PdfiumError):
                rows[-1]["scanned"] = False
            bitmap.close()
            page.close()
        doc.close()
    else:
        with Image.open(source, formats=[kind.upper()]) as im:
            if (
                pages
                or im.width * im.height > 32_000_000
                or max(im.size) > 12000
                or getattr(im, "is_animated", False)
            ):
                raise ValueError
            save(ImageOps.exif_transpose(im), 1, im.size, im.getexif().get(274, 1))
            rows[-1]["scanned"] = True
    (folder / "mapping.json").write_text(json.dumps(rows))


if __name__ == "__main__":
    decode(Path.cwd(), *sys.argv[1:])
