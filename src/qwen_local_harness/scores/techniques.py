"""Read musical instructions without rewriting MusicXML or trusting text as instructions."""

import re
import tempfile
from fractions import Fraction
from pathlib import Path
from xml.etree import ElementTree as ET

from . import adapters, music

TAB = "弦・フレット・調弦を確認してください"
HARMONIC = "倍音の種類・基音・触点を確認してください"
UNKNOWN = "未対応の奏法を原譜と確認してください"
LINK = "弦の奏法の両端・音程・弦番号を確認してください"
CHANGED = "MuseScoreで奏法・弦・フレット・調弦が変化または消失しました"
MISMATCH = "開放弦とフレットの実音が記譜音と一致しません"
UNREAD = "奏法をMuseScoreで再照合できません"
_SIMPLE = {"up-bow", "down-bow", "open-string", "stopped", "snap-pizzicato"}
_STYLE = {"default-x", "default-y", "relative-x", "relative-y", "font-family", "font-size",
          "font-style", "font-weight", "color", "placement", "id"}
_OTHER = re.compile(r"partial [2-6]|Pos\. [1-7]|mute (?:straight|cup|harmon|bucket|stop|on|off)|"
                    r"left-pizzicato|slap|pop|ghost|flutter")


def _integer(value, low, high):
    if not re.fullmatch(r"-?[0-9]{1,3}", value or "") or not low <= int(value) <= high:
        raise ValueError
    return int(value)


def _value(node, tag, default=None):
    children = node.findall(tag)
    if not children:
        return default
    if len(children) != 1 or len(children[0]):
        raise ValueError
    return (children[0].text or "").strip()


def _pitch(node, prefix=""):
    step = _value(node, prefix+"step")
    if step not in list("CDEFGAB"):
        raise ValueError
    octave = _integer(_value(node, prefix+"octave"), 0, 9)
    alter = _integer(_value(node, prefix+"alter", "0"), -2, 2)
    return 12*(octave+1) + "C D EF G A B".index(step) + alter


def _tuning(details):
    rows = details.findall("staff-tuning")
    if details.find("capo") is not None or len(rows) > 12:
        raise ValueError
    result = [None]*len(rows)
    for row in rows:
        index = -_integer(row.get("line"), 1, len(rows))
        midi = _pitch(row, "tuning-")
        if result[index] is not None or not 12 <= midi <= 127:
            raise ValueError
        result[index] = midi
    return result


def _instructions(note, position, warn):
    if any(not len(t) or t.attrib.keys() - _STYLE for t in note.findall("notations/technical")):
        warn(UNKNOWN)
    instructions = note.findall("notations/technical/*") + note.findall("notations/slide")
    signs = []
    for elem in instructions:
        tag = elem.tag
        text = (elem.text or "").strip()
        semantic = ({"type", "number", "line-type"} if tag == "slide" else
                    {"type", "number"} if tag in ("hammer-on", "pull-off") else
                    {"substitution"} if tag == "fingering" else set())
        if elem.attrib.keys() - _STYLE - semantic:
            warn(UNKNOWN)
        if tag == "harmonic":
            children = [item.tag for item in elem]
            kind = [v for v in children if v in ("natural", "artificial")]
            role = [v for v in children if v in ("base-pitch", "touching-pitch", "sounding-pitch")]
            if (len(children) != 2 or len(kind) != 1 or role != ["base-pitch"]
                    or "harmonic" in position or text
                    or any(len(child) or child.attrib or (child.text or "").strip() for child in elem)):
                warn(HARMONIC)
            if len(kind) == 1:
                position["harmonic"] = kind[0]
            if len(role) == 1:
                position["role"] = role[0]
        elif len(elem):
            warn(UNKNOWN)
        elif tag in ("string", "fret"):
            try:
                if tag in position:
                    raise ValueError
                position[tag] = _integer(text, 1, 12) if tag == "string" else _integer(text, 0, 36)
            except ValueError:
                warn(TAB)
        elif tag in ("slide", "hammer-on", "pull-off"):
            side = elem.get("type")
            number = elem.get("number", "1")
            if side in ("start", "stop") and re.fullmatch(r"[1-9][0-9]?", number):
                signs.append(f"{tag}:{side}:{number}")
                expected = {"hammer-on": "H", "pull-off": "P"}.get(tag, "") if side == "start" else ""
                if (text and text != expected) or elem.get("line-type", "solid") != "solid":
                    warn(LINK)
                elif text:
                    signs.append("label:" + text)
            else:
                warn(LINK)
        elif tag == "other-technical" and _OTHER.fullmatch(text):
            if text.startswith("partial "):
                if "partial" in position:
                    warn(HARMONIC)
                position["partial"] = int(text[-1])
                position["touch"] = "1/" + text[-1]
            else:
                signs.append(text)
        elif tag == "fingering" and re.fullmatch(r"[0-7]", text):
            if elem.get("substitution", "no") not in ("yes", "no"):
                warn(UNKNOWN)
            signs.append(("substitute:" if elem.get("substitution") == "yes" else "finger:") + text)
        elif tag in _SIMPLE and not text:
            signs.append(tag)
        else:
            warn(UNKNOWN)
    if signs:
        position["signs"] = sorted(signs)
        if (len(signs) != len(set(signs)) or {"open-string", "stopped"}.issubset(signs)
                or sum(x in ("up-bow", "down-bow") for x in signs) > 1
                or sum(x in ("slap", "pop", "ghost", "flutter") or ":start:" in x for x in signs) > 1
                or any(sum(x.startswith(prefix) for x in signs) > 1
                       for prefix in ("Pos. ", "mute ", "finger:", "substitute:"))):
            warn(UNKNOWN)
        for target in (s[-1] for s in signs if s.startswith("substitute:")):
            if not any(s.startswith("finger:") and s[-1] != target for s in signs):
                warn(UNKNOWN)
    if "partial" in position or "harmonic" in position:
        fret = position.get("fret")
        natural = position.get("harmonic") == "natural"
        if ("harmonic" not in position or "partial" not in position or position.get("role") != "base-pitch"
                or (fret is not None and natural != (fret == 0))):
            warn(HARMONIC)


