"""Original-page coordinates for a dedicated overlay, independent of MuseScore's layout."""

import base64
import hashlib
import io
import json
import math
import re
import zipfile
from fractions import Fraction
from xml.etree import ElementTree as ET

from ..workspace import atomic_write
from . import adapters, geometry, layout, music, notation, pipeline
from .music import require


def source_pages(folder, state):
    """Resolve the actual page numbers, including skipped covers and partial PDF selections."""
    work = adapters.safe(folder.parent / "segments")
    result = {}
    for marker in work.glob("*.json"):
        record = pipeline.read_json(marker)
        if record.get("split") or record.get("fingerprint") != state["fingerprint"]:
            continue
        require(re.fullmatch("part-[a-z0-9_]+", record["folder"]))
        part = adapters.safe(work / record["folder"])
        for j, row in enumerate(record["pages"]):
            require(row["page"] not in result)
            result[row["page"]] = (part, j)
    return result


def symbols(part, j, boxes, counts=None):
    """Use OMR centers only when systems, staff and stack boundaries agree."""
    empty = [[] for _ in boxes]
    measured = part / "places.json"
    if measured.is_file():
        rows = pipeline.read_json(measured)[j]
        return [[tuple(item) for item in row] for row in rows] if len(rows) == len(boxes) else empty
    books = list(part.glob("omr/**/*.omr"))
    if len(books) != 1:
        return empty
    try:
        with zipfile.ZipFile(adapters.safe(books[0])) as archive:
            music.members(archive, 256 << 20)
            name = f"sheet#{j + 1}/sheet#{j + 1}.xml"
            require(archive.getinfo(name).file_size <= music.LIMIT)
            sheet = music.parse(archive.read(name), geometry=True)
        geometry.split_stacks(sheet, boxes, counts)
        rows = []
        for system in sheet.findall(".//system"):
            require(len(system.findall("part/staff")) == 1)
            items = []
            for node in system.findall(".//inters/*"):
                b = node.find("bounds")
                if b is not None and node.tag in (
                    "clef",
                    "key",
                    "time-number",
                    "time-whole",
                    "head",
                    "rest",
                    "dynamics",
                    "articulation",
                ):
                    x, y, w, h = (int(b.get(k)) for k in ("x", "y", "w", "h"))
                    items.append((x + w / 2, y + h / 2, node.tag, w, node.get("shape", "")))
            for k, stack in enumerate(system.findall("stack")):
                if stack.get("special") == "CAUTIONARY":
                    continue
                left, y, right, low = boxes[len(rows)]
                space = (low - y) / 12
                a, b = float(stack.get("left")), float(stack.get("right"))
                require(abs(b - right) <= space and (abs(a - left) <= space or k == 0 and left <= a < right))
                row = sorted(t for t in items if a <= t[0] < b)
                require(
                    all(y - 2 * space <= t[1] <= low + 2 * space for t in row if t[2] in ("head", "rest"))
                )
                rows.append(row)
        return rows if len(rows) == len(boxes) else empty
    except (OSError, ValueError, TypeError, IndexError, KeyError, ET.ParseError, zipfile.BadZipFile):
        return empty


def number(node, key, default=0):
    try:
        value = float(node.get(key))
        if math.isfinite(value) and abs(value) < 100000:
            return value
    except (TypeError, ValueError):
        pass
    return default


def pitch_y(note, clef):
    """Written pitch in staff spaces. An OMR mismatch must remain visible."""
    if note.find("rest") is not None:
        return 2
    step = note.findtext("pitch/step")
    octave = note.findtext("pitch/octave", "")
    if (
        step in list("CDEFGAB")
        and octave.isdecimal()
        and len(octave) == 1
        and re.fullmatch("[GFC][1-5]", clef)
    ):
        anchor = {"G": 32, "F": 24, "C": 28}[clef[0]]
        return 5 - int(clef[1]) + (anchor - int(octave) * 7 - "CDEFGAB".index(step)) / 2
    return -number(note, "default-y", -20) / 10


