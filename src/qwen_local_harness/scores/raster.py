"""One short-lived decoder per upload. Never pass the PDF to an application or model."""

import json
import re
import sys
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
_LABEL = re.compile(
    r"(?<![^\s])(?:×[ ]?[0-9]{1,5}|D\.[SC]\.(?: al (?:Coda|Fine))?|To Coda|Fine|"
    r"Segno|Coda|\ue047|\ue048)(?=\s|$)"
)


def isolated_count(text, line, matches, content):
    # A PDF text run can contain a page number, every notehead on a page
    # and one repeat count, in drawing order. Accept only known glyphs
    # and distant digits. Qualifiers, adjacent numbers and words veto it.
    if len(matches) != 1 or not matches[0].group().startswith("×"):
        return False
    m = matches[0]
    tail = line.group()[m.end():]
    prefix = line.group()[:m.start()]
    if tail.strip() or "\ue0a4" not in prefix or re.search(r"[^0-9\s\ue044\ue050\ue0a4]", prefix):
        return False
    x, y, u, v = text.get_charbox(line.start()+m.start())
    right = text.get_charbox(line.start()+m.end()-1)[2]
    gap = 5 * max(u-x, v-y)
    # PDF extraction order and line breaks do not imply visual distance.
    # A suffix or extra digit may be stored as a separate text run.
    if len(content) > 4096:
        return False
    for j, char in enumerate(content):
        if line.start()+m.start() <= j < line.start()+m.end():
            continue
        if char.isspace() or char in "\ue044\ue050\ue0a4":
            continue
        a, b, c, d = text.get_charbox(j)
        if not (a < c and b < d and (c < x-gap or a > right+gap or d < y-gap or b > v+gap)):
            return False
    return True


def printed_labels(page, image, height, scale, row=None):
    if page.get_rotation() or tuple(page.get_bbox()[:2]) != (0, 0):
        return []
    text = page.get_textpage()
    try:
        count = text.count_chars()
        if not 1 <= count <= 24000:
            return []
        content = text.get_text_range(0, count)
        if len(content) != count:
            return []
        spans = []
        for line in re.finditer(r"[^\r\n]+", content):
            matches = list(_LABEL.finditer(line.group()))
            if not matches:
                continue
            # A suffix like "more times" changes the meaning of a count.
            if _LABEL.sub("", line.group()).strip() and not isolated_count(text, line, matches, content):
                return [["uncertain", 0, 0, 0]]
            spans.extend((m.group(), line.start()+m.start(), line.start()+m.end()) for m in matches)
        if row is not None and len(spans) <= 128:
            row["navigation_read"] = True
        if not spans or len(spans) > 128:
            return []
        return visible_labels(page, image, height, scale, text, content, spans)
    finally:
        text.close()


def visible_labels(page, image, height, scale, text, content, spans):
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
            boxes.append((x, y, u, v))
        if not boxes or not all(a[0] < b[0] and b[0]-a[2] < 80 and abs(a[3]-b[3]) < 50
                                for a, b in zip(boxes, boxes[1:])):
            return uncertain
        labels.append((value, boxes))
    for obj in objects.values():
        if not pdf.raw.FPDFPageObj_SetIsActive(obj, 0):
            return uncertain
    second = page.render(scale=scale)
    try:
        other = second.to_pil()
        result = []
        for value, boxes in labels:
            for box in boxes:
                diff = ImageChops.subtract(other.crop(box).convert("L"), image.crop(box).convert("L"))
                if sum(diff.histogram()[80:]) < max(2, diff.width*diff.height//25):
                    return uncertain
            result.append([value, boxes[0][0], min(z[1] for z in boxes), boxes[-1][2]])
        return result
    finally:
        second.close()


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
    (folder / "mapping.json").write_text(json.dumps(rows))


if __name__ == "__main__":
    decode(Path.cwd(), *sys.argv[1:])
