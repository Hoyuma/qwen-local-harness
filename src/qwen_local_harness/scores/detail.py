"""Full-height views for notation. The fixed 192px glyph crops remain unchanged."""

import io
import json
import re

from PIL import Image, ImageDraw

from . import adapters
from .music import require


def png(image):
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def view(page, box):
    x, y, end, bottom = box
    space = (bottom - y) / 12
    require(0 < space and 0 <= x < end <= page.width + 1)
    # Leave room for rehearsal boxes over the barline and text just below the staff.
    top = max(0, round(y - 5 * space))
    left = max(0, round(x - 1.6 * space))
    right = min(page.width, round(end + 0.35 * space))
    low = min(page.height, round(bottom + 3 * space))
    im = page.crop((left, top, right, low))
    scale = min(18 / space, 1120 / im.width, 420 / im.height)
    out = im.resize(
        (max(1, round(im.width * scale)), max(1, round(im.height * scale))),
        Image.Resampling.LANCZOS,
    )
    pen = ImageDraw.Draw(out)
    for edge in (x, end):
        pos = round((edge - left) * scale)
        pen.line((pos, 0, pos, 12), 0, 2)
        pen.line((pos, out.height - 12, pos, out.height), 0, 2)
    return out


def pair(left, right):
    out = Image.new("L", (max(left.width, right.width), left.height + right.height + 20), 255)
    out.paste(left)
    out.paste(right, (0, left.height + 20))
    ImageDraw.Draw(out).line((0, left.height + 10, out.width, left.height + 10), 140, 2)
    return png(out)


def source_views(folder, state, check):
    """Also restore expanded crops for pre-existing jobs using their exact saved page maps."""
    dest = folder / "source"
    coords = json.loads(adapters.safe(dest / "map.json").read_bytes())
    if not coords or (dest / "details.ready").exists():
        return
    work = adapters.safe(folder.parent / "segments")
    by_page = {}
    for i, c in enumerate(coords):
        by_page.setdefault(state["page"][c["page"] - 1], []).append((i, c["box"]))
    done = set()
    for marker in work.glob("*.json"):
        record = json.loads(adapters.safe(marker).read_bytes())
        if record.get("split") or record.get("fingerprint") != state["fingerprint"]:
            continue
        require(re.fullmatch("part-[a-z0-9_]+", record["folder"]))
        part = adapters.safe(work / record["folder"])
        for n, row in enumerate(record["pages"]):
            check()
            number = row["page"]
            boxes = by_page.get(number, [])
            require([b for _, b in boxes] == [c["box"] for c in record["coords"] if c["page"] == n + 1])
            page = adapters.load(part / f"p{n}.png")
            first = number == 1 or (1 in state.get("skipped", []) and boxes and boxes[0][0] == 0)
            if first and boxes:
                end = min(page.height // 3, max(0, boxes[0][1][1]))
                if end > 48:
                    header = page.crop((0, 0, page.width, end))
                    header.thumbnail((2000, 900))
                    header.save(dest / "header.png")
            for i, box in boxes:
                check()
                view(page, box).save(dest / f"detail{i}.png")
                strip = heading(page, box)
                if strip:
                    strip.save(dest / f"heading{i}.png")
                elif i == 0 and first:
                    x, y, end, bottom = box
                    space = (bottom - y) / 12
                    if y > 4 * space:
                        strip = page.crop((x, max(0, round(y - 5 * space)), end, y))
                        strip.thumbnail((1200, 240))
                        strip.save(dest / "opening.png")
                done.add(i)
    require(len(done) == len(coords), "原譜の拡大画像を復元できません")
    (dest / "details.ready").touch()


class Views:
    def __init__(self, folder):
        self.folder = folder
        self.current = self.page = self.directory = None

    def source(self, index):
        return adapters.load(self.folder / "source" / f"detail{index}.png")

    def render(self, rev, index):
        directory = self.folder / rev
        if self.directory != directory:
            self.coords = json.loads(adapters.safe(directory / "map.json").read_bytes())
            self.paths = {
                int(m[1] or 1): path
                for path in directory.glob("print*.png")
                if (m := re.fullmatch(r"print(?:-(\d+))?\.png", path.name))
            }
            self.directory = directory
        row = self.coords[index]
        path = self.paths[row["page"]]
        if path != self.current:
            self.page = adapters.load(path)
            self.current = path
        return view(self.page, row["box"])


def heading(page, box):
    """Find a closed frame above the left boundary, not a number at the next barline."""
    x, y, end, bottom = box
    space = (bottom - y) / 12
    left = max(0, round(x - 4 * space))
    top = max(0, round(y - 8 * space))
    right = min(end, round(x + 10 * space))
    base = round(y + 3.5 * space)
    region = page.crop((left, top, right, base))
    resized = region.resize(
        (
            max(1, round(region.width * 12 / space)),
            max(1, round(region.height * 12 / space)),
        )
    )
    pixel = resized.point(lambda v: 255 if v < 155 else 0).load()
    w, h = resized.size
    lines = []
    for row in range(h):
        start = 0
        for col in range(w + 1):
            if col == w or not pixel[col, row]:
                if 25 <= col - start <= 95:
                    lines.append((row, start, col - 1))
                start = col + 1
    for i, (a, l, r) in enumerate(lines):
        for b, ll, rr in lines[i + 1 :]:
            if (
                26 <= b - a <= 65
                and abs(ll - l) <= 3
                and abs(rr - r) <= 3
                and all(
                    sum(
                        any(pixel[k, row] for k in range(max(0, c - 2), min(w, c + 3))) for row in range(a, b)
                    )
                    >= (b - a) * 0.86
                    for c in (l, r)
                )
            ):
                x0 = left + round((l - 5) * space / 12)
                x1 = min(page.width, x0 + round(39 * space))
                y0 = max(0, top + round((a - 8) * space / 12))
                y1 = min(page.height, top + round((b + 8) * space / 12))
                strip = page.crop((max(0, x0), y0, x1, y1))
                strip.thumbnail((1200, 240))
                return strip