def label(node):
    if node.tag == "dynamics":
        return "".join(n.tag for n in node)
    if node.tag == "metronome":
        return {"quarter": "♩", "half": "𝅗𝅥", "eighth": "♪"}.get(node.findtext("beat-unit"), "♩") + (
            "·" * len(node.findall("beat-unit-dot")) + "=" + node.findtext("per-minute", "")
        )
    return {
        "segno": "𝄋",
        "coda": "𝄌",
        "trill-mark": "tr",
        "accent": ">",
        "staccato": "•",
        "tenuto": "–",
        "fermata": "𝄐",
        "tremolo": "∕" * min(4, int(node.text))
        if node.tag == "tremolo" and node.text in ("1", "2", "3", "4")
        else "∕",
        "wedge": {"crescendo": "<", "diminuendo": ">"}.get(node.get("type"), "│"),
    }.get(node.tag, (node.text or "").strip() or node.tag)[:120]


def mark_nodes(measure):
    i = 0
    for node in measure:
        if node.tag == "direction":
            for n in node.findall("direction-type/*"):
                yield n, i, node.get("placement") == "below"
        if node.tag == "note":
            for path in (
                "notations/articulations/*",
                "notations/ornaments/*",
                "notations/fermata",
                "notations/dynamics",
            ):
                for n in node.findall(path):
                    yield n, i, n.get("placement") == "below"
            i += 1


def interval(measure, bar, box, pixels, row, first):
    width, height = pixels
    a, y, b, low = box
    space = (low - y) / 12
    top = y + 4 * space
    b = min(width, b)
    require(0 <= a < b and space > 0 and 0 <= top < top + 4 * space <= height)
    heads = [t for t in row if t[2] in ("head", "rest")]
    left = a
    if first and heads:
        # Exclude the system's clef/key/time prefix from the reusable interval.
        edge = max(
            (
                x + w / 2
                for x, _, tag, w, _ in row
                if tag in ("clef", "key", "time-whole", "time-number") and x + w / 2 < heads[0][0] - space / 2
            ),
            default=a,
        )
        left = max(a, edge)
    region = {
        "x": left / width,
        "w": (b - left) / width,
        "staffTop": top / height,
        "staffSpace": space / height,
    }
    notes = measure.findall("note")
    ordered = sorted(range(len(notes)), key=lambda i: Fraction(bar["events"][i]["start"]))
    ranks = {i: n for n, i in enumerate(ordered)}
    matched = {}
    if (
        len(heads) == len(notes)
        and all(left <= t[0] <= b for t in heads)
        and all((notes[i].find("rest") is not None) == (t[2] == "rest") for i, t in zip(ordered, heads))
    ):
        matched = dict(zip(ordered, heads))
    points = []
    xml_width = number(measure, "width")
    for i, (note, event) in enumerate(zip(notes, bar["events"])):
        v = pitch_y(note, bar["clef"])
        rest = event["pitch"] == "rest"
        method = "spacing"
        u = (ranks[i] + 0.5) / len(notes)
        if i in matched:
            x, cy, *_ = matched[i]
            u = (x - left) / (b - left)
            if rest or abs((cy - top) / space - v) < 0.32:
                v = (cy - top) / space
                method = "omr"
            else:
                method = "omr-x"
        elif xml_width > 0 and note.get("default-x") is not None:
            u = 1 - (xml_width - number(note, "default-x") - 6) * space / 10 / (b - left)
            if 0 <= u <= 1:
                method = "xml"
            else:
                u = (i + 0.5) / len(notes)
        points.append(
            {
                "id": event["event_id"],
                "kind": "rest" if rest else "note",
                "text": event["pitch"],
                "u": u,
                "v": v,
                "method": method,
                "type": note.findtext("type", "quarter"),
                "stem": note.findtext("stem", ""),
                "dots": len(note.findall("dot")),
                "accidental": event["accidental"],
                "voice": event["voice"],
                "start": event["start"],
            }
        )

    def mark(n, u, v):
        method = "estimate"
        if n.get("default-x") is not None and xml_width > 0:
            u = 1 - (xml_width - number(n, "default-x")) * space / 10 / (b - left)
            method = "xml"
        u += number(n, "relative-x") * space / 10 / (b - left)
        v = -(number(n, "default-y", -10 * v) + number(n, "relative-y")) / 10
        if n.tag == "dynamics":
            hits = [t for t in row if t[2] == "dynamics" and t[4] == "DYNAMICS_" + label(n).upper()]
            if len(hits) == 1:
                u, v, method = (hits[0][0] - left) / (b - left), (hits[0][1] - top) / space, "omr"
        points.append(
            {
                "id": "m" + str(len(points) - len(notes) + 1),
                "kind": "mark",
                "type": n.tag,
                "text": label(n),
                "u": max(-1, min(2, u)),
                "v": max(-32, min(36, v)),
                "method": method,
            }
        )

    for n, i, below in mark_nodes(measure):
        mark(n, points[i]["u"] if i < len(notes) else 1, 6 if below else -2)
    return {"region": region, "points": points}


