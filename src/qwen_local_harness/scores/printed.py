"""Treat visible, positioned PDF navigation labels as proposals only."""

import re
from xml.etree import ElementTree as ET

from . import compare, layout, notation


def placement(coords, label):
    text, left, top, right = label
    matches = []
    for i, row in enumerate(coords):
        x, y, end, bottom = row["box"]
        h = bottom - y
        if y - h / 4 <= top <= y + h / 3 and x <= left < end and right <= end + h / 12:
            if not text.startswith("×") or left > x + (end - x) / 2:
                matches.append(i)
    return matches[0] if len(matches) == 1 else None


def aligned(root, coords):
    bars = root.findall("part/measure")
    if (len(root.findall("part")) != 1 or not bars or len(bars) != len(coords)
            or any(s.text != "1" for s in root.iter("staves"))
            or any(s.text != "1" for s in root.iter("staff"))
            or root.find(".//print[@new-page='yes']") is not None):
        return False
    expected = {i: "new-system" for i, m in enumerate(bars)
                if i and m.find("print[@new-system='yes']") is not None}
    return layout.systems(coords) == expected and all(c["page"] == 1 for c in coords)


def recover(root, coords, labels, crop):
    bars = root.findall("part/measure")
    if not aligned(root, coords):
        return [[0, "原譜の反復・移動標識と段の対応を確認してください"]]
    holds, totals, jumps = [], {}, []
    for label in labels:
        i = placement(coords, label)
        text = label[0]
        if i is None or text == "uncertain":
            return [[0, "原譜の反復・移動標識の位置を確認してください"]]
        if re.fullmatch(r"× ?[0-9]{1,5}", text):
            totals.setdefault(i, []).append(int(text[1:]))
        else:
            start, _, end, _ = coords[i]["box"]
            if text in ("Segno", "Coda", "\ue047", "\ue048") and label[1] > start+(end-start)/3:
                return [[i, "移動先の標識と小節の先頭位置を確認してください"]]
            jumps.append((i, text))
    for i, values in totals.items():
        bar = bars[i]
        ends = bar.findall("barline/repeat[@direction='backward']")
        n = values[0]
        hints, conflicts = notation.repetition_evidence(bar)
        if (len(values) == len(ends) == 1 and 2 <= n <= 10000
                and ends[0] in [r for line in bar.findall("barline") if line.get("location", "right") == "right"
                               for r in line.findall("repeat")]
                and ends[0].get("times") in (None, str(n))
                and not conflicts and all(h["total"] == n for h in hints)
                and compare.repeat_dots(crop(i), "backward")):
            ends[0].set("times", str(n))
            holds.append([i, f"原譜の印字と終端の反復点から合計{n}回を提案。回数を確認してください"])
        else:
            holds.append([i, "印字回数と反復の終端・重複・合計回数を確認してください"])
    if jumps:
        holds.extend(navigation(bars, jumps))
    return holds


def navigation(bars, jumps):
    # Only reconstruct one complete, unambiguous chain. Do not override an
    # existing route, infer which ending applies or merge separate labels.
    mapped = {"\ue047": "segno", "Segno": "segno", "\ue048": "coda", "Coda": "coda",
              "To Coda": "tocoda", "Fine": "fine"}
    route = {}
    pending = [[i, "原譜の移動標識と演奏順を確認してください"] for i in sorted({i for i, _ in jumps})]
    if any(bar.find("barline/segno") is not None or bar.find("barline/coda") is not None
           or any(m.startswith(("jump:", "repeat:", "ending:", "segno", "coda", "words:"))
               for m in notation.marks(bar)) for bar in bars):
        return pending
    for i, text in jumps:
        key = mapped.get(text)
        if not key and re.fullmatch(r"D\.[SC]\.(?: al (?:Coda|Fine))?", text):
            key = "dalsegno" if text.startswith("D.S.") else "dacapo"
        if not key or key in route:
            return pending
        route[key] = (i, text)
    moves = set(route) & {"dalsegno", "dacapo"}
    if len(moves) != 1:
        return pending
    move = moves.pop()
    dest = {"segno"} if move == "dalsegno" else set()
    index, word = route[move]
    finish = {"tocoda", "coda"} if word.endswith("Coda") else {"fine"} if word.endswith("Fine") else set()
    if set(route) != {move} | dest | finish:
        return pending
    start = route["segno"][0] if dest else 0
    if not start < index:
        return pending
    if "fine" in finish and not start <= route["fine"][0] < index:
        return pending
    if "coda" in finish and not start <= route["tocoda"][0] < index < route["coda"][0]:
        return pending
    # Studio drops directions written after the final note on export.
    # Anchor the printed label on that note, offset the sound to its end.
    exits = {}
    for key, (i, _) in route.items():
        if key in {"coda", "segno"}:
            continue
        bar = bars[i]
        notes = bar.findall("note")
        if not notes or any(bar.find(tag) is not None for tag in ("backup", "forward")):
            return pending
        last = notes[-1]
        duration = last.findtext("duration", "")
        if not re.fullmatch(r"[1-9][0-9]{0,8}", duration) or last.find("chord") is not None:
            return pending
        exits[key] = (list(bar).index(last), duration)
    if len({i for i, _ in route.values()}) != len(route):
        return pending
    for key, (i, text) in route.items():
        bar = bars[i]
        position = next((j for j, node in enumerate(bar) if node.tag == "note"), len(bar))
        direction = ET.Element("direction", placement="above")
        kind = ET.SubElement(direction, "direction-type")
        if key in {"coda", "segno"}:
            ET.SubElement(kind, key)
        else:
            position = exits[key][0]
            ET.SubElement(kind, "words").text = text
        sound = ET.SubElement(direction, "sound", {key: "yes" if key in {"fine", "dacapo"} else "1"})
        if key in exits:
            ET.SubElement(sound, "offset").text = exits[key][1]
        bar.insert(position, direction)
    return pending


def validate_marks(changes, native):
    from .music import require

    bars = native.findall("./Score/Staff/Measure")
    for i, measure in changes.items():
        bar = bars[i]
        end = measure.find("barline/repeat[@direction='backward']")
        if end is not None:
            require(bar.findtext("endRepeat") == end.get("times"), "再読込後の反復回数を確認してください")
        for direction in measure.findall("direction"):
            sound = direction.find("sound")
            if sound is None:
                continue
            for key in ("segno", "coda"):
                if sound.get(key):
                    require(key in [node.text for node in bar.iter("sym")], "再読込後の移動先を確認してください")
            if any(sound.get(key) for key in ("dalsegno", "dacapo", "fine", "tocoda")):
                word = direction.findtext("direction-type/words")
                require(word and word in [node.text for node in bar.iter("text")], "再読込後の移動指示を確認してください")