def _links(entries, warn):
    pending = {}
    for entry in entries:
        voice = entry["voice"]
        links = [s.split(":") for s in entry.get("signs", ()) if s.count(":") == 2]
        stops = [(name, no) for name, side, no in links if side == "stop"]
        starts = [(name, no) for name, side, no in links if side == "start"]
        if stops or voice in pending:
            if voice not in pending or stops != [pending[voice][0]]:
                warn(LINK)
            else:
                (name, _), before = pending[voice]
                diff = entry.get("midi", 0) - before.get("midi", 0)
                if ("midi" not in entry or "midi" not in before or not diff or name == "hammer-on" and diff < 0
                        or name == "pull-off" and diff > 0 or before.get("string") != entry.get("string")
                        or Fraction(before["start"])+Fraction(before["duration"]) != Fraction(entry["start"])
                        or before["duration"] == "0" or entry["duration"] == "0"):
                    warn(LINK)
            pending.pop(voice, None)
        if starts:
            if len(starts) != 1:
                warn(LINK)
            pending[voice] = starts[0], entry
    if pending:
        warn(LINK)


def present(tree):
    return any(n.tag in ("technical", "staff-tuning", "slide", "capo")
               or n.tag == "staff-details" and "show-frets" in n.attrib
               or n.tag == "sign" and n.text == "TAB" for n in tree.iter())


