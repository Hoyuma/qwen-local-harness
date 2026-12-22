"""Human-selected, revision-bound proofing. Model output never determines the edit span."""

import copy
import hashlib
import itertools
import json
import re
import unicodedata
from xml.etree import ElementTree as ET

from . import adapters, compare, detail, music, notation, proof, reader
from .music import require

SPAN = re.compile(
    r"(?P<mode>通し(?:番号)?|XML(?:番号)?|原譜(?:の)?)?第?(?P<a>[0-9]{1,5})"
    r"(?:(?:小節目?)?(?:[〜~‐–—−ー-]|から)第?(?P<b>[0-9]{1,5}))?小節目?(?:まで)?",
    re.IGNORECASE,
)


def instruction(value):
    require(isinstance(value, str) and 0 < len(value) <= 600, "修正指示は600文字以内で入力してください")
    value = " ".join(unicodedata.normalize("NFKC", value).split())
    require(value and not any(unicodedata.category(c) == "Cc" for c in value))
    return value


def plan(value, bars):
    text = instruction(value)
    compact = text.replace(" ", "")
    matches = list(SPAN.finditer(compact))
    require(len(matches) == 1, "範囲を1つ指定してください（例　24〜27小節のトレモロを原譜と照合して）")
    match = matches[0]
    a = int(match["a"])
    b = int(match["b"] or a)
    widths = [bar.get("rest_count", 1) for bar in bars]
    require(a <= b and b - a < sum(widths), "小節範囲を確認してください")
    mode = (match["mode"] or "原譜").upper()
    numbers = [bar["number"] for bar in bars]
    anchors = [
        (i, int(mark[10:]))
        for i, bar in enumerate(bars, 1)
        for mark in bar["marks"]
        if re.fullmatch("rehearsal:[0-9]{1,4}", mark)
    ]

    def estimate(n):
        if mode.startswith("通し"):
            require(1 <= n <= len(bars), "通し番号が範囲外です")
            return n
        if not mode.startswith("XML"):
            offsets = {i - k for i, k in anchors if k == n}
            if not offsets:
                for (i, k), (j, l) in itertools.pairwise(anchors):
                    if k < n < l and sum(widths[i - 1 : j - 1]) == l - k:
                        for pos in range(i, j):
                            k += widths[pos - 1]
                            if n < k:
                                offsets.add(pos - n)
                                break
            if len(offsets) == 1:
                return n + offsets.pop()
        found = [
            i
            for i, (number, w) in enumerate(zip(numbers, widths), 1)
            if number == str(n)
            or (w > 1 and re.fullmatch("[0-9]{1,7}", number or "") and int(number) < n < int(number) + w)
        ]
        if len(found) == 1:
            return found[0]
        return None

    start, end = estimate(a), estimate(b)
    require(
        not mode.startswith("XML") or (start and end),
        "XML番号が不明または重複しています。通し番号を指定してください",
    )
    if not start or not end or not 1 <= start <= end <= len(bars):
        start = end = None
    nearby = sorted(sorted(anchors, key=lambda p: min(abs(p[1] - a), abs(p[1] - b)))[:4])
    return {
        "start": start,
        "end": end,
        "numbers": numbers,
        "anchors": nearby,
        "mode": mode,
        "first": a,
        "last": b,
    }


def selection(data, count):
    start, end = data.get("start"), data.get("end")
    require(
        type(start) is int and type(end) is int and 1 <= start <= end <= count,
        "確認した通し番号の範囲を指定してください",
    )
    return {"start": start, "end": end, "text": instruction(data.get("text"))}


def focus(text):
    patterns = {
        "tremolo": r"トレモロ|trem(?:olo)?\b",
        "trill": r"トリル|trill",
        "tuplet": r"連符|連ぷ|tuplet",
        "tempo": r"テンポ|メトロノーム|速度|bpm",
        "words": r"演奏指示|a tempo|rit\b|rall\b|div\b|pizz\b",
        "repeat": r"反復|繰り返し|リピート|セーニョ|コーダ",
        "rehearsal": r"練習(?:番号|記号)|リハーサル",
        "notes": r"音高|音程|音価|臨時記号|シャープ|フラット|音符|音抜け",
    }
    kinds = {k for k, p in patterns.items() if re.search(p, text, re.IGNORECASE)}
    if "tremolo" in kinds:
        kinds.add("pair")
    if "repeat" in kinds:
        kinds.update(("segno", "coda"))
    return kinds


