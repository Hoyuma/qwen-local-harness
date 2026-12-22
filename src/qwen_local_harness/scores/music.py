"""Read bounded partwise scores. Keep the tree intact and address notes by ordinal, never XPath input."""

import copy
import json
import re
import zipfile
import zlib
from contextlib import contextmanager
from fractions import Fraction as Q
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET

LIMIT = 12 << 20
BOOK_LIMIT = 64 << 20
MAX_BARS = 12000


class Problem(ValueError):
    """Only these short, operator-facing messages may cross the console boundary."""


def require(ok, message="楽譜の形式または容量を確認してください"):
    if not ok:
        raise Problem(message)


def parse(raw, *, geometry=False, assembled=False):
    require(0 < len(raw) <= (BOOK_LIMIT if assembled else LIMIT))
    text = raw.decode("utf-8-sig")
    require("\0" not in text and "<!ENTITY" not in text and "<![" not in text)
    text = re.sub(
        r'<!DOCTYPE\s+score-partwise\s+PUBLIC\s+"[^"]+"\s+"https?://www.musicxml.org/dtds/partwise.dtd"\s*>',
        "",
        text,
    )
    require("<!DOCTYPE" not in text)
    root = ET.fromstring(text)
    if geometry:
        return root
    for node in root.iter():
        require(node.tag.split("}")[-1].lower() not in {"script", "image", "credit-image", "link", "include"})
        require(not any(k.split("}")[-1].lower() in {"href", "source", "src", "base"} for k in node.attrib))
    return root


def members(archive, limit=64 << 20):
    entries = archive.infolist()
    require(len(entries) <= 2048 and sum(i.file_size for i in entries) <= limit)
    names = {i.filename for i in entries}
    require(len(names) == len(entries))
    for name in names:
        require(
            not name.startswith("/")
            and "\\" not in name
            and ":" not in name
            and ".." not in PurePosixPath(name).parts
        )
    return names