def annotate(part, bars):
    """Attach bounded, non-textual evidence to the summary of one part."""
    if not present(part):
        return
    tuning, tab, transpose, staves = [], False, 0, "1"
    numeric = True
    outside = any(n.tag != "measure" and present(n) for n in part)
    for measure, bar in zip(part.findall("measure"), bars, strict=True):
        entries, warnings = [], []
        def warn(message):
            if message not in warnings:
                warnings.append(message)

        for attr in measure.findall("attributes"):
            staves = attr.findtext("staves", staves)
            tab = attr.findtext("clef/sign", "TAB" if tab else "") == "TAB"
            if attr.find("transpose") is not None:
                try:
                    tr = attr.find("transpose")
                    if len(attr.findall("transpose")) != 1 or tr.find("double") is not None:
                        raise ValueError
                    transpose = (_integer(_value(tr, "chromatic"), -48, 48)
                                 + 12*_integer(_value(tr, "octave-change", "0"), -4, 4))
                except ValueError:
                    transpose = None
            for details in attr.findall("staff-details"):
                if "show-frets" in details.attrib:
                    numeric = details.get("show-frets") == "numbers"
                if any(details.find(tag) is not None for tag in ("staff-tuning", "staff-lines", "capo")):
                    try:
                        if len(attr.findall("staff-details")) != 1 or details.get("number", "1") != "1":
                            raise ValueError
                        tuning = _tuning(details)
                        if tab and details.findtext("staff-lines", str(len(tuning))) != str(len(tuning)):
                            raise ValueError
                    except ValueError:
                        tuning = None
        symbols = [el for el in measure.iter() if el.tag in ("technical", "slide")]
        if not (tab or tuning or tuning is None or symbols or outside or not numeric):
            continue
        if outside or len(symbols) != len(measure.findall("note/notations/technical")) + len(measure.findall("note/notations/slide")):
            warn(UNKNOWN)
        header = measure.findall("attributes")
        first = next((i for i, element in enumerate(measure) if element.tag == "note"), len(measure))
        if (not numeric or tuning is None or tab and not tuning or staves != "1" or transpose is None
                or any(len(a.findall("clef")) > 1 for a in header)
                or any(t.tag == "attributes" for t in measure[first:])):
            warn(TAB)
        occupied = {}
        for event, note in zip(bar["events"], measure.findall("note"), strict=True):
            entry = {"voice": event["voice"], "staff": event["staff"], "start": event["start"],
                     "duration": event["duration"], "pitch": event["pitch"]}
            entries.append(entry)
            _instructions(note, entry, warn)
            if event["pitch"] == "rest":
                if note.find("notations/technical") is not None:
                    warn(UNKNOWN)
                continue
            try:
                entry["midi"] = _pitch(note.find("pitch")) + transpose
            except (ValueError, TypeError, AttributeError):
                warn(UNKNOWN)
            string = entry.get("string")
            fret = entry.get("fret")
            if tuning or tab or fret is not None:
                if (not tuning or not string or string > len(tuning) or fret is None
                        or event["staff"] != "1"):
                    warn(TAB)
                elif tuning[string-1] + fret != entry.get("midi"):
                    warn(MISMATCH)
                elif "open-string" in entry.get("signs", ()) and fret:
                    warn(TAB)
                if string:
                    start = Fraction(event["start"])
                    occupied.setdefault(string, []).append((start, start+Fraction(event["duration"])))
        for spans in occupied.values():
            spans.sort()
            if any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
                warn("同じ弦の発音が重なっています")
        _links(entries, warn)
        bar["playing"] = {"tuning": tuning, "tab": tab, "entries": entries, "warnings": warnings}
        bar["issues"].extend(warnings)
        bar["protected_pitch"] = True


def hold(bar):
    playing = bar.get("playing")
    if playing and playing["warnings"]:
        return playing["warnings"][0]


def protected(bar, event):
    """Even a manually selected pitch must not detach a fingering from its note."""
    playing = bar.get("playing")
    if not playing:
        return False
    row = playing["entries"][int(event["event_id"][1:])-1]
    return bool(playing["tuning"] or playing["tab"] or playing["warnings"]
                or {"string", "fret", "harmonic", "partial", "signs"}.intersection(row))


def differences(reference, returned):
    """Compare by part order, measure order, voice, onset and note order."""
    if len(reference) != len(returned):
        return {i: UNREAD for i, b in enumerate(reference) if b.get("playing")}
    result = {}
    for i, (a, b) in enumerate(zip(reference, returned)):
        if not (a.get("playing") or b.get("playing")):
            continue
        if a["measure_index"] != b["measure_index"] or a.get("playing") != b.get("playing"):
            result[i] = CHANGED
        elif a["playing"]["warnings"]:
            result[i] = a["playing"]["warnings"][0]
    return result


def guard(reference, revised):
    """The existing pitch/mark editors cannot rewrite technical positions."""
    music.require(len(reference) == len(revised) and all(
        a.get("playing") == b.get("playing") for a, b in zip(reference, revised)
    ), "奏法・調弦・音符の対応が変わるため保留します")


def readback(folder, bars, choices, check):
    """Reopen native notation in a private directory only for technical scores."""
    affected = {i: UNREAD for i, b in enumerate(bars) if b.get("playing")}
    if not affected:
        return {}
    try:
        with tempfile.TemporaryDirectory(dir=adapters.safe(folder)) as name:
            path = Path(name)/"technical.musicxml"
            native = adapters.safe(folder/"score.mscz")
            music.require(native.is_file())
            exe = adapters.executable("musescore", choices)
            music.require(adapters.run([exe, "-o", path, native], path.parent, check, 1800) == 0)
            returned = music.inspect(music.parse(music.read_score(adapters.safe(path))))
            return differences(bars, returned)
    except (ValueError, OSError, ET.ParseError, ArithmeticError, TypeError, KeyError):
        check()
        return affected


def holds(folder, bars, choices, check):
    """Keep internal contradictions visible even when Studio cannot reopen a legacy job."""
    findings = readback(folder, bars, choices, check)
    for i, bar in enumerate(bars):
        if reason := hold(bar):
            findings[i] = reason
    return [{"index": i, "technical": True, "deferred": True, "reason": reason}
            for i, reason in findings.items()]
