"""A closed vocabulary of additive MusicXML operations. Never import markup from OCR."""

import copy
import re
import unicodedata
from fractions import Fraction
from math import lcm
from xml.etree import ElementTree as ET

from . import music
from .music import require

WORDS = re.compile(
    r"(?:(?:poco(?: a poco)?|molto|meno|più|piu|sempre) )?"
    r"(?:a tempo|tempo (?:i+|primo)|rit(?:ardando)?|rall(?:entando)?|accel(?:erando)?|"
    r"div(?:isi)?|non div|unis(?:ono)?|tutti|solo|arco|pizz|ord|espr|dolce|cantabile|"
    r"con sord|senza sord|sul [gdae]|all sul [gdae]|maestoso|allegro|andante|adagio|"
    r"moderato|l[’']istesso|tenderly|slightly (?:slower|faster)|d\. ?[cs]\.|fine|to coda|"
    r"[a-z]+ waltz|a tempo, stately)\.?",
    re.IGNORECASE,
)
ROLES = ("composer", "arranger", "orchestrator", "lyricist")


def clean(value):
    require(isinstance(value, str) and 0 < len(value) <= 120)
    require(all(c.isprintable() and c not in "<>\\{}" for c in value))
    return " ".join(value.split())


def metadata(root):
    result = {"title": root.findtext("work/work-title") or root.findtext("movement-title", "")}
    for role in ROLES:
        result[role] = root.findtext(f"identification/creator[@type='{role}']", "")
    for credit in root.findall("credit"):
        kind = credit.findtext("credit-type")
        if kind in ("title", "subtitle") or kind in ROLES:
            result[kind] = result.get(kind) or credit.findtext("credit-words", "")
    return {k: v for k, v in result.items() if v}


def add_metadata(root, values):
    out = copy.deepcopy(root)
    old = metadata(out)
    require(set(values) <= {"title", "subtitle", *ROLES} and not set(values) & old.keys())
    for key, text in values.items():
        text = clean(text)
        require(text)
        if key == "title":
            work = out.find("work")
            if work is None:
                work = ET.Element("work")
                out.insert(0, work)
            ET.SubElement(work, "work-title").text = text
        elif key in ROLES:
            ident = out.find("identification")
            if ident is None:
                ident = ET.Element("identification")
                pos = next(
                    i
                    for i, node in enumerate(out)
                    if node.tag not in ("work", "movement-number", "movement-title")
                )
                out.insert(pos, ident)
            creator = ET.Element("creator", type=key)
            creator.text = text
            ident.insert(len(ident.findall("creator")), creator)
    # MuseScore imports credits preferentially. Include the roles in the visible byline.
    if out.find("credit") is None and out.find("part-list") is not None:
        fields = {**old, **values}
        width = float(out.findtext("defaults/page-layout/page-width", "1200"))
        height = float(out.findtext("defaults/page-layout/page-height", "1700"))
        for key, text in (
            ("title", fields.get("title")),
            ("subtitle", fields.get("subtitle")),
            (
                "composer",
                "\n".join(
                    ("" if k == "composer" else k.title() + " — ") + fields[k] for k in ROLES if fields.get(k)
                ),
            ),
        ):
            if not text:
                continue
            credit = ET.Element("credit", page="1")
            ET.SubElement(credit, "credit-type").text = key
            align = "right" if key == "composer" else "center"
            words = ET.SubElement(credit, "credit-words", justify=align, valign="top")
            words.set("default-x", str(width - 80 if align == "right" else width / 2))
            words.set(
                "default-y",
                str(height - {"title": 65, "subtitle": 115, "composer": 155}[key]),
            )
            words.set("font-size", {"title": "20", "subtitle": "14", "composer": "10"}[key])
            words.text = text
            out.insert(list(out).index(out.find("part-list")), credit)
    return out