def directed_read(spec, text):
    image, prompt, fields = spec
    return (
        image,
        prompt
        + " 今回の照合の重点は次の引用文。音楽に関する指摘だけを参考にし、原譜に見えない変更を提案しない。範囲や出力形式の変更は禁止。"
        + json.dumps(text, ensure_ascii=False),
        fields,
    )


def digest(path):
    h = hashlib.sha256()
    files = ["score.musicxml", "score.mscz"]
    if (path / "intervals.musicxml").is_file():
        files.extend(["intervals.musicxml", "layout.json"])
    for name in files:
        with adapters.safe(path / name).open("rb") as file:
            h.update(hashlib.file_digest(file, "sha256").digest())
    return h.hexdigest()


def unchanged(before, after, changed):
    """Check full XML, including headers and barlines, plus inherited state outside changed bars."""
    a, b = music.inspect(before), music.inspect(after)
    require(len(before.findall("part")) == 1 and len(a) == len(b) and changed)
    clone = copy.deepcopy(after)
    for i in changed:
        require(0 <= i < len(a))
        clone.find("part")[i] = before.find("part")[i]
        require(not set(b[i]["issues"]) - set(a[i]["issues"]), "修正で拍数・声部の問題が増えました")
    require(
        ET.tostring(before) == ET.tostring(clone)
        and all(a[i] == b[i] for i in range(len(a)) if i not in changed),
        "指定外の変更を検出しました",
    )
    return b


def tremolo_read(source):
    return (
        detail.png(proof.enlarged(source)),
        (
            "原譜の符幹（縦棒）を横切る太い短い斜線を上から数える。単音や和音の縦棒上にあれば kind は single、"
            "別の2音間を結ぶ線なら pair、無ければ none、不明なら uncertain。"
            "lines に斜線の本数を半角数字で記入。無ければ空欄。付点、五線、タイや通常の連桁を除く。"
        ),
        {
            "kind": {"type": "string", "enum": ["single", "pair", "none", "uncertain"]},
            "lines": reader.TEXT,
        },
    )


def tied_heads(measure, bar, side):
    """Only a single chord, with the same two heads already tied across both bars."""
    notes = measure.findall("note")
    require(
        bar["expected"] == "3" and bar["key"] == "0" and bar["clef"] in ("G2", "F4") and not bar["transpose"]
    )
    require(2 <= len(notes) and all(n.find("chord") is not None for n in notes[1:]))
    require(len({e["voice"] for e in bar["events"]}) == 1)
    require(
        not any(
            n.tag
            in (
                "backup",
                "forward",
                "grace",
                "time-modification",
                "ornaments",
                "slur",
                "lyric",
                "beam",
                "offset",
            )
            for n in measure.iter()
        )
    )
    require(
        all(
            n.findtext("type") == "half" and n.findtext("stem") == "down" and n.find("pitch") is not None
            for n in notes
        )
    )
    keep = [n for n in notes if n.find("tie") is not None]
    require(len(keep) == 2 and all([t.get("type") for t in n.findall("tie")] == [side] for n in keep))
    require(all(re.fullmatch("[A-G]#?[0-8]", music.pitch(n)) for n in keep))
    return keep


def line_y(note, clef):
    p = music.pitch(note)
    return 96 + 8 * ((34 if clef == "G2" else 22) - 7 * int(p[-1]) - "CDEFGAB".index(p[0]))