def build(folder, state, sources=None):
    """Generate proposals without mutating the score. Usable by headless importers too."""
    require(state["mapped"])
    sources = source_pages(folder, state) if sources is None else sources
    coords = pipeline.read_json(folder / "source/map.json")
    pages = {p["page"]: p["pixels"] for p in pipeline.read_json(folder / "mapping.json")}
    root = pipeline.score(folder / state["best"])
    bars = music.inspect(root)
    starts = layout.systems(coords)
    require(
        starts is not None
        and len(root.findall("part")) == 1
        and len(coords) == len(bars) == state["measures"]
    )
    groups = {}
    for c in coords:
        page = state["page"][c["page"] - 1]
        groups.setdefault(page, []).append(c)
    require(
        list(groups) == list(pages) and all(p in sources for p in groups), "原譜のページ対応を確認できません"
    )
    rows = []
    for page, entries in groups.items():
        counts = {k: c["split_count"] for k, c in enumerate(entries) if "split_count" in c}
        rows.extend(symbols(*sources[page], [c["box"] for c in entries], counts))
    rests = (state.get("layout") or {}).get("rests", {})
    intervals = []
    positions = layout.spans(len(bars), rests)
    for i, (m, bar, c, row) in enumerate(
        zip(root.find("part").findall("measure"), bars, coords, rows, strict=True)
    ):
        page = state["page"][c["page"] - 1]
        entry = interval(m, bar, c["box"], pages[page], row, i == 0 or i in starts)
        entry["region"]["page"] = page
        start, count = positions[i]
        entry.update(
            index=i, xmlStart=start, xmlCount=count, number=bar["number"], systemStart=i == 0 or i in starts
        )
        intervals.append(entry)
    return {
        "schema": 1,
        "revision": state["best"],
        "intervals": intervals,
        "pages": [{"page": p, "pixels": size} for p, size in pages.items()],
    }


def encoded(doc):
    return json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def edit(intervals, changes):
    """Only geometry and explicit supplemental words. Never accept replacement XML or paths."""
    require(isinstance(changes, list) and 0 < len(changes) <= len(intervals))
    seen = set()
    for change in changes:
        i = change["index"]
        require(type(i) is int and 0 <= i < len(intervals) and i not in seen)
        seen.add(i)
        entry = intervals[i]
        r = entry["region"]

        def bounded(v, lo, hi):
            require(type(v) in (float, int) and lo <= v <= hi, "位置が範囲外です")
            return v

        for k in ("x", "w", "staffTop", "staffSpace"):
            r[k] = bounded(change["region"][k], 0, 1)
        require(
            r["w"] >= 1 / 12000
            and r["staffSpace"] >= 1 / 12000
            and r["x"] + r["w"] <= 1 + 1e-9
            and r["staffTop"] + 4 * r["staffSpace"] <= 1 + 1e-9,
            "小節枠と五線をページ内に収めてください",
        )
        original = [p for p in entry["points"] if p["kind"] != "extra"]
        points = change["points"]
        require(isinstance(points, list) and len(original) <= len(points) <= len(original) + 16)
        for j, new in enumerate(points[len(original) :], 1):
            original.append(
                {
                    "id": f"x{j}",
                    "kind": "extra",
                    "type": "words",
                    "text": notation.clean(new["text"]),
                    "u": 0,
                    "v": 0,
                    "method": "manual",
                }
            )
        entry["points"] = original
        for p, new in zip(original, points):
            require(new["id"] == p["id"])
            mark = p["kind"] in ("mark", "extra")
            if mark:
                p["scale"] = bounded(new.get("scale", 1), 0.25, 4)
                p["aspect"] = bounded(new.get("aspect", 1), 0.25, 4)
            u = bounded(new["u"], -1 if mark else 0, 2 if mark else 1)
            v = bounded(new["v"], -32, 36)
            if (u, v) != (p["u"], p["v"]):
                p.update(u=u, v=v, method="manual")
        entry["adjusted"] = True