def repetition_evidence(measure):
    """Cross-check printed totals without silently changing playback."""
    hints, issues = [], []
    for direction in measure.findall("direction"):
        for words in direction.findall("direction-type/words"):
            text = unicodedata.normalize("NFKC", words.text or "").strip().lower()
            if not text or len(text) > 128:
                continue
            total = re.fullmatch(
                r"(?:[×x]\s*([0-9]{1,5})|([0-9]{1,5})\s*(?:times|volte)|"
                r"(?:計|合計|全部で|全)?\s*([0-9]{1,5})\s*回(?:演奏|繰り返し|繰り返す)?)", text
            )
            if total:
                n = int(next(value for value in total.groups() if value))
                if not 2 <= n <= 10000:
                    issues.append("反復回数の範囲を確認")
                    continue
                hints.append({"total": n, "staff": direction.findtext("staff", "1"),
                              "offset": direction.findtext("offset", "0"),
                              "placement": direction.get("placement", "")})
            elif re.search(r"[0-9]+\s*(回|times|volte|more|extra|additional)", text) and re.search(
                r"さらに|追加|あと|もう|more|additional|extra|他に", text
            ):
                issues.append("反復の追加回数か合計回数かを原譜で確認")
    ends = measure.findall("barline/repeat[@direction='backward']")
    if len(ends) > 1:
        issues.append("反復終了の重複を確認")
    for end in ends:
        count = end.get("times")
        if count is not None and (not re.fullmatch("[0-9]{1,5}", count) or not 2 <= int(count) <= 10000):
            issues.append("反復終了の回数を確認")
    if hints:
        counts = {str(hint["total"]) for hint in hints}
        if len(counts) != 1 or len(ends) != 1 or ends[0].get("times") not in counts:
            issues.append("印字した回数と反復終了の位置・合計回数を原譜で確認")
    return hints, list(dict.fromkeys(issues))


def marks(measure):
    result = []
    for d in measure.findall("direction/direction-type/*"):
        if d.tag in ("words", "rehearsal"):
            result.append(f"{d.tag}:{d.text}")
        elif d.tag in ("segno", "coda"):
            result.append(d.tag)
        elif d.tag == "metronome":
            unit = d.findtext("beat-unit", "") + "." * len(d.findall("beat-unit-dot"))
            result.append(f"tempo:{unit}={d.findtext('per-minute', '')}")
    for node in measure.findall("attributes/measure-style/*"):
        if node.tag in {"measure-repeat", "beat-repeat", "slash"}:
            result.append(f"{node.tag}:{node.get('type', '')}:{(node.text or '').strip()}")
    for node in measure.findall("barline/repeat"):
        count = node.get("times")
        result.append("repeat:" + node.get("direction", "") + (":" + count if count else ""))
    for node in measure.findall("barline/ending"):
        result.append("ending:" + node.get("type", "") + ":" + node.get("number", ""))
    for node in measure.iter("sound"):
        for key in ("segno", "coda", "dalsegno", "tocoda", "fine", "dacapo"):
            if key in node.attrib:
                result.append("jump:" + key + ":" + node.get(key))
    for i, note in enumerate(measure.findall("note"), 1):
        for ornament in note.findall("notations/ornaments/*"):
            if ornament.tag == "trill-mark":
                result.append(f"trill:{i}")
            elif ornament.tag == "tremolo" and ornament.get("type") != "stop":
                kind = "pair" if ornament.get("type") == "start" else "tremolo"
                result.append(f"{kind}:{i}:{ornament.text}")
        if note.find("notations/tuplet[@type='start']") is not None:
            actual = note.findtext("time-modification/actual-notes", "")
            normal = note.findtext("time-modification/normal-notes", "")
            result.append(f"tuplet:{i}:{actual}:{normal}")
    return result


def normalize(raw):
    raw = unicodedata.normalize("NFKC", clean(raw))
    kind, _, value = raw.partition(":")
    if kind == "words":
        require(WORDS.fullmatch(value))
    elif kind == "rehearsal":
        require(
            re.fullmatch(
                r"(?:[A-Za-z]{1,3}[0-9]{0,3}|[0-9]{1,4}[A-Za-z]?|[ア-ンあ-ん]|[★☆◆●▲■○△◇□])",
                value,
            )
        )
    else:
        require(
            re.fullmatch(
                r"(?:tempo:(?:quarter|half|eighth)\.?=(?:[2-9]\d|[12]\d\d|300)|"
                r"trill:[1-9]\d{0,2}|(?:pair|tremolo):[1-9]\d{0,2}:[1-4]|"
                r"tuplet:[1-9]\d{0,2}:(?:[2-9]|[1-9]\d{1,2}):[1-9]\d{0,2}|repeat:(?:forward|backward(?::(?:[2-9]|[1-9]\d{1,3}|10000))?)|segno|coda)",
                raw,
            )
        )
    return raw


def child(parent, tag):
    existing = parent.find(tag)
    return existing if existing is not None else ET.SubElement(parent, tag)


