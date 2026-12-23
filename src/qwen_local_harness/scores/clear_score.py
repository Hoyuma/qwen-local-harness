"""Combine the direct reading of scanned pages with the Audiveris score.

Both read the same picture independently. Where they agree on every onset and
pitch, the Audiveris bar is kept with its dynamics and articulation. Elsewhere
the reading whose values fill the bar is used. A bar that neither can confirm
is kept and named with its reason. Nothing here accepts a result for the user.
"""

import copy
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction as Q
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image

from . import adapters
from .music import MAX_BARS, Problem, require

DIVISIONS = 840
SEMITONES = dict(C=0, D=2, E=4, F=5, G=7, A=9, B=11)
VALUES = {
    Q(4): ("whole", 0),
    Q(6): ("whole", 1),
    Q(3): ("half", 1),
    Q(2): ("half", 0),
    Q(3, 2): ("quarter", 1),
    Q(1): ("quarter", 0),
    Q(3, 4): ("eighth", 1),
    Q(1, 2): ("eighth", 0),
    Q(3, 8): ("16th", 1),
    Q(1, 4): ("16th", 0),
    Q(3, 16): ("32nd", 1),
    Q(1, 8): ("32nd", 0),
    Q(1, 16): ("64th", 0),
}
SIGNS = {1: "sharp", 0: "natural", -1: "flat"}
CLEFS = dict(G=("G", "2"), F=("F", "4"), C=("C", "3"))
METRES = {
    Q(4): ("4", "4"),
    Q(3): ("3", "4"),
    Q(2): ("2", "4"),
    Q(6): ("3", "2"),
    Q(5): ("5", "4"),
    Q(9, 2): ("9", "8"),
    Q(3, 2): ("3", "8"),
}
UNSURE = {
    "sum": "拍数が合いません。音符と休符を原譜で確認してください",
    "empty": "音符・休符を読み取れません。原譜で確認してください",
    "multi": "長休符の小節数を確認してください",
    "tuplet": "連符の音数と範囲を確認してください",
    "triplet": "三連符の範囲を確認してください",
    "plain": "音価を推定しました。付点・旗・休符を確認してください",
    "staff": "この段の音部記号または調号がほかの段と異なります。原譜で確認してください",
    "clef": "音部記号を読み取れません。原譜の音の高さと照合してください",
    "height": "音の高さが線と間の中間です。原譜で確認してください",
}
MISMATCH = "2通りの読み取りで音が異なります。原譜で確認してください"
METRE = "拍子記号を確認できません。原譜の拍子と照合してください"
KEY = "前のページと調号が異なります。原譜で確認してください"
REPEAT = "反復記号があります。開始・終了と回数を原譜で確認してください"
COPIED = "小節反復の元になる小節が確認待ちです"
TIE = "タイの有無が2通りの読み取りで異なります。原譜で確認してください"
CLEF = "前のページと音部記号が異なります。原譜で確認してください"
MISSING = "照合相手にある小節が抜けている可能性があります。前後の小節数を原譜で確認してください"
LOST = "重なる声部をすべて書き出せません。原譜で確認してください"
NAVIGATION = "原譜の反復と移動標識を確認してください"


def scanned(pages):
    return bool(pages) and all(p.get("scanned") for p in pages)


def read_pages(images, folder, check):
    """One bounded process per page. A page that fails only loses this second reading."""
    script = Path(__file__).with_name("clear_scan.py")

    def one(item):
        i, image = item
        work = adapters.safe(folder / f"page{i}")
        work.mkdir()
        try:
            code = adapters.run(
                [sys.executable, "-I", str(script), str(image), str(work / "bars.json")], work, check, 240
            )
            if code:
                return None
            return json.loads((work / "bars.json").read_bytes())
        except (Problem, OSError, ValueError):
            check()
            return None

    with ThreadPoolExecutor(4) as pool:
        return list(pool.map(one, enumerate(images)))


def flatten(readings):
    """All bars in order with their page. Repeat signs that open a page look back across it."""
    rows = []
    for page, data in enumerate(readings, 1):
        for bar in data["bars"]:
            row = dict(
                bar,
                page=page,
                clef=bar.get("clef") or data["clef"],
                key=bar["key"] if bar.get("key") is not None else data["key"],
                metre=Q(bar["metre"]),
                engraved=bool(data.get("engraved")),
            )
            row["events"] = [
                dict(e, at=Q(e["at"]), length=Q(e["length"]), base=Q(e["base"]), id=(page, e["id"]))
                for e in bar["events"]
            ]
            rows.append(row)
    for i, row in enumerate(rows):
        if row["rep"]:
            source = rows[i - row["rep"]] if i >= row["rep"] else None
            row["copied"] = source.get("copied", i - row["rep"]) if source else None
            row["ok"] = bool(source and source["ok"] and source["metre"] == row["metre"])
            row["events"] = copy.deepcopy(source["events"]) if source else []
            if source and (source["how"] == "rest" or source["rests"]):
                row["how"] = "rest"
            for e in row["events"]:
                e.pop("marks", None)
                e["id"] = None  # a slur belongs to the written bar only
                for n in e["notes"]:
                    n["tie"] = n["tied"] = False
    return rows