def chord_ink(im, ys):
    """Measure ink in staff-space coordinates, anchored on the existing tied heads."""
    low, high = ys
    require(
        im is not None and 30 <= high < low - 15 and low <= 126 and im.width >= 70 and im.height > low + 58
    )

    def dark(x, y):
        return im.getpixel((x, y)) < 135

    stems = compare.groups(
        x
        for x in range(10, im.width - 35)
        if sum(dark(x, y) for y in range(high, low + 50)) >= low + 46 - high
    )
    require(len(stems) == 1 and len(stems[0]) <= 5)
    x = stems[0][len(stems[0]) // 2]
    for y in ys:
        require(all(sum(dark(x + dx, y + dy) for dy in range(-5, 6)) >= 5 for dx in (4, 18)))
        require(sum(dark(x + 10, y + dy) for dy in range(-5, 6)) <= 5)
        require(22 <= sum(dark(x + dx, y + dy) for dx in range(24, 35) for dy in range(-4, 5)) <= 60)
    strokes = compare.groups(
        y
        for y in range(low + 13, low + 55)
        if sum(dark(x + k, y - round(0.5 * k)) for k in range(-8, 9) if abs(k) >= 2) >= 11
    )
    require(
        len(strokes) == 3
        and all(4 <= len(g) <= 9 for g in strokes)
        and all(9 <= b[0] - a[0] <= 14 for a, b in itertools.pairwise(strokes))
    )
    sharp = compare.groups(
        k for k in range(max(4, x - 24), x - 3) if sum(dark(k, y) for y in range(low - 21, low + 20)) >= 34
    )
    require(
        not sharp
        or (len(sharp) == 2 and all(2 <= len(g) <= 5 for g in sharp) and 6 <= sharp[1][0] - sharp[0][0] <= 11)
    )
    return bool(sharp)


def tied_pair(measures, bars, crops):
    """A draft may discard slash-shaped false positives only inside a complete verified tie."""
    output = copy.deepcopy(measures)
    kept = [tied_heads(m, b, side) for m, b, side in zip(output, bars, ("start", "stop"))]
    require([music.pitch(n) for n in kept[0]] == [music.pitch(n) for n in kept[1]])
    ys = [line_y(n, bars[0]["clef"]) for n in kept[0]]
    require(ys == [line_y(n, bars[1]["clef"]) for n in kept[1]])
    sharp, continuation = [chord_ink(im, ys) for im in crops]
    require(not continuation and (sharp or "#" not in music.pitch(kept[0][0])))
    if sharp:
        require(all(heads[0].findtext("accidental") in (None, "sharp") for heads in kept))
    for j, (m, b, heads) in enumerate(zip(output, bars, kept)):
        for n in m.findall("note"):
            if n in heads:
                continue
            # Never remove an independent attack, accidental, tie, lyric or other expressive data.
            require(
                all(
                    e.tag
                    in (
                        "pitch",
                        "step",
                        "octave",
                        "duration",
                        "voice",
                        "type",
                        "dot",
                        "stem",
                        "chord",
                        "notations",
                        "articulations",
                        "accent",
                    )
                    for e in n.iter()
                    if e is not n
                )
            )
            require(music.pitch(n) == music.pitch(heads[0]) or 14 <= line_y(n, b["clef"]) - ys[0] <= 52)
            accent = n.find("notations/articulations/accent")
            if accent is not None and heads[0].find("notations/articulations/accent") is None:
                notation.child(notation.child(heads[0], "notations"), "articulations").append(accent)
            m.remove(n)
        if heads[0].find("chord") is not None:
            heads[0].remove(heads[0].find("chord"))
        for n in heads:
            n.find("duration").text = str(int(b["divisions"]) * 3)
            if n.find("dot") is None:
                n.insert(list(n).index(n.find("type")) + 1, ET.Element("dot"))
        if sharp:
            n = heads[0]
            p = n.find("pitch")
            if p.find("alter") is None:
                p.insert(1, ET.Element("alter"))
            p.find("alter").text = "1"
            if not j and n.find("accidental") is None:
                n.insert(list(n).index(n.find("dot")) + 1, ET.Element("accidental"))
                n.find("accidental").text = "sharp"
        notation.insert(m, b, "tremolo:1:3")
    return output


def validate_native(before, after, changes):
    old = before.findall("./Score/Staff/Measure")
    new = after.findall("./Score/Staff/Measure")
    require(len(old) == len(new) and max(changes) < len(new), "再読込後の小節対応が不一致です")
    for i, m in enumerate(new):
        pitches = [int(n.text) for n in m.findall(".//Note/pitch")]
        if i not in changes:
            require(
                pitches == [int(n.text) for n in old[i].findall(".//Note/pitch")],
                "範囲外の音符が変わりました",
            )
        else:
            expected = []
            for n in changes[i].findall("note/pitch"):
                expected.append(
                    12 * (int(n.findtext("octave")) + 1)
                    + "C D EF G A B".index(n.findtext("step"))
                    + int(n.findtext("alter", "0"))
                )
            require(sorted(pitches) == sorted(expected), "候補の音高・音数を確認できません")


def describe(bar):
    return " ".join(
        ("休" if e["pitch"] == "rest" else e["pitch"]) + "(" + e["duration"] + ")" for e in bar["events"]
    )


class Directed(proof.Proof):
    """Stage a single bounded draft. Do not run page recovery, credits, or a global survey."""

    def __init__(self, pipeline, cfg, item):
        super().__init__(pipeline, cfg)
        self.span = range(item["start"] - 1, item["end"])
        self.text = item["text"]
        self.kinds = focus(self.text)
        self.answers = {}
        self.strokes = {}

    def examine(self, i, bar):
        self.update(stage="Qwen 指定範囲を原譜と照合", target=[i + 1])
        source = self.views.source(i)
        survey = reader.survey(source, self.views.render(self.s["best"], i), bar,
                               self.context_bars, i, self.cfg.get("_score_ctx", 16384))
        answer = self.ask(directed_read(survey, self.text))
        if "tremolo" in self.kinds:
            from .pipeline import crop

            self.strokes[i] = self.ask(tremolo_read(crop(self.p.source, i) or source))
        self.answers[i] = answer

    def proposal(self, i, root, bars):
        from .pipeline import crop

        bar = bars[i]
        answer = self.answers[i]
        source = self.views.source(i)
        small = crop(self.p.source, i)
        kinds = self.kinds
        proposals = []
        if "tremolo" in kinds:
            found = self.strokes[i]
            if found["kind"] == "pair":
                pair = compare.ledger_pair(small, bar)
                if pair and found["lines"] == "3":
                    return notation.restore_pair(root, bars, i, pair), ["pair:1:3"]
            mark = "tremolo:1:" + found["lines"]
            if (
                found["kind"] == "single"
                and mark in proof.valid(answer["missing"])
                and len(bar["events"]) == 1
            ):
                proposals.append(mark)
        missing = [
            m
            for m in proof.valid(answer["missing"])
            if m not in bar["marks"] and (not kinds or m.partition(":")[0] in kinds)
        ]
        if missing:
            confirmed = proof.valid(self.ask(reader.read(source))["marks"])
            for mark in missing:
                if mark in confirmed and mark not in proposals:
                    if mark.startswith("repeat:") and not compare.repeat_dots(small, mark.split(":")[1]):
                        continue
                    proposals.append(mark)
        if proposals:
            return notation.apply(root, bars, i, proposals), proposals
        if answer["correction"] and (not kinds or "notes" in kinds):
            proposal = proof.note_delta(bar, self.s["best"], answer["correction"])
            if proposal:
                if proposal["action"] == "set_duration":
                    from . import review, rhythm
                    drawn = crop(self.p.folder / self.s["best"], i)
                    change = rhythm.delta(bar, small, drawn)
                    if (not change or answer["finding"] != "rhythm" or answer["missing"]
                            or bar["events"][change[0]]["event_id"] != proposal["event_id"]
                            or change[2] != proposal["after"]):
                        raise reader.Incomplete("音価の変更を原譜で確認できません")
                    verified = review.confirmed_duration(self.ask, (i, small, drawn), bar, self.s["best"], change)
                    self.candidate()
                    self.p.offer(i, verified)
                    raise reader.Incomplete("音価は小節ごとの確認欄で個別に採用してください")
                spec = (
                    detail.png(proof.enlarged(source)),
                    "原譜だけを見て、音符と休符を左から1始まりで数え、指定の音符の音高を C#5 や Bb4 "
                    "のように value に転記。不明なら空文字。対象 " + proposal["event_id"] + " 音高",
                    {"value": reader.TEXT},
                )
                if self.ask(spec)["value"] == str(proposal["after"]):
                    return music.apply(root, bars, i, proposal), []
        return None

    def build(self, root, *, automatic=False):
        from .pipeline import crop

        bars = music.inspect(root)
        self.context_bars = bars
        messages = {}
        for i in self.span:
            self.p.check()
            if any(h.get("expression") and h["index"] == i for h in self.s["holds"]):
                messages[i] = "原譜の記号と再描画を確認してください"
                continue
            try:
                self.examine(i, bars[i])
            except (reader.Incomplete, music.Problem) as exc:
                self.p.check()
                if automatic and isinstance(exc, reader.Incomplete):
                    raise
                messages[i] = str(exc)
        out = copy.deepcopy(root)
        proposed = {}
        for i in self.span:
            if i not in self.answers or i in proposed:
                continue
            # Either end can be obscured. Require a model finding on at least one
            # side and independent head, dot and diagonal evidence on BOTH stems.
            if (
                i + 1 in self.span
                and i + 1 in self.answers
                and i in self.strokes
                and any(
                    self.strokes[k] == {"kind": "single", "lines": "3"}
                    or any(
                        f"tremolo:{n}:3" in self.answers[k]["missing"]
                        for n in range(1, len(bars[k]["events"]) + 1)
                    )
                    for k in (i, i + 1)
                )
            ):
                try:
                    pair = tied_pair(
                        list(root.find("part"))[i : i + 2],
                        bars[i : i + 2],
                        [crop(self.p.source, k) for k in (i, i + 1)],
                    )
                except music.Problem:
                    pass
                else:
                    for j, m in enumerate(pair, i):
                        out.find("part")[j] = m
                        proposed[j] = ["tremolo:1:3"]
                        if self.strokes[j] != {"kind": "single", "lines": "3"}:
                            messages[j] = (
                                "斜線の読み取りに不一致あり。タイでつながる両側で3本線を検出。採用前に和音を確認してください"
                            )
                    continue
            try:
                candidate = self.proposal(i, root, bars)
                if candidate:
                    updated, labels = candidate
                    out.find("part")[i] = updated.find("part")[i]
                    proposed[i] = labels
                else:
                    messages[i] = "一致または安全に反映できる差分なし"
            except (reader.Incomplete, music.Problem) as exc:
                self.p.check()
                if automatic and isinstance(exc, reader.Incomplete):
                    raise
                messages[i] = str(exc)
        return out, proposed, messages

    def run_range(self):
        from .pipeline import score

        p = self.p
        base = self.s["best"]
        detail.source_views(p.folder, self.s, p.check)
        root = score(p.folder / base)
        bars = music.inspect(root)
        out, proposed, messages = self.build(root)
        report = {
            "base": base,
            "start": self.span.start + 1,
            "end": self.span.stop,
            "messages": [{"index": i, "reason": v} for i, v in messages.items()],
            "changes": [],
        }
        if proposed:
            self.candidate()
            self.update(stage="指定範囲の候補を再描画", target=[i + 1 for i in proposed])
            require(set(proposed) <= set(self.span))
            checked = unchanged(root, out, set(proposed))
            rev = p.validated_render(out, set(proposed))
            changes = {i: out.find("part")[i] for i in proposed}
            validate_native(proof.native(p.folder / base), proof.native(p.folder / rev), changes)
            for i, marks in proposed.items():
                self.verify(rev, i, marks, None)
                report["changes"].append(
                    {
                        "index": i,
                        "marks": marks,
                        "before": describe(bars[i]),
                        "after": describe(checked[i]),
                        "removed": len(checked[i]["events"]) < len(bars[i]["events"]),
                    }
                )
            report.update(rev=rev, original=digest(p.folder / base), candidate=digest(p.folder / rev))
        self.update(
            focus=report,
            target=[],
            reason="指定範囲の候補を確認してください" if proposed else "指定範囲に修正候補なし",
        )


def deferred(p, indices):
    return any(h.get("division_repair") or (h.get("deferred") and
               (h.get("scope") == "score" or h["index"] in indices)) for h in p.s["holds"])


def approve(p):
    from . import expression, techniques
    from .pipeline import score

    report = p.s.get("focus")
    require(report and report.get("rev") and report["base"] == p.s["best"], "古い修正案です")
    before = p.folder / report["base"]
    after = p.folder / report["rev"]
    require(
        digest(before) == report["original"] and digest(after) == report["candidate"],
        "確認した版が変わっています",
    )
    changed = {row["index"] for row in report["changes"]}
    require(all(report["start"] <= i + 1 <= report["end"] for i in changed))
    require(not deferred(p, changed), "保留中の小節を含むため採用できません")
    bars = unchanged(score(before), score(after), changed)
    prior = music.inspect(score(before))
    techniques.guard(prior, bars)
    if any(b.get("playing") for b in bars):
        require(not techniques.holds(after, bars, p.choices, p.check), "奏法を再照合してください")
    expression.guard(p.folder, p.s, p.check, report["rev"], changed)
    require(digest(before) == report["original"] and digest(after) == report["candidate"],
            "照合中に版が変わりました")
    for row in report["changes"]:
        i = row["index"]
        if not row["marks"]:
            require([e["duration"] for e in prior[i]["events"]] == [e["duration"] for e in bars[i]["events"]],
                    "古い音価候補を再照合してください")
    holds = [
        h for h in p.s["holds"] if h["index"] not in changed or not h.get("structure") or h.get("deferred")
    ]
    holds.extend(
        {"index": i, "structure": True, "reason": "、".join(bars[i]["issues"])}
        for i in sorted(changed)
        if bars[i]["issues"]
    )
    labels = {r["index"]: r["marks"] or ["音高・音価の修正"] for r in report["changes"]}
    p.accept(report["rev"], min(changed), {"directed": labels}, True, holds)
    p.update(focus=None, reason="指定範囲の候補を採用しました")


def linked(p, bars, i):
    """Only ask for two adjacent intervals when both show the same tied tremolo pattern."""
    from .pipeline import crop, score

    if (
        i + 1 >= len(bars)
        or bars[i]["expected"] != "3"
        or not bars[i]["complex"]
        or deferred(p, (i, i + 1))
    ):
        return False
    try:
        root = score(p.folder / p.s["best"])
        tied_pair(
            list(root.find("part"))[i : i + 2], bars[i : i + 2], [crop(p.source, k) for k in (i, i + 1)]
        )
        return True
    except music.Problem:
        return False


def automatic(reviewer, bars, i, answer=None):
    """A focused follow-up can add corroborated marks, never apply a model-only note edit."""
    from .pipeline import score

    p = reviewer.p
    linked_pair = answer is None
    last = i + int(linked_pair)
    if deferred(p, (i, last)):
        return None
    if linked_pair:
        hint = "タイの両側の和音、付点、トレモロの斜線を原譜と見比べて直して"
    else:
        concern = reader.FINDINGS[answer["finding"]]
        missing = proof.valid(answer["missing"])
        if any(m.startswith(("tremolo:", "pair:")) for m in missing):
            concern = "トレモロ"
        elif bars[i]["end"] != bars[i]["expected"]:
            concern = "音価・連符・休符"
        elif any(h.get("gap") and h["index"] == i for h in p.s["holds"]):
            concern = "音抜け・和音"
        hint = f"{concern}を重点的に原譜と見比べて直して。既存の音と記号を残す。"
    engine = Directed(p, reviewer.cfg, {"start": i + 1, "end": last + 1, "text": hint})
    if not linked_pair and missing:
        engine.kinds.update(m.partition(":")[0] for m in missing)
    p.update(
        stage="Qwen 要確認区間を部分再校正",
        target=[k + 1 for k in engine.span],
        focused=sorted(set(p.s.get("focused", [])) | {k + 1 for k in engine.span}),
    )
    before = p.s["best"]
    root = score(p.folder / before)
    out, proposed, messages = engine.build(root, automatic=True)
    if not proposed:
        return None
    if linked_pair:
        if set(proposed) != {i, last} or any(labels != ["tremolo:1:3"] for labels in proposed.values()):
            return None
    else:
        labels = proposed[i]
        if not labels:
            return None
        if any(mark.startswith("rehearsal:") for mark in labels):
            return None
        if any(mark not in missing for mark in labels):
            confirmed = proof.valid(engine.ask(reader.read(proof.enlarged(engine.views.source(i))))["marks"])
            if not set(labels) <= set(confirmed):
                return None
    reviewer.candidate()
    checked = unchanged(root, out, set(proposed))
    changes = {k: out.find("part")[k] for k in proposed}
    rev = p.validated_render(out, set(proposed))
    validate_native(proof.native(p.folder / before), proof.native(p.folder / rev), changes)
    for k, labels in proposed.items():
        reviewer.verify(rev, k, labels, None)
    holds = [
        h for h in p.s["holds"] if h["index"] not in proposed or not h.get("structure") or h.get("deferred")
    ]
    for k in proposed:
        if checked[k]["issues"]:
            holds.append({"index": k, "structure": True, "reason": "、".join(checked[k]["issues"])})
        if k in messages or len(checked[k]["events"]) < len(bars[k]["events"]):
            holds.append(
                {
                    "index": k,
                    "proof": True,
                    "reason": "タイと斜線を照合してトレモロを補完。和音の音数・臨時記号を確認してください",
                }
            )
    p.accept(rev, i, {"recovered": proposed, "focused": True}, False, holds)
    return checked