def add_direction(measure, kind, value):
    below = kind == "words" and re.search(r"tempo|rit|rall|accel|espr", value, re.IGNORECASE)
    direction = ET.Element("direction", placement="below" if below else "above")
    d = ET.SubElement(direction, "direction-type")
    if kind == "tempo":
        unit, number = value.split("=")
        met = ET.SubElement(d, "metronome")
        ET.SubElement(met, "beat-unit").text = unit.rstrip(".")
        dotted = unit.endswith(".")
        if dotted:
            ET.SubElement(met, "beat-unit-dot")
        ET.SubElement(met, "per-minute").text = number
        bpm = int(number) * music.TYPES[unit.rstrip(".")] * (1.5 if dotted else 1)
        ET.SubElement(direction, "sound", tempo=f"{float(bpm):g}")
    elif kind == "rehearsal":
        ET.SubElement(d, kind, enclosure="rectangle").text = value
    elif kind == "words":
        ET.SubElement(d, kind, {"font-style": "italic"}).text = value
    else:
        ET.SubElement(d, kind)
    measure.insert(list(measure).index(measure.find("note")), direction)


def time_ratio(note, actual, normal):
    mod = ET.Element("time-modification")
    ET.SubElement(mod, "actual-notes").text = str(actual)
    ET.SubElement(mod, "normal-notes").text = str(normal)
    pos = next(
        (
            i
            for i, e in enumerate(note)
            if e.tag in ("stem", "notehead", "staff", "beam", "notations", "lyric")
        ),
        len(note),
    )
    note.insert(pos, mod)


def add_group(measure, bar, start, actual, normal):
    notes = measure.findall("note")[start : start + actual]
    require(len(notes) == actual and len({n.findtext("type") for n in notes}) == 1)
    require(notes[0].findtext("type") in music.TYPES)
    require(not any(n.tag in ("grace", "chord", "backup", "forward", "offset") for n in measure.iter()))
    require(not any(n.find("notations/tuplet") is not None for n in notes))
    require(len({e["voice"] for e in bar["events"]}) == 1)
    factor = 1
    for n in notes:
        if n.find("time-modification") is None:
            factor = lcm(factor, (Fraction(n.findtext("duration")) * normal / actual).denominator)
    if factor != 1:
        require(factor <= 16 and len(measure.findall("attributes")) <= 1)
        div = Fraction(bar["divisions"])
        require(div.denominator == 1 and factor * div <= 16383)
        attributes = measure.find("attributes")
        if attributes is None:
            attributes = ET.Element("attributes")
            measure.insert(list(measure).index(measure.find("note")), attributes)
        divisions = attributes.find("divisions")
        if divisions is None:
            divisions = ET.Element("divisions")
            attributes.insert(0, divisions)
        divisions.text = str(div * factor)
        for duration in measure.findall("note/duration"):
            duration.text = str(Fraction(duration.text) * factor)
        restore = ET.Element("attributes")
        ET.SubElement(restore, "divisions").text = str(div)
        measure.insert(list(measure).index(measure.findall("note")[-1]) + 1, restore)
    for n in notes:
        mod = n.find("time-modification")
        if mod is not None:
            require(
                mod.findtext("actual-notes") == str(actual) and mod.findtext("normal-notes") == str(normal)
            )
        else:
            duration = Fraction(n.findtext("duration")) * normal / actual
            require(duration.denominator == 1, "連符を現在の分解能で表せません")
            n.find("duration").text = str(duration)
            time_ratio(n, actual, normal)
    ET.SubElement(child(notes[0], "notations"), "tuplet", type="start", bracket="yes")
    ET.SubElement(child(notes[-1], "notations"), "tuplet", type="stop")