def handwritten(readings):
    """A copyist's signs are far from every engraved reference drawing."""
    styles = sorted(r["style"] for r in readings if r and r.get("style") is not None)
    return bool(styles) and styles[len(styles) // 2] >= 0.48


def readable(readings):
    return bool(readings) and all(readings) and usable(flatten(readings), readings)


def confirmed(readings, root):
    """Indices of recognized bars that the independent reading repeats exactly."""
    if not readings or not all(readings) or len(root.findall("part")) != 1:
        return set()
    if any((s.text or "1") != "1" for s in root.iter("staves")):
        return set()
    rows = [r for r in flatten(readings) if not (r["rests"] and r["part"])]
    try:
        other, measures = outline(root), list(root.find("part"))
    except (ValueError, TypeError, ArithmeticError, KeyError):
        return set()
    found = set()
    for i, j in align(rows, other).items():
        row = rows[i]
        sounds, metre, full, _ = other[j]
        if (
            row["ok"]
            and row["events"]
            and not row["rests"]
            and full
            and metre == row["metre"]
            and signature(row) == sounds
            and not row["lines"]
            and ties(row["events"]) == written_ties(measures[j])
        ):
            found.add(j)
    return found


def usable(rows, readings):
    """Refuse pages this reader was not made for rather than guessing."""
    known = [r for r in readings if r]
    if not rows or len(known) != len(readings) or len(rows) < 4:
        return False
    # In print a doubtful bar is known to be doubtful: the rest is still worth more than nothing.
    least = 0.15 if all(r.get("engraved") for r in readings) else 0.55
    return sum(r["ok"] for r in rows) >= least * len(rows)


def pitches(event):
    return tuple(sorted(12 * n["octave"] + SEMITONES[n["step"]] + n["alter"] for n in event["notes"]))


def signature(row):
    """Onset and pitch of everything in one bar; a full rest has one empty chord."""
    if row["rests"] or row["how"] == "rest":
        return {(Q(0), ())}
    heard = {}
    for e in row["events"]:
        heard.setdefault(e["at"], set()).update(pitches(e))
    return {(t, tuple(sorted(p))) for t, p in heard.items()}


def outline(root):
    """The same view of a MusicXML part, with the metre and whether each bar is full."""
    result, divisions, metre = [], 1, Q(4)
    for measure in root.find("part"):
        now = last = end = Q(0)
        heard = {}
        for item in measure:
            if item.tag == "attributes":
                divisions = int(item.findtext("divisions", str(divisions))) or 1
                time = item.find("time")
                if time is not None and (time.findtext("beats") or "").isdigit():
                    metre = Q(int(time.findtext("beats")) * 4, int(time.findtext("beat-type")))
            elif item.tag in ("backup", "forward"):
                now += Q(int(item.findtext("duration")), divisions) * (-1 if item.tag == "backup" else 1)
            elif item.tag == "note" and item.find("grace") is None:
                length = Q(int(item.findtext("duration", "0")), divisions)
                if item.find("chord") is None:
                    last, now = now, now + length
                sound = heard.setdefault(last, set())
                if item.find("pitch") is not None:
                    alter = int(float(item.findtext("pitch/alter", "0")))
                    sound.add(
                        12 * int(item.findtext("pitch/octave"))
                        + SEMITONES[item.findtext("pitch/step")]
                        + alter
                    )
            end = max(end, now)
        result.append(({(t, tuple(sorted(p))) for t, p in heard.items()}, metre, end == metre, divisions))
    return result


def similar(row, sounds):
    """Half of the pitches recur, whatever their onset: one of the two misread a sign."""
    mine = [p for _, p in signature(row) if p]
    theirs = [p for _, p in sounds if p]
    shared = sum(min(mine.count(p), theirs.count(p)) for p in set(mine))
    return bool(mine) and shared >= 0.5 * len(mine)


def align(rows, other):
    """Order-preserving pairs of bars that share the most sounds."""
    a = [signature(r) for r in rows]
    n, m = len(a), len(other)
    band = abs(n - m) + 60
    gain = [dict() for _ in range(n + 1)]

    def score(i, j):
        same = len(a[i] & other[j][0])
        return 3 * same / max(len(a[i]), len(other[j][0]), 1) + 0.01

    at = lambda i, j: gain[i].get(j, -1e9 if i < n and j < m and abs(i - j) > band else 0)  # noqa: E731
    for i in range(n - 1, -1, -1):
        for j in range(min(m, i + band) - 1, max(-1, i - band - 1), -1):
            gain[i][j] = max(at(i + 1, j), at(i, j + 1), at(i + 1, j + 1) + score(i, j))
    i = j = 0
    pairs = {}
    while i < n and j < m and j in gain[i]:
        if gain[i][j] == at(i + 1, j + 1) + score(i, j):
            pairs[i] = j
            i, j = i + 1, j + 1
        elif gain[i][j] == at(i + 1, j):
            i += 1
        else:
            j += 1
    return pairs


def leaf(parent, tag, text=None, **attributes):
    node = ET.SubElement(parent, tag, attributes)
    if text is not None:
        node.text = str(text)
    return node


def spelling(event, metre, count):
    """Printed type, dots and ratio for one sounding length."""
    length = event["length"]
    if length in VALUES:
        kind, dots = VALUES[length]
        if event.get("pair"):
            return "whole", 0, (2, 1)  # half of a two-note tremolo
        return kind, dots, None
    if length * Q(3, 2) in VALUES:
        kind, dots = VALUES[length * Q(3, 2)]
        return kind, dots, (3, 2)
    base = event["base"] if event["base"] in VALUES else Q(1, 4)
    normal = metre / base
    if (
        normal.denominator == 1
        and count
        and length * count == metre
        and 3 * normal < 4 * count < 8 * normal  # any other ratio is a misread value, and breaks the engraver
        and (length * DIVISIONS).denominator == 1
    ):
        return VALUES[base][0], 0, (count, int(normal))
    return None


class Writer:
    def notes(self, measure, row):
        """Write one voice, moving events that overlap it to a second voice."""
        first, second, end = [], [], Q(0)
        for e in sorted(row["events"], key=lambda e: (e["at"], e["length"])):
            if e["at"] >= end:
                first.append(e)
                end = e["at"] + e["length"]
            else:
                second.append(e)
        count = len(first)
        spelled = {id(e): spelling(e, row["metre"], count) for e in first + second}
        require(all(spelled.values()), "音価を表記できません")
        self.voice(measure, first, "1", spelled, row)
        voice, waiting, total = 2, [e for e in second if e["notes"]], sum((e["length"] for e in first), Q(0))
        while waiting and voice <= 4:
            used, rest, end = [], [], Q(0)
            for e in waiting:
                if e["at"] >= end:
                    used.append(e)
                    end = e["at"] + e["length"]
                else:
                    rest.append(e)
            leaf(leaf(measure, "backup"), "duration", int(total * DIVISIONS))
            self.voice(measure, used, str(voice), spelled, row)
            total, waiting, voice = end, rest, voice + 1
        return not waiting

    def whole_tuplets(self, events, spelled):
        """Every tuplet runs without a gap and ends on a plain beat. A torn one breaks the engraver."""
        group, start, end = 0, Q(0), Q(0)
        for e in events:
            ratio = spelled[id(e)][2]
            inside = bool(ratio) and ratio != (2, 1)
            if group and (not inside or e["at"] != end):
                return False
            if inside:
                start = start if group else e["at"]
                group, end = group + 1, e["at"] + e["length"]
                if group == ratio[0]:
                    size = (end - start).denominator
                    if size & (size - 1):
                        return False
                    group = 0
        size = (end - start).denominator
        return not group or not size & (size - 1)

    def voice(self, measure, events, voice, spelled, row):
        require(self.whole_tuplets(events, spelled), "連符が途中で切れています")
        now, group = Q(0), 0
        for k, e in enumerate(events):
            if e["at"] > now:
                leaf(leaf(measure, "forward"), "duration", int((e["at"] - now) * DIVISIONS))
            now = e["at"] + e["length"]
            kind, dots, ratio = spelled[id(e)]
            bracket = []
            if ratio and ratio != (2, 1):
                size = ratio[0]
                if group == 0:
                    bracket.append("start")
                group += 1
                if group == size or k + 1 == len(events):
                    bracket.append("stop")
                    group = 0
            else:
                group = 0
            pair = None
            if ratio == (2, 1):
                pair = "start" if e["at"] == 0 else "stop"
            heads = e["notes"] or [None]
            for i, n in enumerate(heads):
                note = leaf(measure, "note")
                if i:
                    leaf(note, "chord")
                if n is None:
                    leaf(note, "rest")
                else:
                    pitch = leaf(note, "pitch")
                    leaf(pitch, "step", n["step"])
                    if n["alter"]:
                        leaf(pitch, "alter", n["alter"])
                    leaf(pitch, "octave", n["octave"])
                leaf(note, "duration", int(e["length"] * DIVISIONS))
                for flag, name in (("tied", "stop"), ("tie", "start")):
                    if n and n[flag]:
                        leaf(note, "tie", type=name)
                leaf(note, "voice", voice)
                leaf(note, "type", kind)
                for _ in range(dots):
                    leaf(note, "dot")
                if n and n["sign"]:
                    leaf(note, "accidental", SIGNS[n["alter"]])
                if ratio:
                    change = leaf(note, "time-modification")
                    leaf(change, "actual-notes", ratio[0])
                    leaf(change, "normal-notes", ratio[1])
                notations = ET.Element("notations")
                for flag, name in (("tied", "stop"), ("tie", "start")):
                    if n and n[flag]:
                        leaf(notations, "tied", type=name)
                if i == 0:
                    for name in bracket:
                        leaf(notations, "tuplet", type=name, number="1")
                    if n and (pair or e.get("tremolo")):
                        leaf(
                            leaf(notations, "ornaments"),
                            "tremolo",
                            3 if pair else e["tremolo"],
                            type=pair or "single",
                        )
                    if n and e.get("marks"):
                        signs = leaf(notations, "articulations")
                        for mark in sorted(set(e["marks"])):
                            leaf(signs, mark)
                if len(notations):
                    note.append(notations)


def fits(row):
    """One unbroken line of values fills the bar and nothing sounds past its end."""
    now = Q(0)
    for e in sorted(row["events"], key=lambda e: (e["at"], e["length"])):
        if e["at"] == now:
            now += e["length"]
        elif e["at"] > now:
            return False
        if e["at"] + e["length"] > row["metre"]:
            return False
    return now == row["metre"]


def squeeze(row):
    """Keep every pitch of a bar whose values do not fit, so that it can be corrected by hand.

    The longest values are halved until the bar fits and a rest fills the remainder.
    """
    events = [dict(e) for e in sorted(row["events"], key=lambda e: (e["at"], -len(e["notes"])))]
    merged = []
    for e in events:
        if merged and merged[-1]["at"] == e["at"]:
            merged[-1]["notes"] = merged[-1]["notes"] + e["notes"]
        else:
            merged.append(e)
    least = Q(1, 4) if len(merged) <= 4 * row["metre"] else Q(1, 16)
    plain = [v for v in (Q(4, 2**k) for k in range(7)) if v >= least]
    for e in merged:
        e["length"] = max((v for v in plain if v <= e["length"]), default=least)
        e["base"], e["dot"], e["open"], e["tremolo"] = e["length"], False, False, 0
    while sum(e["length"] for e in merged) > row["metre"]:
        longest = max(merged, key=lambda e: e["length"])
        if longest["length"] <= least:
            merged.remove(next((e for e in merged if not e["notes"]), merged[-1]))
        else:
            longest["length"] /= 2
            longest["base"] = longest["length"]
    now = Q(0)
    for e in merged:
        e["at"] = now
        now += e["length"]
    for v in plain:
        while now + v <= row["metre"]:
            merged.append(dict(id=None, at=now, length=v, base=v, dot=False, notes=[]))
            now += v
    return dict(row, events=merged)


def tied_ends(rows):
    """Keep a tie only when both of its ends survive in neighbouring events."""
    events = [e for r in rows for e in r["events"]]
    for a, b in zip([None, *events], [*events, None]):
        for n in a["notes"] if a else ():
            n["tie"] = (
                n["tie"]
                and bool(b)
                and any(
                    m["tied"] and (m["step"], m["octave"], m["alter"]) == (n["step"], n["octave"], n["alter"])
                    for m in b["notes"]
                )
            )
        for n in b["notes"] if b else ():
            n["tied"] = (
                n["tied"]
                and bool(a)
                and any(
                    m["tie"] and (m["step"], m["octave"], m["alter"]) == (n["step"], n["octave"], n["alter"])
                    for m in a["notes"]
                )
            )


def combine(readings, audiveris):
    """Return the score, page boxes, long rests, confirmed bars and doubts, or None."""
    if not all(readings):
        return None
    rows = flatten(readings)
    if not usable(rows, readings) or len(rows) > MAX_BARS:
        return None
    other, pairs, source = [], {}, []
    if audiveris is not None:
        if len(audiveris.findall("part")) != 1 or any(
            (s.text or "1") != "1" for s in audiveris.iter("staves")
        ):
            return None
        try:
            other, source = outline(audiveris), list(audiveris.find("part"))
        except (ValueError, TypeError, ArithmeticError, KeyError):
            other = []
        pairs = align(rows, other) if other else {}
    gaps = missing(rows, other, pairs)
    for row in rows:
        if row["events"] and row["how"] not in ("rest", "multi") and not fits(row):
            row["events"], row["ok"], row["how"] = squeeze(row)["events"], False, "sum"
        pair = [e for e in row["events"] if e.get("open") and not e.get("stem") and e["length"] == 2]
        if len(pair) == len(row["events"]) == 2 and row["metre"] == 4:
            for e in pair:
                e["pair"] = True
    tied_ends(rows)
    writer = Writer()
    root = ET.Element("score-partwise", version="4.0")
    listed = leaf(leaf(root, "part-list"), "score-part", id="P1")
    leaf(listed, "part-name", "")
    part = leaf(root, "part", id="P1")
    coords, places, rests, checked, holds = [], [], {}, [], []
    clef = key = metre = written = None
    guessed = False
    number = 1
    previous = None
    doubtful, placed, taken = set(), {}, set()
    printed = [m.find("attributes/time") for m in source]
    for i, row in enumerate(rows):
        if row["rests"] and row["part"]:
            continue
        index = len(coords)
        measure = leaf(part, "measure", number=str(number))
        number += row["rests"] or 1
        if previous and (row["page"], row["staff"]) != (previous["page"], previous["staff"]):
            leaf(measure, "print", **{"new-page" if row["page"] != previous["page"] else "new-system": "yes"})
        previous = row
        attributes = leaf(measure, "attributes")
        leaf(attributes, "divisions", DIVISIONS)
        j = pairs.get(i)
        beside = j is not None and (pairs.get(i - 1) == j - 1 or pairs.get(i + 1) == j + 1)
        why = []
        if row["key"] != key:
            if key is not None:
                why.append(KEY)
            key = row["key"]
            leaf(leaf(attributes, "key"), "fifths", key)
        seen = printed[j] if j is not None and other[j][1] == row["metre"] else None
        if seen is not None and (seen.findtext("beats"), seen.findtext("beat-type")) == written:
            seen = None
        if (
            row["metre"] != metre
            or row.get("digits")
            and tuple(map(str, row["digits"])) != written
            or seen is not None
        ):
            if seen is None and row["metre"] != metre and j is not None and other[j][1] == row["metre"]:
                seen = next((printed[k] for k in range(j, -1, -1) if printed[k] is not None), None)
            # Print announces every new metre. One that only the note values suggest settles nothing.
            guessed = (
                metre is not None
                and row["engraved"]
                and not row.get("digits")
                and seen is None
                and not lasting(rows, i)
            )
            changed, metre = row["metre"] != metre, row["metre"]
            if row.get("digits"):
                written = tuple(map(str, row["digits"]))
            elif seen is not None:
                written = seen.findtext("beats"), seen.findtext("beat-type")
                if not changed:
                    why.append(METRE)
            else:
                written = METRES[metre]
                why.append(METRE)
            time = leaf(attributes, "time")
            leaf(time, "beats", written[0])
            leaf(time, "beat-type", written[1])
        if row["clef"] != clef:
            if clef is not None:
                why.append(CLEF)
            clef = row["clef"]
            mark = leaf(attributes, "clef")
            leaf(mark, "sign", CLEFS[clef][0])
            leaf(mark, "line", CLEFS[clef][1])
        agreed = (
            j is not None
            and row["events"]
            and not row["rep"]
            and other[j][1] == metre
            and other[j][2]
            and signature(row) == other[j][0]
        )
        # Two independent readings of every onset and pitch settle a doubt that only one of them had.
        if not row["ok"] and not row["rep"] and not agreed:
            why.append(UNSURE.get(row.get("why") or row["how"], UNSURE["plain"]))
        exact = agreed
        if guessed and not exact and not row["rep"]:
            why.append(METRE)
        full = (
            j is not None
            and not row["rep"]
            and not row["rests"]
            and other[j][1] == metre
            and other[j][2]
            and other[j][0]
        )
        if full and not agreed and not row["ok"] and row["how"] != "rest" and not row.get("why"):
            # The doubtful reading gives way to one that fills the bar. It still has to be checked.
            agreed = True
        elif full and not agreed and (beside or similar(row, other[j][0])):
            why.append(MISMATCH)
        elif beside and printed[j] is not None and other[j][1] != metre and not row.get("digits"):
            why.append(METRE)
        if row["rests"] and j is not None and other[j][2] and sum(bool(p) for _, p in other[j][0]) > 1:
            why.append(MISMATCH)
        if i in gaps:
            why.append(MISSING)
        if exact and ties(row["events"]) != written_ties(source[j]):
            why.append(TIE)
        origin = placed.get(row["copied"]) if row["rep"] else None
        if origin is not None:
            # A repeat sign repeats what was written, whichever reading it came from.
            attributes.find("divisions").text = part[origin].findtext("attributes/divisions")
            for item in part[origin]:
                if item.tag in ("note", "backup", "forward"):
                    measure.append(unlinked(copy.deepcopy(item)))
        elif not agreed and (row["rests"] or row["how"] == "rest" or not row["events"]):
            note = leaf(measure, "note")
            leaf(note, "rest", measure="yes")
            leaf(note, "duration", int(metre * DIVISIONS))
            leaf(note, "voice", "1")
            if row["rests"] > 1:
                leaf(leaf(attributes, "measure-style"), "multiple-rest", row["rests"])
                rests[str(index)] = row["rests"]
        elif agreed:
            attributes.find("divisions").text = str(other[j][3])
            for item in source[j]:
                if item.tag == "attributes":
                    # Only the note values follow Audiveris; the staff was read above.
                    continue
                if item.tag not in ("print", "barline"):
                    measure.append(copy.deepcopy(item))
            taken.add(j)
            names = {}
            for voice in measure.iter("voice"):
                voice.text = names.setdefault(voice.text, str(len(names) + 1))
        else:
            try:
                draft = ET.Element("measure")
                if not writer.notes(draft, row):
                    why.append(LOST)
                measure.extend(list(draft))
            except Problem:
                # Plain values keep the pitches where the measured ones cannot be written.
                try:
                    draft = ET.Element("measure")
                    if not writer.notes(draft, squeeze(row)):
                        why.append(LOST)
                    why.append(UNSURE["sum"])
                except Problem:
                    draft = None
                measure.extend(list(draft) if draft is not None else [])
            if measure.find("note") is None:
                note = leaf(measure, "note")
                leaf(note, "rest", measure="yes")
                leaf(note, "duration", int(metre * DIVISIONS))
                leaf(note, "voice", "1")
                why.append(UNSURE["empty"])
        if measure.find("backup") is not None or measure.find("forward") is not None:
            tidy_voices(measure, metre)
        for side in row["lines"]:
            why.append(REPEAT)
            if j is None or source[j].find(f".//repeat[@direction='{side}']") is None:
                line = ET.Element("barline", location="left" if side == "forward" else "right")
                leaf(line, "repeat", direction=side)
                put_line(measure, line)
        if j is not None:
            for line in source[j].findall("barline"):
                if line.find("repeat") is not None or line.find("ending") is not None:
                    put_line(measure, copy.deepcopy(line))
        placed[i] = index
        coords.append({"page": row["page"], "box": row["box"]})
        places.append(positions(row, measure))
        if row["rep"] and (row["copied"] is None or row["copied"] in doubtful or not row["ok"]):
            why.append(COPIED)
        if why:
            doubtful.add(i)
            holds.extend({"index": index, "reason": text, "reading": True} for text in dict.fromkeys(why))
        else:
            checked.append(index + 1)
    join_ties(part)
    where = {
        e["id"]: (placed[i], e["at"])
        for i, row in enumerate(rows)
        if i in placed
        for e in row["events"]
        if e["id"]
    }
    links = {
        (where[(page, a)], where[(page, b)])
        for page, data in enumerate(readings, 1)
        for a, b in data["slurs"]
        if (page, a) in where and (page, b) in where
    }
    index_of = {pairs[i]: k for i, k in placed.items() if pairs.get(i) in taken}
    links |= {
        ((index_of[a], t), (index_of[b], u))
        for (a, t), (b, u) in slur_ends(source)
        if a in index_of and b in index_of
    }
    connect_slurs(part, links)
    mark_repeats(part, rows, placed)
    return {
        "root": root,
        "coords": coords,
        "places": places,
        "rests": rests,
        "checked": checked,
        "holds": holds,
        "pairs": {pairs[i]: k for i, k in placed.items() if i in pairs},
    }


def lasting(rows, i):
    """A metre that many bars fill by themselves: its sign was overlooked, not its values misread."""
    run = []
    for row in rows[i:]:
        if row["metre"] != rows[i]["metre"]:
            break
        run.append(row)
    sounding = [r for r in run if r["events"] and not r["rep"]]
    return len(sounding) >= 24 and sum(r["ok"] for r in sounding) >= 0.3 * len(sounding)


def missing(rows, other, pairs):
    """Bars beside a full, sounding bar of the other reading that nothing here corresponds to."""
    if not pairs:
        return set()
    used, found = set(pairs.values()), set()
    back = sorted((j, i) for i, j in pairs.items())
    for j, (sounds, _, full, _) in enumerate(other):
        if j in used or not full or sum(bool(p) for _, p in sounds) < 2:
            continue
        before = max((i for k, i in back if k < j), default=None)
        after = min((i for k, i in back if k > j), default=None)
        between = (after if after is not None else len(rows)) - (before if before is not None else -1) - 1
        if between <= 0:
            found |= {i for i in (before, after) if i is not None}
    return found


def tidy_voices(measure, metre):
    """The first voice fills the bar. Shorter ones follow, with rests in their gaps."""
    divisions = int(measure.findtext("attributes/divisions"))
    now, lanes, waiting = Q(0), {}, []
    for item in list(measure):
        if item.tag in ("backup", "forward"):
            now += Q(int(item.findtext("duration")), divisions) * (-1 if item.tag == "backup" else 1)
        elif item.tag == "note":
            lane = lanes.setdefault(item.findtext("voice", "1"), [])
            chord, grace = item.find("chord") is not None, item.find("grace") is not None
            if chord and lane:
                lane[-1][2].append(item)
            else:
                length = Q(0) if grace else Q(int(item.findtext("duration")), divisions)
                lane.append([now, length, [*waiting, item]])
                waiting = []
                now += length
        elif item.tag == "direction":
            waiting.append(item)
        else:
            continue
        measure.remove(item)
    head = len(measure) - len(measure.findall("barline[@location='right']"))

    def filled(lane):
        return sum((length for _, length, _ in lane), Q(0)) == metre

    out = []
    order = sorted(lanes, key=lambda name: (not filled(lanes[name]), int(name) if name.isdigit() else 99))
    for number, name in enumerate(order, 1):
        now, items = Q(0), []
        for onset, length, notes in [*lanes[name], [metre, Q(0), []]]:
            while now < onset:
                value = next(
                    (v for v in sorted(VALUES, reverse=True) if v <= onset - now and VALUES[v][1] == 0), None
                )
                if value is None or (value * divisions).denominator != 1:
                    break
                rest = ET.Element("note")
                leaf(rest, "rest")
                leaf(rest, "duration", int(value * divisions))
                leaf(rest, "voice", number)
                leaf(rest, "type", VALUES[value][0])
                items.append(rest)
                now += value
            for note in notes:
                if note.tag == "note" and note.find("voice") is not None:
                    note.find("voice").text = str(number)
                items.append(note)
            now = max(now, onset + length)
        if number > 1:
            back = ET.Element("backup")
            leaf(back, "duration", int(metre * divisions))
            items.insert(0, back)
        out += items
    for k, item in enumerate(out + waiting):
        measure.insert(head + k, item)


def put_line(measure, line):
    left = line.get("location") == "left"
    measure.insert(1 + int(measure.find("print") is not None) if left else len(measure), line)


def ties(events):
    """Tied pitches of one bar as (name, end); positions within the bar are already equal."""
    return sorted(
        (n["step"], n["octave"], kind)
        for e in events
        for n in e["notes"]
        for kind in ("tie", "tied")
        if n[kind]
    )


def written_ties(measure):
    names = {"start": "tie", "stop": "tied"}
    return sorted(
        (n.findtext("pitch/step"), int(n.findtext("pitch/octave")), names[t.get("type")])
        for n in measure.findall("note")
        if n.find("pitch") is not None
        for t in n.findall("tie")
        if t.get("type") in names
    )


def join_ties(part):
    """Two readings meet at barlines: drop a tie whose other end is not written."""
    base, divisions, starts, stops = Q(0), 1, {}, {}
    for measure in part:
        now = last = end = Q(0)
        for item in measure:
            if item.tag == "attributes":
                divisions = int(item.findtext("divisions", str(divisions)))
            elif item.tag in ("backup", "forward"):
                now += Q(int(item.findtext("duration")), divisions) * (-1 if item.tag == "backup" else 1)
            elif item.tag == "note" and item.find("grace") is None:
                length = Q(int(item.findtext("duration", "0")), divisions)
                if item.find("chord") is None:
                    last, now = now, now + length
                if item.find("pitch") is not None:
                    name = tuple(item.findtext("pitch/" + t, "0") for t in ("step", "alter", "octave"))
                    if item.find("tie[@type='start']") is not None:
                        starts[(base + last + length, name)] = item
                    if item.find("tie[@type='stop']") is not None:
                        stops[(base + last, name)] = item
            end = max(end, now)
        base += end
    for own, others, kind in ((starts, stops, "start"), (stops, starts, "stop")):
        for place, note in own.items():
            if place in others:
                continue
            for mark in note.findall(f"tie[@type='{kind}']"):
                note.remove(mark)
            for notations in note.findall("notations"):
                for mark in notations.findall(f"tied[@type='{kind}']"):
                    notations.remove(mark)
                if not len(notations):
                    note.remove(notations)


def unlinked(item):
    """A note without its connections to other notes."""
    for tag in ("tie", "notations/tied", "notations/slur"):
        parent = item.find("notations") if "/" in tag else item
        for mark in item.findall(tag):
            parent.remove(mark)
    for notations in item.findall("notations"):
        if not len(notations):
            item.remove(notations)
    return item


def leading(measures):
    """First head of every chord in the first voice, by bar and onset."""
    divisions, found = 1, []
    for measure in measures:
        now, lane, heads = Q(0), None, {}
        for item in measure:
            if item.tag == "attributes":
                divisions = int(item.findtext("divisions", str(divisions)))
            elif item.tag in ("backup", "forward"):
                now += Q(int(item.findtext("duration")), divisions) * (-1 if item.tag == "backup" else 1)
            elif item.tag == "note" and item.find("grace") is None and item.find("chord") is None:
                voice = item.findtext("voice", "1")
                lane = lane or voice
                if voice == lane and item.find("pitch") is not None:
                    heads[now] = item
                now += Q(int(item.findtext("duration", "0")), divisions)
        found.append(heads)
    return found


def slur_ends(measures):
    opened, found = {}, []
    for j, heads in enumerate(leading(measures)):
        for onset in sorted(heads):
            marks = heads[onset].findall("notations/slur")
            for mark in sorted(marks, key=lambda m: m.get("type") != "stop"):
                number = mark.get("number", "1")
                if mark.get("type") == "start":
                    opened[number] = (j, onset)
                elif mark.get("type") == "stop" and number in opened:
                    found.append((opened.pop(number), (j, onset)))
    return found


def connect_slurs(part, links):
    """Write every slur once, with both ends and a number that no other open slur uses."""
    for note in part.iter("note"):
        for notations in note.findall("notations"):
            for mark in notations.findall("slur"):
                notations.remove(mark)
            if not len(notations):
                note.remove(notations)
    heads, open_until = leading(part), {}
    for start, stop in sorted(links):
        first, last = heads[start[0]].get(start[1]), heads[stop[0]].get(stop[1])
        if first is None or last is None or start >= stop:
            continue
        number = next((n for n in range(1, 7) if n not in open_until or open_until[n] <= start), None)
        if number is None:
            continue
        open_until[number] = stop
        for note, kind in ((first, "start"), (last, "stop")):
            notations = note.find("notations")
            if notations is None:
                notations = leaf(note, "notations")
            mark = ET.Element("slur", type=kind, number=str(number))
            # A slur that ends on a note is written before one that begins there.
            notations.insert(0 if kind == "stop" else len(notations.findall("slur")), mark)


def mark_repeats(part, rows, placed):
    """Show the printed repeat sign where the bars really are equal."""

    def content(measure):
        return [
            ET.tostring(item) for item in measure if item.tag in ("note", "backup", "forward", "direction")
        ]

    signs = [0] * len(part)
    i = 0
    while i < len(rows):
        size = rows[i]["rep"]
        group = [placed.get(k) for k in range(i, i + size)] if size else []
        if size and i >= size and None not in group:
            origin = [placed.get(k) for k in range(i - size, i)]
            if None not in origin and all(
                content(part[a]) == content(part[b]) and part[b].find("note/tie") is None
                for a, b in zip(origin, group)
            ):
                for k in group:
                    signs[k] = size
        i += size or 1
    before = 0
    for measure, size in zip(part, signs):
        if size != before:
            attributes = measure.find("attributes")
            for kind, count in (("stop", before), ("start", size)):
                if count:
                    mark = leaf(leaf(attributes, "measure-style"), "measure-repeat", type=kind)
                    mark.text = str(size) if kind == "start" else None
        before = size


def crops(images, coords, directory, check):
    """The same 192-pixel views that the comparison pages use."""
    for file in directory.glob("bar*.png"):
        file.unlink()
    page = number = None
    for i, row in enumerate(coords):
        check()
        if row["page"] != number:
            number, page = row["page"], adapters.load(images[row["page"] - 1])
        x, y, right, bottom = row["box"]
        require(right > x and bottom > y)
        view = Image.new("L", (right - x, bottom - y), 255)
        view.paste(page, (-x, -y))
        width = max(32, min(1600, round((right - x) * 192 / (bottom - y))))
        view.resize((width, 192), Image.Resampling.LANCZOS).save(directory / f"bar{i}.png")
    (directory / "map.json").write_text(json.dumps(coords))


def positions(row, measure):
    """Measured centres for each written note, only while they still describe the same sounds."""
    width = (row["box"][3] - row["box"][1]) / 12
    items = [[row["start"], row["box"][1] + 6 * width, "key", 0, ""]] if row.get("start") else []
    if row["rep"] or row["rests"]:
        return items
    centre = {}
    for e in row["events"]:
        if e.get("x") is None:
            return items
        for n in e["notes"]:
            centre.setdefault((e["at"], n["step"], n["octave"]), (e["x"], n["y"]))
        if not e["notes"]:
            centre.setdefault((e["at"], None, None), (e["x"], row["box"][1] + 6 * width))
    divisions = int(measure.findtext("attributes/divisions"))
    now = last = Q(0)
    found = []
    for item in measure:
        if item.tag in ("backup", "forward"):
            now += Q(int(item.findtext("duration")), divisions) * (-1 if item.tag == "backup" else 1)
        elif item.tag == "note":
            length = Q(int(item.findtext("duration", "0")), divisions)
            if item.find("chord") is None:
                last, now = now, now + length
            octave = item.findtext("pitch/octave")
            place = centre.get((last, item.findtext("pitch/step"), int(octave) if octave else None))
            if place is None:
                return items
            found.append((last, [place[0], place[1], "head" if octave else "rest", width, ""]))
    return items + [item for _, item in sorted(found, key=lambda t: t[0])]


def keep_pages(folder, images, rows, coords, places, skipped, fingerprint):
    """Leave the pages as one recognized segment, so that later views find picture and positions."""
    work = adapters.safe(folder.parent / "segments")
    shutil.rmtree(work, ignore_errors=True)
    part = work / "part-scan"
    part.mkdir(parents=True)
    for i, image in enumerate(images):
        shutil.copyfile(image, part / f"p{i}.png")
    (part / "places.json").write_text(
        json.dumps([[p for c, p in zip(coords, places) if c["page"] == n] for n in range(1, len(images) + 1)])
    )
    record = {
        "folder": part.name,
        "direct": True,
        "pages": rows,
        "skipped": skipped,
        "coords": coords,
        "total": len(coords),
        "fingerprint": fingerprint,
    }
    (work / "scan.json").write_text(json.dumps(record))


def layout_plan(rows, rests):
    """Bars per printed line, in the form that layout.fit expects."""
    counts, last = [], None
    for row in rows:
        place = row["page"], row["box"][1]
        if (
            last is None
            or place[0] != last[0]
            or abs(place[1] - last[1]) > (row["box"][3] - row["box"][1]) / 3
        ):
            counts.append(0)
        counts[-1] += 1
        last = place
    return {"rows": counts, "rests": rests, "total": len(rows) + sum(n - 1 for n in rests.values())}