def positioned(measure, entry, pixels):
    """Supply layout hints for MusicXML consumers. Center coordinates in JSON remain authoritative."""
    region = entry["region"]
    tenths = region["w"] * pixels[0] * 10 / (region["staffSpace"] * pixels[1])
    require(0 < tenths < 1_000_000)
    measure.set("width", f"{tenths:.4f}")
    notes = measure.findall("note")
    anchors = [p for p in entry["points"] if p["kind"] in ("note", "rest")]
    require(len(notes) == len(anchors))

    def place(node, point, inset=0):
        node.set("default-x", f"{point['u'] * tenths - inset:.4f}")
        node.set("default-y", f"{-point['v'] * 10:.4f}")
        node.attrib.pop("relative-x", None)
        node.attrib.pop("relative-y", None)

    for note, point in zip(notes, anchors):
        place(note, point, 7.5 if point["type"] == "whole" else 6)
    marks = iter(p for p in entry["points"] if p["kind"] == "mark")
    for node, _, _ in mark_nodes(measure):
        point = next(marks, None)
        require(point and point["type"] == node.tag)
        if node.tag in ("words", "rehearsal", "metronome", "segno", "coda", "dynamics", "wedge"):
            place(node, point)
    require(next(marks, None) is None)
    at = list(measure).index(notes[0]) if notes else len(measure)
    for extra in (p for p in entry["points"] if p["kind"] == "extra"):
        direction = ET.Element("direction", placement="above" if extra["v"] < 2 else "below")
        words = ET.SubElement(ET.SubElement(direction, "direction-type"), "words")
        words.text = extra["text"]
        place(words, extra)
        measure.insert(at, direction)
        at += 1


def export(doc, xml):
    root = music.parse(xml, assembled=True)
    # Audiveris records the local filesystem path of the input in these fields.
    for ident in root.findall("identification"):
        for tag in ("source", "miscellaneous"):
            for child in ident.findall(tag):
                ident.remove(child)
    measures = root.findall("part/measure")
    require(sum(e["xmlCount"] for e in doc["intervals"]) == len(measures))
    pages = {p["page"]: p["pixels"] for p in doc["pages"]}
    for e in doc["intervals"]:
        positioned(measures[e["xmlStart"]], e, pages[e["region"]["page"]])
    raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("score.musicxml", raw)
        archive.writestr("alignment.json", encoded(dict(doc, musicxmlSha256=digest(raw))))
    return {"zip": base64.b64encode(buf.getvalue()).decode()}


def control(folder, state, data):
    require(re.fullmatch("r[0-9]+", state["best"]))
    path = adapters.safe(folder / ("alignment-" + state["best"] + ".json"))
    xml = adapters.safe(folder / state["best"] / "score.musicxml").read_bytes()
    sources = source_pages(folder, state)
    if not path.exists():
        doc = build(folder, state, sources)
        with adapters.safe(folder / "input").open("rb") as stream:
            sha = hashlib.sha256()
            fingerprint = hashlib.sha256((state["kind"] + ":" + state["pages"] + ":").encode())
            while chunk := stream.read(1 << 20):
                sha.update(chunk)
                fingerprint.update(chunk)
        require(fingerprint.hexdigest() == state["fingerprint"], "原譜が変わっています")
        doc.update(sourceSha256=sha.hexdigest(), musicxmlSha256=digest(xml))
        raw = encoded(doc)
        atomic_write(path, raw)
    else:
        raw = path.read_bytes()
        doc = json.loads(raw)
        require(
            doc["revision"] == state["best"] and doc["musicxmlSha256"] == digest(xml),
            "楽譜の版が変わっています",
        )
    token = digest(raw)
    if data["action"] != "overlay":
        require(data["token"] == token, "位置が更新されています。読み込み直してください")
        if data["action"] == "overlay_export":
            return export(doc, xml)
        edit(doc["intervals"], data["changes"])
        raw = encoded(doc)
        atomic_write(path, raw)
        return {"token": digest(raw)}
    i = data["index"]
    require(type(i) is int and 0 <= i < len(doc["intervals"]))
    page = doc["intervals"][i]["region"]["page"]
    part, j = sources[page]
    image = adapters.safe(part / f"p{j}.png")
    require(image.stat().st_size <= 64 << 20)
    return {
        "token": token,
        "image": base64.b64encode(image.read_bytes()).decode(),
        "intervals": [e for e in doc["intervals"] if e["region"]["page"] == page],
    }