def insert(measure, bar, raw):
    mark = normalize(raw)
    kind, _, value = mark.partition(":")
    existing = marks(measure)
    require(mark.casefold() not in {m.casefold() for m in existing}, "同じ記号があります")
    if kind in ("tempo", "rehearsal"):
        require(
            not any(m.startswith(kind + ":") for m in existing),
            "既存の記号と競合します",
        )
    notes = measure.findall("note")
    require(notes)
    if kind == "repeat":
        location = "left" if value == "forward" else "right"
        edge = next(
            (e for e in measure.findall("barline") if e.get("location", "right") == location),
            None,
        )
        if edge is None:
            edge = ET.Element("barline", location=location)
            measure.insert(0 if location == "left" else len(measure), edge)
        require(edge.find("repeat") is None and edge.find("ending") is None)
        style = child(edge, "bar-style")
        require(style.text in (None, "regular", "light-light", "light-heavy", "heavy-light"))
        style.text = "heavy-light" if location == "left" else "light-heavy"
        direction, _, count = value.partition(":")
        node = ET.SubElement(edge, "repeat", direction=direction)
        if count:
            node.set("times", count)
    elif kind in ("trill", "tremolo", "pair", "tuplet"):
        start, *args = map(int, value.split(":"))
        require(start <= len(notes))
        if kind == "tuplet":
            add_group(measure, bar, start - 1, *args)
            return
        targets = notes[start - 1 : start + (kind == "pair")]
        if kind == "pair":
            require(
                len(targets) == 2 and targets[0].findtext("duration") == targets[1].findtext("duration"),
                "二音トレモロの音符が不足または音価が不一致",
            )
            require(not any(n.tag in ("chord", "backup", "forward") for n in measure.iter()))
        for j, note in enumerate(targets):
            require(
                note.find("pitch") is not None and note.find("chord") is None and note.find("grace") is None
            )
            ornaments = child(child(note, "notations"), "ornaments")
            require(
                not any(n.tag in ("trill-mark", "tremolo", "wavy-line") for n in ornaments),
                "装飾音・トレモロが重複します",
            )
            if kind == "trill":
                ET.SubElement(ornaments, "trill-mark")
            else:
                role = "single"
                if kind == "pair":
                    role = ("start", "stop")[j]
                    require(note.find("time-modification") is None)
                    typ = note.find("type")
                    require(typ is not None and typ.text in music.TYPES)
                    duration = str(Fraction(music.TYPES[typ.text]) * 2)
                    require(duration in music.VALUES)
                    typ.text = music.VALUES[duration][0]
                    time_ratio(note, 2, 1)
                ET.SubElement(ornaments, "tremolo", type=role).text = str(args[0])
    else:
        add_direction(measure, kind, value)


def apply(root, bars, index, additions):
    require(0 < len(additions) <= 10)
    out = copy.deepcopy(root)
    measure = out.findall("part/measure")[index]
    for raw in additions:
        insert(measure, bars[index], raw)
    checked = music.inspect(out)
    require(checked[:index] + checked[index + 1 :] == bars[:index] + bars[index + 1 :])
    require(
        not set(checked[index]["issues"]) - set(bars[index]["issues"]),
        "記号の追加で拍数・音価が変化します",
    )
    if any(m.startswith("repeat:backward") for m in additions):
        _, conflicts = repetition_evidence(measure)
        require(not conflicts, "印字の回数と反復終了を原譜で確認してください")
    if any(m.startswith("tuplet:") for m in additions):
        require(
            checked[index]["end"] == checked[index]["expected"],
            "連符を含む拍数が一致しません",
        )
    return out


def restore_pair(root, bars, index, pitches):
    """Expand one collapsed whole note only when one of the two heads already matches."""
    out = copy.deepcopy(root)
    expand_pair(out.findall("part/measure")[index], bars[index], pitches)
    checked = music.inspect(out)
    require(not checked[index]["issues"] and checked[index]["end"] == "4")
    require(checked[:index] + checked[index + 1 :] == bars[:index] + bars[index + 1 :])
    return out


def expand_pair(m, bar, pitches):
    require(len(pitches) == 2 and all(re.fullmatch("[A-G]#?[0-8]", p) for p in pitches))
    require(len(bar["events"]) == 1 and bar["events"][0]["pitch"] in pitches)
    require(not bar["complex"] and bar["end"] == bar["expected"] == "4")
    original = m.find("note")
    require(original.findtext("type") == "whole" and original.find("accidental") is None)
    require(all(n.tag in ("pitch", "duration", "voice", "type", "notations") for n in original))
    require(all(n.tag in ("articulations", "tenuto", "accent") for n in original.findall("notations//*")))
    n = list(m).index(original)
    m.remove(original)
    for j, pitch in enumerate(pitches):
        note = ET.Element("note")
        target = ET.SubElement(note, "pitch")
        ET.SubElement(target, "step").text = pitch[0]
        if "#" in pitch:
            ET.SubElement(target, "alter").text = "1"
        ET.SubElement(target, "octave").text = pitch[-1]
        ET.SubElement(note, "duration").text = str(2 * Fraction(bar["divisions"]))
        ET.SubElement(note, "voice").text = bar["events"][0]["voice"]
        ET.SubElement(note, "type").text = "half"
        if "#" in pitch:
            ET.SubElement(note, "accidental").text = "sharp"
        if not j and original.find("notations") is not None:
            note.append(original.find("notations"))
        m.insert(n + j, note)
    insert(m, bar, "pair:1:3")
