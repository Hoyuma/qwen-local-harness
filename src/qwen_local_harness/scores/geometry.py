"""Coordinate fallback when barlines alone do not match the XML, e.g. multi-measure rests."""

import zipfile
from xml.etree import ElementTree as ET

from PIL import Image

from . import adapters, music


def source_boxes(folder, count):
    files = list(folder.glob("omr/**/*.omr"))
    if len(files) != 1:
        return []
    pages = []
    with zipfile.ZipFile(adapters.safe(files[0])) as archive:
        music.members(archive, 256 << 20)
        for n in range(1, count + 1):
            name = f"sheet#{n}/sheet#{n}.xml"
            if name not in archive.namelist() or archive.getinfo(name).file_size > music.LIMIT:
                return []
            sheet = music.parse(archive.read(name), geometry=True)
            boxes = []
            for system in sheet.findall(".//system"):
                staffs = system.findall("part/staff")
                if len(staffs) != 1:
                    return []
                lines = staffs[0].findall("lines/line")
                if len(lines) != 5:
                    return []
                top, bottom = (line.findall("point") for line in (lines[0], lines[4]))
                if not top or not bottom:
                    return []
                for stack in system.findall("stack"):
                    if stack.get("special") == "CAUTIONARY":
                        continue
                    x0, x1 = float(stack.get("left")), float(stack.get("right"))
                    middle = (x0 + x1) / 2
                    y0, y1 = (
                        float(min(row, key=lambda pt: abs(float(pt.get("x")) - middle)).get("y"))
                        for row in (top, bottom)
                    )
                    boxes.append((x0, y0, x1, y1))
            pages.append(boxes)
    return pages


def split_stacks(sheet, boxes, counts):
    """Project verified boundaries onto a freshly parsed graph. Never modify the archive."""
    if not counts:
        return
    pos = 0
    for system in sheet.findall(".//system"):
        seams = set()
        for k, stack in enumerate(system.findall("stack")):
            music.require(not stack.get("special") and pos < len(boxes))
            count = counts.get(pos, 1)
            music.require(type(count) is int and 1 <= count <= len(boxes) - pos)
            left, y, _, bottom = boxes[pos]
            right = boxes[pos + count - 1][2]
            tol = (bottom - y) * .05
            start = float(stack.get("left"))
            music.require(abs(start - left) <= tol or k == 0 and left <= start < boxes[pos][2])
            music.require(abs(float(stack.get("right")) - right) <= tol)
            # Both consumers use only these two edges for symbol membership.
            stack.set("left", str(left))
            stack.set("right", str(boxes[pos][2]))
            index = list(system).index(stack)
            for j in range(1, count):
                x, top, end, _ = boxes[pos + j]
                music.require(x == boxes[pos + j - 1][2] and abs(top - y) <= tol)
                seams.add(x)
                system.insert(index + j, ET.Element("stack", left=str(x), right=str(end)))
            pos += count
        # A missed barline can itself produce a phantom hollow head. Only
        # discard a box straddling a seam already verified against the ink
        # and both independent reads. Keep nearby heads on either side.
        if seams:
            for nodes in system.findall(".//inters"):
                for head in nodes.findall("head"):
                    bounds = head.find("bounds")
                    if bounds is None:
                        continue
                    x, width = int(bounds.get("x")), int(bounds.get("w"))
                    if any(x < seam < x + width for seam in seams):
                        nodes.remove(head)
    music.require(pos == len(boxes))


def rendered_boxes(folder, count):
    path = adapters.safe(folder / "print.mpos")
    if not path.exists() or path.stat().st_size > music.LIMIT:
        return []
    pages = [[] for _ in range(count)]
    last = -1
    for i, elem in enumerate(music.parse(path.read_bytes()).findall("elements/element")):
        page = int(elem.get("page"))
        if not 0 <= page < count or page < last or elem.get("id") != str(i):
            return []
        # MuseScore's mpos export reports twelfths of a pixel at the PNG export resolution.
        x, y, w, h = (float(elem.get(k)) / 12 for k in ("x", "y", "sx", "sy"))
        pages[page].append((x, y, x + w, y + h))
        last = page
    return pages


def remap(folder, directory, images, expected, *, source=False, check=None):
    """Commit crops only for a complete, ordered correspondence. Never zip away missing measures."""
    try:
        layout = (source_boxes if source else rendered_boxes)(folder, len(images))
        if not layout or not all(layout) or sum(map(len, layout)) != expected:
            return []
        coords = []
        for page, (boxes, path) in enumerate(zip(layout, images), 1):
            with Image.open(adapters.safe(path)) as im:
                for left, top, right, bottom in boxes:
                    h = bottom - top
                    if not (
                        0 <= left < right <= im.width + 1
                        and 0 <= top < bottom <= im.height
                        and h >= 12
                        and right - left >= 8
                    ):
                        return []
                    box = list(map(round, (left, top - h, right, bottom + h)))
                    coords.append({"page": page, "box": box})
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError, zipfile.BadZipFile, OverflowError):
        return []
    current = None
    for i, coord in enumerate(coords):
        if current != coord["page"]:
            if check:
                check()
            current = coord["page"]
            im = adapters.load(images[current - 1])
        x, y, end, bottom = coord["box"]
        crop = Image.new("L", (end - x, bottom - y), 255)
        crop.paste(im, (-x, -y))
        width = max(1, min(1600, round(192 * crop.width / crop.height)))
        crop.resize((width, 192), Image.Resampling.LANCZOS).save(directory / f"bar{i}.png")
    return coords
