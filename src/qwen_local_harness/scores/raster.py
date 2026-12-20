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
            save(bitmap.to_pil(), number, [w, h])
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