@contextmanager
def verified_export(path, required, limit):
    """Reject incomplete converter output, including damaged side files, before use."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = members(archive, limit)
            require(required in names and archive.getinfo(required).file_size > 0,
                    "OMR または MXL の ZIP に必要な項目がありません。保存先を確認してください")
            # Check the cumulative uncompressed size and paths before streaming CRCs.
            require(all(not info.flag_bits & 1 and info.compress_type in
                        (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for info in archive.infolist()),
                    "OMR または MXL の ZIP 形式を確認してください")
            require(archive.testzip() is None, "OMR または MXL の ZIP に破損した項目があります")
            yield archive
    except (zipfile.BadZipFile, EOFError, KeyError, NotImplementedError, zlib.error):
        raise Problem("OMR または MXL の ZIP を読み戻せません。保存先を確認してください") from None


def read_score(path):
    require(0 < path.stat().st_size <= LIMIT)
    if path.suffix.lower() == ".mxl":
        with verified_export(path, "META-INF/container.xml", 64 << 20) as archive:
            refs = parse(archive.read("META-INF/container.xml")).findall(".//{*}rootfile")
            require(len(refs) == 1, "MXL の楽譜が一意ではありません")
            name = refs[0].attrib["full-path"]
            require(archive.getinfo(name).file_size <= LIMIT)
            raw = archive.read(name)
    else:
        raw = path.read_bytes()
    root = parse(raw)
    require(
        root.tag == "score-partwise" and root.find("part/measure/note") is not None,
        "有効な楽章がありません",
    )
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


TYPES = {
    "long": 16,
    "breve": 8,
    "whole": 4,
    "half": 2,
    "quarter": 1,
    "eighth": Q(1, 2),
    "16th": Q(1, 4),
    "32nd": Q(1, 8),
    "64th": Q(1, 16),
    "128th": Q(1, 32),
    "256th": Q(1, 64),
    "512th": Q(1, 128),
    "1024th": Q(1, 256),
}
VALUES = {
    str(Q(d) * factor): (name, dots)
    for name, d in TYPES.items()
    for dots, factor in enumerate([1, Q(3, 2), Q(7, 4), Q(15, 8), Q(31, 16)])
}
ACC = {"-1": "flat", "0": "natural", "1": "sharp"}


def pitch(note):
    if note.find("rest") is not None:
        return "rest"
    step = note.findtext("pitch/step", "?")
    alt = str(Q(note.findtext("pitch/alter", "0")))
    return step + {"0": "", "1": "#", "-1": "b"}.get(alt, "?") + note.findtext("pitch/octave", "")


def plain_note(note, *, rhythm=False, grace=False):
    """Exclude pitch-dependent notation not represented by our event summary."""
    if (note.attrib.keys() - {"id", "default-x", "default-y", "relative-x", "relative-y"}
            or note.findtext("staff", "1") != "1" or note.findtext("stem", "up") not in ("up", "down")
            or note.findtext("type") not in (("eighth",) if grace else ("quarter", "half") if rhythm else ("quarter",))):
        return False
    tags = [child.tag for child in note]
    allowed = {"pitch", "duration", "voice", "type", "staff", "stem"}
    if rhythm:
        allowed.update(("dot", "rest"))
    if len(tags) != len(set(tags)) or set(tags) - allowed:
        return False
    value = note.find("pitch")
    if value is None and not (rhythm and "rest" in tags and "stem" not in tags):
        return False
    if (value is not None and "rest" in tags) or any(
        len(child) or child.attrib.keys() - ({"default-x", "default-y"} if child.tag == "stem" else set())
        for child in note if child.tag != "pitch"
    ):
        return False
    if value is None:
        return True
    names = [child.tag for child in value]
    return (len(names) == len(set(names)) and set(names) in ({"step", "octave"}, {"step", "alter", "octave"})
            and not value.attrib and not any(child.attrib or len(child) for child in value))


def grace_notes(measure):
    """Only one optional trill over the principal, no other marks or timing directives."""
    if measure.attrib.keys() - {"number", "width", "id"} or any(n.tag != "note" for n in measure):
        return False
    eighth = measure.findtext("note/type") == "eighth"
    for i, note in enumerate(measure):
        if note.find("notations") is not None:
            if i != int(eighth):
                return False
            note = copy.deepcopy(note)
            marks = note.find("notations")
            trill = marks.find("ornaments/trill-mark")
            if (trill is None or len(list(marks.iter())) != 3 or marks.attrib or marks[0].attrib
                    or trill.attrib.keys() - {"placement"}):
                return False
            note.remove(marks)
        if note.find("pitch") is None or note.find("dot") is not None:
            return False
        if not plain_note(note, rhythm=True, grace=eighth and i == 0):
            return False
    return True


def inspect(root):
    from . import techniques
    from .notation import marks, repetition_evidence

    bars = []
    parts = root.findall("part")
    require(parts and len({p.get("id") for p in parts}) == len(parts))
    for part in parts:
        start = len(bars)
        div, meter, clef, key, transpose, staves = None, None, "", "0", "", 1
        octave_clef = False
        special_staff = False
        active_styles = set()
        for index, measure in enumerate(part.findall("measure"), 1):
            pos = end = last = Q()
            events, issues = [], []
            styled = bool(active_styles)
            opening_clef = None
            complex_bar = any(
                n.tag
                in {
                    "chord",
                    "grace",
                    "cue",
                    "time-modification",
                    "tie",
                    "tied",
                    "slur",
                    "multiple-rest",
                    "repeat",
                    "ending",
                    "backup",
                    "forward",
                    "unpitched",
                    "tuplet",
                    "octave-shift",
                }
                for n in measure.iter()
            )
            for item in measure:
                if item.tag == "attributes":
                    # Staff tuning and alternative notation can carry over to
                    # following measures. Do not silently retune existing TAB.
                    special_staff |= len(item.findall("clef")) > 1 or any(
                        child.tag in {"instruments", "transpose", "part-symbol"}
                        or child.tag == "staff-details" and (len(child) or child.get("print-object") == "no"
                                                              or child.get("number", "1") != "1")
                        or child.tag == "key" and child.find("fifths") is None
                        or child.tag == "clef" and child.get("number", "1") != "1"
                        for child in item
                    )
                    for style in item.findall("measure-style"):
                        styled = True
                        for mark in style:
                            if mark.get("type") == "start":
                                active_styles.add(mark.tag)
                            elif mark.get("type") == "stop":
                                active_styles.discard(mark.tag)
                    if item.find("divisions") is not None:
                        div = Q(item.findtext("divisions"))
                        require(div > 0, "認識結果の音価単位が不正です。表紙や空白の五線を確認してください")
                    if item.find("time") is not None:
                        t = item.find("time")
                        meter = [(b.text, u.text) for b, u in zip(t.findall("beats"), t.findall("beat-type"))]
                    if item.find("clef") is not None:
                        clef = item.findtext("clef/sign", "") + item.findtext("clef/line", "")
                        octave_clef = item.findtext("clef/clef-octave-change", "0") != "0"
                    key = item.findtext("key/fifths", key)
                    transpose = item.findtext("transpose/chromatic", transpose)
                    staves = int(item.findtext("staves", str(staves)))
                    complex_bar |= bool(events)
                if item.tag not in ("backup", "forward", "note"):
                    continue
                require(div is not None, "divisions がありません")
                grace = item.find("grace") is not None
                length = Q() if grace else Q(item.findtext("duration", "0")) / div
                require(grace or length > 0)
                if item.tag == "backup":
                    pos -= length
                    if pos < 0:
                        issues.append("声部の開始位置")
                    continue
                if item.tag == "forward":
                    pos += length
                else:
                    if opening_clef is None:
                        opening_clef = clef
                    if item.find("chord") is None:
                        last, pos = pos, pos + length
                    end = max(end, last + length)
                    kind = item.findtext("type")
                    dots = len(item.findall("dot"))
                    if kind in TYPES and not grace and item.find("rest[@measure='yes']") is None:
                        scale = Q(item.findtext("time-modification/normal-notes", "1")) / Q(
                            item.findtext("time-modification/actual-notes", "1")
                        )
                        if Q(TYPES[kind]) * (2 - Q(1, 2**dots)) * scale != length:
                            issues.append("音価と付点")
                    events.append(
                        {
                            "event_id": "n" + str(len(events) + 1),
                            "original": item.get("id"),
                            "voice": item.findtext("voice", "1"),
                            "start": str(last),
                            "staff": item.findtext("staff", "1"),
                            "links": [[node.tag, node.get("type"), node.get("number", "1")]
                                      for node in item.findall("notations/*")
                                      if node.tag in ("tied", "slur", "tuplet", "glissando", "slide")],
                            "chord": item.find("chord") is not None,
                            "duration": str(length),
                            "pitch": pitch(item),
                            "accidental": item.findtext("accidental", ""),
                            "alter": str(Q(item.findtext("pitch/alter", "0"))),
                        }
                    )
                end = max(end, pos)
            expected = sum(sum(map(int, b.split("+"))) * Q(4, int(u)) for b, u in meter or [])
            pickup = measure.get("implicit") == "yes" or (index == 1 and end < expected)
            if not expected:
                issues.append("拍子未確定")
            elif end != expected and not (pickup and end < expected):
                issues.append("拍数 " + str(end) + " / " + str(expected))
            complex_bar |= (
                len(parts) != 1
                or staves > 1
                or octave_clef
                or bool(transpose)
                or len({e["voice"] for e in events}) > 1
                or not events
            )
            if not events:
                issues.append("音符・休符の欠落")
            hints, problems = repetition_evidence(measure)
            issues.extend(problems)
            if hints or problems:
                complex_bar = True
            rest = measure.findtext(".//multiple-rest")
            rest_count = int(rest) if rest and re.fullmatch(r"[2-9]|[1-9][0-9]", rest) else 1
            if rest is not None and (rest_count == 1 or len(events) != 1 or events[0]["pitch"] != "rest"):
                issues.append("長休符の小節数")
            if measure.find("backup") is not None and len({e["voice"] for e in events}) == 1 and pos < end:
                issues.append("声部の巻き戻し・拍子を確認")
            seen = set()
            for e in events:
                key_at_time = e["staff"], e["voice"], e["start"], e["pitch"]
                if key_at_time in seen and e["duration"] != "0":
                    issues.append("同じ声部の音が重複")
                    break
                if e["duration"] != "0":
                    seen.add(key_at_time)
            if index == 1 and expected and end < expected and len(events) > 1:
                issues.append("弱起または連符の拍数")
            protected_pitch = special_staff or styled or any(
                item.tag not in {"attributes", "note", "print", "barline"}
                or item.tag == "barline" and any(child.tag != "bar-style" for child in item)
                or item.tag == "note" and not plain_note(item) for item in measure
            )
            rhythm_check = (
                index > 1 and not (complex_bar or special_staff or styled or pickup) and staves == 1
                and not measure.attrib.keys() - {"number", "width", "id"}
                and clef in ("G2", "F4") and key == "0" and 2 <= len(events) <= 4
                and len(issues) == 1 and issues[0].startswith("拍数 ") and meter in ([("4", "4")], [("3", "4")])
                and all(e["alter"] == "0" and e["duration"] in ("1", "3/2", "2", "3") for e in events)
                and all(item.tag == "print" or item.tag == "note" and plain_note(item, rhythm=True)
                        for item in measure)
            )
            grace_check = (
                index > 1 and not (complex_bar or special_staff or styled or pickup) and staves == 1
                and clef == "G2" and key == "0" and 3 <= len(events) <= 5
                and meter in ([("4", "4")], [("3", "4")])
                and all(e["alter"] == "0" and e["voice"] == "1" for e in events)
                and grace_notes(measure)
            )
            bars.append(
                {
                    "part": part.attrib["id"],
                    "measure_index": index,
                    "number": measure.get("number"),
                    "rest_count": rest_count,
                    "meter": meter,
                    # A final courtesy clef belongs to the next notes.
                    "clef": opening_clef if opening_clef is not None else clef,
                    "key": key,
                    "transpose": transpose,
                    "divisions": str(div),
                    "events": events,
                    "marks": marks(measure),
                    **({"rhythm_check": True} if rhythm_check else {}),
                    **({"grace_check": True} if grace_check else {}),
                    **({"alternate_staff": True} if staves != 1 or special_staff or octave_clef else {}),
                    **({"protected_pitch": True} if protected_pitch else {}),
                    **({"repeat_evidence": hints} if hints else {}),
                    "expected": str(expected),
                    "end": str(end),
                    "issues": issues,
                    "complex": complex_bar,
                }
            )
        techniques.annotate(part, bars[start:])
    require(0 < len(bars) <= MAX_BARS, "小節数を確認し、楽譜を分割してください")
    return bars


FIELDS = {
    "revision",
    "part",
    "measure_index",
    "voice",
    "event_id",
    "action",
    "before",
    "after",
    "evidence",
    "decision",
}


def proposal(raw, rev, bar):
    def unique(pairs):
        require(len(dict(pairs)) == len(pairs))
        return dict(pairs)

    require(isinstance(raw, str) and len(raw) < 4096)
    p = json.loads(raw, object_pairs_hook=unique)
    if p == {"decision": "pass"}:
        return None
    require(isinstance(p, dict) and set(p) == FIELDS and p["decision"] == "propose")
    require(
        p["revision"] == rev
        and type(p["measure_index"]) is int
        and all(p[k] == bar[k] for k in ("part", "measure_index"))
    )
    require(
        isinstance(p["evidence"], str)
        and 0 < len(p["evidence"]) <= 200
        and not re.search(r"[:\\/<>\x00-\x1f]", p["evidence"])
    )
    event = next(
        (e for e in bar["events"] if e["event_id"] == p["event_id"] and e["voice"] == p["voice"]),
        None,
    )
    require(event and not bar["complex"], "対象の声部・記号を自動変更できません")
    from . import techniques
    require(not techniques.protected(bar, event), "奏法・弦・フレットを含む対象は元の譜面で確認してください")
    field = {
        "set_alter": "alter",
        "set_duration": "duration",
        "set_pitch": "pitch",
    }.get(p["action"])
    require(field and all(type(p[k]) in (int, str) for k in ("before", "after")))
    before, after = str(p["before"]), str(p["after"])
    require(before == event[field] and after != before)
    if field == "alter":
        require(after in ACC and event["pitch"] != "rest" and before in ACC)
    elif field == "duration":
        require(after in VALUES and (Q(after) * Q(bar["divisions"])).denominator == 1)
    else:
        require(re.fullmatch("[A-G][#b]?[0-8]", after) and event["pitch"] != "rest")
    return p


def apply(root, bars, index, p, *, unmarked=False):
    """Apply exactly one validated delta to a private copy. Never change the original."""
    from . import techniques
    out = copy.deepcopy(root)
    bar = bars[index]
    if bar.get("playing") or techniques.present(root):
        require(inspect(root)[index] == bar, "奏法と対象の版が一致しません")
    if unmarked:
        require(not bar.get("protected_pitch") and inspect(root)[index] == bar,
                "譜表・調弦・奏法や対象の版を確認してください")
    p = proposal(json.dumps(p), p["revision"], bar)
    m = out.findall("part/measure")[index]
    n = int(p["event_id"][1:]) - 1
    note = m.findall("note")[n]
    after = str(p["after"])
    if p["action"] == "set_duration":
        require(
            any(issue.startswith("拍数 ") for issue in bar["issues"]),
            "元の拍数に問題がないため保留します",
        )
        kind, dots = VALUES[after]
        require(note.find("type") is not None and note.find("rest[@measure='yes']") is None)
        note.find("duration").text = str(Q(after) * Q(bar["divisions"]))
        note.find("type").text = kind
        for dot in note.findall("dot"):
            note.remove(dot)
        for _ in range(dots):
            note.insert(list(note).index(note.find("type")) + 1, ET.Element("dot"))
    else:
        target = note.find("pitch")
        if p["action"] == "set_pitch":
            target.find("step").text, target.find("octave").text = after[0], after[-1]
            after = str(("#" in after) - ("b" in after))
        if target.find("alter") is None:
            target.insert(1, ET.Element("alter"))
        target.find("alter").text = after
        # Preserve the original spelling rule for user edits. A verified
        # unmarked pitch can also move to another unaltered staff position.
        if not (p["action"] == "set_pitch" and bar["key"] == "0" and after == "0"
                and (bar["events"][n]["pitch"][:-1] == str(p["after"])[:-1]
                     or (unmarked and bar["events"][n]["alter"] == "0" and not bar["events"][n]["accidental"]))
                and not any(e["pitch"].startswith(str(p["after"])[0]) and e["alter"] != "0"
                            for e in bar["events"])):
            if note.find("accidental") is None:
                pos = list(note).index(note.find("type")) + 1 + len(note.findall("dot"))
                note.insert(pos, ET.Element("accidental"))
            note.find("accidental").text = ACC[after]
    checked = inspect(out)
    require(checked[:index] + checked[index + 1 :] == bars[:index] + bars[index + 1 :])
    require(
        not set(checked[index]["issues"]) - set(bar["issues"]),
        "変更後に構造の問題が増えました",
    )
    return out
