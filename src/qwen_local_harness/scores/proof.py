"""Revision-bound single-measure review with source-only reads and post-render checks."""

import json
import re
import zipfile
from fractions import Fraction
from xml.etree import ElementTree as ET

from PIL import ImageOps

from . import adapters, compare, detail, music, notation, reader, review
from .music import Problem, require


class Budget(Exception):
    """Stop between calls without marking the current measure evaluated."""


def count_tails(pages, coords, selection):
    from .printed import placement

    tails = {}
    positions = {n: j for j, n in enumerate(selection, 1)}
    numbers = [row.get("page") for row in pages]
    if len(positions) != len(selection) or numbers != sorted(set(numbers)) or not set(numbers) <= positions.keys():
        return {}
    for row in pages:
        page = positions[row["page"]]
        labels = row.get("navigation", [])
        for label, area in row.get("isolated_counts", []):
            if label[0] != "×8" or labels.count(label) != 1:
                continue
            at = placement(coords, [*label, page])
            if at is None or at+1 >= len(coords) or coords[at+1]["page"] != page:
                continue
            x, y, end, bottom = coords[at+1]["box"]
            previous = coords[at]["box"]
            a, b, c, d = area
            if (previous[2] == x and previous[1] == y and previous[3] == bottom
                    and a < x < c <= x+(end-x)/8 and y <= b < d < y+(bottom-y)/3
                    and [a+2, b+2, c-2] == label[1:]):
                tails[at+1] = ((c-x)/(end-x), (b-y)/(bottom-y), (d-y)/(bottom-y))
    return tails


def verified_tails(folder, state):
    if state.get("kind") != "pdf" or not state.get("page"):
        return {}
    try:
        return count_tails(json.loads(adapters.safe(folder / "mapping.json").read_bytes()),
                           json.loads(adapters.safe(folder / "source" / "map.json").read_bytes()), state["page"])
    except (OSError, ValueError, IndexError, TypeError, KeyError, AttributeError, Problem):
        return {}


def reference_image(image, i, tails, root):
    if i > 0 and tails.get(i):
        bars = root.findall("part/measure")
        if i < len(bars) and bars[i-1].find("barline/repeat[@direction='backward'][@times='8']") is not None:
            return proof_image(image, tails[i])
    return image


def proof_image(image, tail):
    # Only the geometric comparison gets a copy without the verified
    # neighbouring text. The visual model still sees all of the source.
    if image is None or not tail or image.height != 192:
        return image
    right, top, bottom = tail
    lower = round(bottom*192)
    if lower >= 64:
        return image
    result = image.copy()
    result.paste(255, (0, round(top*192), round(right*image.width), lower))
    return result


def native(folder):
    with zipfile.ZipFile(adapters.safe(folder / "score.mscz")) as archive:
        names = music.members(archive)
        paths = [p for p in names if p.endswith(".mscx") and "/" not in p]
        require(len(paths) == 1)
        root = music.parse(archive.read(paths[0]), geometry=True, assembled=True)
    if (folder / "intervals.musicxml").is_file():
        from . import layout

        plan = json.loads(adapters.safe(folder / "layout.json").read_bytes())
        return layout.project(root, plan["rests"], sum(plan["rows"]))
    return root


def enlarged(image):
    im = image.copy()
    im.thumbnail((1000, 500))
    return ImageOps.expand(im.resize((im.width * 2, im.height * 2)), 12, fill=255)


def valid(items):
    result = []
    for raw in items:
        try:
            mark = notation.normalize(raw)
        except Problem:
            continue
        if mark not in result:
            result.append(mark)
    return result


def note_delta(bar, rev, value):
    m = re.fullmatch(r"n([1-9]\d{0,2})=([A-G][#b]?[0-8]|\d{1,3}(?:/\d{1,5})?)", value)
    if not m or int(m[1]) > len(bar["events"]):
        return None
    event = bar["events"][int(m[1]) - 1]
    field = "pitch" if m[2][0].isalpha() else "duration"
    if event[field] == m[2] or bar["complex"]:
        return None
    return review.propose(bar, rev, event, "set_" + field, event[field], m[2], "Qwen 画像照合")


def full_group(bar, count):
    """A printed number over one uniform group must also fill exactly the known meter."""
    events = bar["events"]
    if (
        not events
        or str(len(events)) != count
        or bar["end"] == bar["expected"]
        or len({e["duration"] for e in events}) != 1
        or not Fraction(events[0]["duration"])
    ):
        return []
    normal = Fraction(bar["expected"]) / Fraction(events[0]["duration"])
    return valid([f"tuplet:1:{count}:{normal}"])


class Proof:
    def __init__(self, pipeline, cfg):
        self.p = pipeline
        self.s, self.cfg = pipeline.s, cfg
        self.views = detail.Views(pipeline.folder)
        self.tails = {}
        self.update = pipeline.update

    def ask(self, spec):
        from .pipeline import limit

        if self.s["calls"] >= limit("INFERENCES", float("inf")):
            raise Budget("推論回数上限")
        self.p.check()
        self.update(calls=self.s["calls"] + 1)
        return reader.ask(self.p.service, self.cfg, self.p.check, *spec)

    def candidate(self):
        from .pipeline import limit

        count = self.s.get("tried", 0)
        if count >= limit("CANDIDATES", float("inf")):
            raise Budget("候補数上限")
        self.update(tried=count + 1)

    def rest_count(self, mask):
        image = ImageOps.expand(ImageOps.invert(mask).resize((mask.width * 5, mask.height * 5)), 32, fill=255)

        def read(im):
            return self.ask(
                (
                    detail.png(im),
                    "長休符の上の数字を半角で count に転記。不鮮明なら空欄。",
                    {"count": reader.TEXT},
                )
            )["count"]

        a = read(image)
        if re.fullmatch(r"[2-9]|[1-9][0-9]", a) and read(enlarged(image)) == a:
            return int(a)

    def hold(self, i, reason, **extra):
        row = {"index": i, "reason": reason, "proof": True, **extra}
        if extra.get("header"):
            row["scope"] = "score"
        if row not in self.s["holds"]:
            self.update(holds=self.s["holds"] + [row])

    def credits(self, root):
        path = adapters.safe(self.p.source / "header.png")
        if not path.is_file() or self.s.get("header_done"):
            return
        self.update(stage="表題・作編曲者を照合")
        image = adapters.load(path)
        a = self.ask(reader.credits(image))
        image.thumbnail((1350, 650))
        b = self.ask(reader.credits(ImageOps.expand(image, 16, fill=255)))
        old = notation.metadata(root)
        additions = {}
        for k in a:
            if not a[k] and not b[k]:
                continue
            if a[k] and a[k] == b[k] and k not in old:
                additions[k] = notation.clean(a[k])
            elif a[k] != b[k] or old.get(k) != a[k]:
                self.hold(0, "楽曲情報の読み取り不一致 " + k, header=True)
        if additions:
            self.candidate()
            new = notation.add_metadata(root, additions)
            rev = self.p.validated_render(new, None)
            score = native(self.p.folder / rev)
            visible = " ".join(score.itertext())
            require(
                all(v in visible for v in additions.values()),
                "楽曲情報を再読込できません",
            )
            self.p.accept(rev, None, {"credits": additions}, False, self.s["holds"])
        self.update(header_done=True)

    def heading(self, i):
        path = adapters.safe(self.p.source / f"heading{i}.png")
        framed = path.is_file()
        if not framed and i == 0:
            path = adapters.safe(self.p.source / "opening.png")
        if not path.is_file():
            return []
        image = adapters.load(path)
        a = self.ask(reader.heading(image, framed))
        b = self.ask(reader.heading(enlarged(image), framed))
        if framed and (not a["rehearsal"] or a["rehearsal"] != b["rehearsal"]):
            self.hold(i, "枠付き練習記号の読み取り不一致")
            return []
        if a["tempo"] != b["tempo"] or a["words"] != b["words"]:
            self.hold(i, "速度・演奏指示の読み取り不一致")
        return valid([k + ":" + v for k, v in a.items() if v and v == b[k] and (framed or k != "rehearsal")])

    def verify(self, rev, i, additions, pitches):
        root = native(self.p.folder / rev)
        measures = root.findall("./Score/Staff/Measure")
        require(len(measures) == self.s["measures"], "再読込後の小節数が一致しません")
        m = measures[i]
        if pitches:
            require(
                m.findtext(".//TremoloTwoChord/subtype") == "c32",
                "二音トレモロを再読込できません",
            )
            expected = [12 * (int(p[-1]) + 1) + "C D EF G A B".index(p[0]) + int("#" in p) for p in pitches]
            require(
                [int(n.text) for n in m.findall(".//Note/pitch")] == expected,
                "トレモロの音高が不一致",
            )
            return
        for mark in additions:
            kind, _, value = mark.partition(":")
            if kind in ("words", "rehearsal"):
                tags = (
                    ("RehearsalMark",) if kind == "rehearsal" else ("StaffText", "Expression", "SystemText")
                )
                require(
                    any(
                        value == "".join(t.itertext()).strip()
                        for tag in tags
                        for t in m.findall(".//" + tag + "/text")
                    ),
                    "文字を再読込できません",
                )
            elif kind == "tempo":
                unit, number = value.split("=")
                bpm = int(number) * music.TYPES[unit.rstrip(".")] * (1.5 if unit.endswith(".") else 1)
                require(
                    any(
                        abs(float(t.findtext("tempo", "0")) * 60 - bpm) < 0.001 for t in m.findall(".//Tempo")
                    ),
                    "速度を再読込できません",
                )
            elif kind == "tuplet":
                _, actual, normal = value.split(":")
                require(
                    any(
                        t.findtext("normalNotes") == normal and t.findtext("actualNotes") == actual
                        for t in m.findall(".//Tuplet")
                    ),
                    "連符比を再読込できません",
                )
            elif kind in ("pair", "tremolo"):
                tag = "TremoloTwoChord" if kind == "pair" else "TremoloSingleChord"
                subtype = ("c" if kind == "pair" else "r") + str(4 << int(value.split(":")[1]))
                require(
                    any(t.text == subtype for t in m.findall(".//" + tag + "/subtype")),
                    "トレモロの線数を確認",
                )
            elif kind == "trill":
                require(
                    any("trill" in (n.text or "").lower() for n in m.findall(".//subtype")),
                    "トリルを確認",
                )
            elif kind in ("segno", "coda"):
                require(
                    any(e.text == kind for e in m.findall(".//text/sym") + m.findall(".//Marker/label")),
                    "反復記号を再読込できません",
                )
            else:
                require(kind == "repeat")
                tag = "startRepeat" if value == "forward" else "endRepeat"
                repeat = m.find(".//" + tag)
                require(repeat is not None, "記号を再読込できません")
                if value.startswith("backward:"):
                    require((repeat.text or "2").strip() == value.split(":")[1], "反復回数が一致しません")
        before, after = self.views.render(self.s["best"], i), self.views.render(rev, i)
        require(detail.png(before) != detail.png(after), "再描画で変化を確認できません")

    def symbols(self, i, bars, items, pitches=None):
        from .pipeline import score

        self.candidate()
        self.update(stage="記号を再描画して照合", target=[i + 1])
        root = score(self.p.folder / self.s["best"])
        new = (
            notation.restore_pair(root, bars, i, pitches) if pitches else notation.apply(root, bars, i, items)
        )
        rev = self.p.validated_render(new, i)
        self.verify(rev, i, items, pitches)
        self.p.accept(rev, i, {"marks": items, "pitches": pitches}, False, self.s["holds"])
        if pitches:
            self.hold(i, "二音トレモロを補完。音高・強弱・スラーを確認")
        return music.inspect(new)

    def measure(self, i, bars):
        from . import directed, rhythm, techniques
        from .pipeline import crop, limit

        if reason := techniques.hold(bars[i]):
            raise reader.Incomplete(reason)
        if any(h["index"] == i and h.get("technical") for h in self.s["holds"]):
            raise reader.Incomplete("MuseScoreの奏法と原譜の照合を確認してください")
        if any(h["index"] == i and h.get("expression") for h in self.s["holds"]):
            raise reader.Incomplete("原譜の記号と再描画を確認してください")
        source = self.views.source(i)
        small = crop(self.p.source, i)
        if i and self.tails.get(i):
            from .pipeline import score
            small = reference_image(small, i, self.tails, score(self.p.folder / self.s["best"]))
        headings = self.heading(i)
        passes = min(10, limit("PASSES", 3))
        focused = passes > 1 and small is not None
        if focused and directed.linked(self.p, bars, i):
            updated = directed.automatic(self, bars, i)
            if updated is not None:
                bars = updated
            else:
                self.hold(i, "タイの両側にトレモロの疑い。斜線・和音を確認してください")
            focused = False
        for turn in range(1, passes + 1):
            rev = self.s["best"]
            self.update(stage=f"Qwen 精密校正 {turn}巡目", target=[i + 1])
            bar = bars[i]
            answer = self.ask(reader.survey(source, self.views.render(rev, i), bar, bars, i, self.cfg.get("_score_ctx", 16384)))
            finding = answer["finding"]
            drawn = crop(self.p.folder / rev, i)
            a, b = compare.feature(small, bar), compare.feature(drawn, bar)
            if change := rhythm.delta(bar, small, drawn):
                n, _, target, *_ = change
                value = bar["events"][n]["event_id"]+"="+target
                if (finding not in ("match", "rhythm", "uncertain") or turn == passes
                        or headings or answer["missing"]
                        or (answer["correction"] and (finding != "rhythm" or answer["correction"] != value))):
                    raise reader.Incomplete("音価候補と小節の回答を再確認してください")
                proposal = review.confirmed_duration(self.ask, (i, small, drawn), bar, rev, change)
                self.candidate()
                self.p.offer(i, proposal)
                raise reader.Incomplete("音価候補を採用後に再照合してください")
            advisory = compare.advisory_delta(bar, a, b)
            delta = advisory or compare.octave_delta(bar, a, b)
            if delta:
                n, action, _, after, _ = delta
                event = bar["events"][n]
                target = after if action == "set_pitch" else event["pitch"][0]+"#"+event["pitch"][-1]
                if (finding not in ("match", "pitch", "uncertain") or turn == passes
                        or headings or answer["missing"]
                        or (answer["correction"] and (finding != "pitch"
                            or answer["correction"] != event["event_id"]+"="+target))):
                    raise reader.Incomplete("音高候補と小節の回答を再確認してください")
                proposal = review.confirmed_delta(self.ask, (i, small, drawn), bar, rev, a, b, delta)
                self.candidate()
                if advisory:
                    self.p.offer(i, proposal)
                    raise reader.Incomplete("音高候補を採用後に再照合してください")
                self.p.change(i, proposal, False)
                if self.s["best"] == rev:
                    if any(h.get("proposal") == proposal and h.get("advisory") for h in self.s["holds"]):
                        raise reader.Incomplete("音高候補を採用後に再照合してください")
                    raise reader.Incomplete("修正候補を再描画で確認できません")
                from .pipeline import score
                bars = music.inspect(score(self.p.folder / self.s["best"]))
                continue
            if finding == "uncertain":
                raise reader.Incomplete("画像から音符や記号を判読できません")
            marks = bar["marks"]
            pair = compare.ledger_pair(small, bar)
            if pair and not marks and bar["events"][0]["pitch"] in pair:
                bars = self.symbols(i, bars, ["pair:1:3"], pair)
                continue
            if compare.tremolo_strokes(small) and "pair:1:3" not in marks:
                raise reader.Incomplete("二音トレモロの音符・拍数を確認")
            missing = [
                m for m in valid(answer["missing"]) if m not in marks and not m.startswith("rehearsal:")
            ]
            additions = [m for m in headings if m not in marks]
            if bar["end"] != bar["expected"] and len(bar["events"]) >= 3:
                count = self.ask(reader.tuplet(source))["count"]
                group = full_group(bar, count)
                if group and group[0] not in marks:
                    additions.extend(group)
            if missing and not additions:
                reread = valid(self.ask(reader.read(source))["marks"])
                for m in reread:
                    if m in marks or m in additions or m.startswith("rehearsal:"):
                        continue
                    if headings and m.startswith(("tempo:", "words:")):
                        continue
                    if m.startswith("repeat:") and not compare.repeat_dots(small, m.split(":")[1]):
                        continue
                    if m in missing:
                        additions.append(m)
            if additions:
                bars = self.symbols(i, bars, additions)
                continue
            evidence = next(compare.evidence(bar, a, b), None)
            if evidence and evidence[1] == "set_alter":
                raise reader.Incomplete("臨時記号と対象音を個別に確認してください")
            if evidence and evidence[1] == "set_duration":
                raise reader.Incomplete("音価と対象音を個別に確認してください")
            suspect = (
                finding != "match"
                or missing
                or answer["correction"]
                or bar["issues"]
                or (a and b and a != b)
                or any(h["index"] == i and h.get("gap") for h in self.s["holds"])
            )
            if focused and turn < passes and suspect and not evidence and bar.get("rest_count", 1) == 1:
                updated = directed.automatic(self, bars, i, answer)
                if updated is not None:
                    bars = updated
                    continue
            if evidence:
                n, action, before, after, why = evidence
                proposal = review.propose(bar, rev, bar["events"][n], action, before, after, why)
            else:
                proposal = note_delta(bar, rev, answer["correction"])
                if proposal and proposal["action"] == "set_pitch" and compare.pitch_check(bar):
                    raise reader.Incomplete("音高の提案を符頭・臨時記号の計測で確認できません")
            if proposal:
                if proposal["action"] == "set_duration":
                    raise reader.Incomplete("音価の変更を原譜で確認できません")
                self.candidate()
                self.p.change(i, proposal, False)
                if self.s["best"] != rev:
                    from .pipeline import score

                    bars = music.inspect(score(self.p.folder / self.s["best"]))
                    continue
                raise reader.Incomplete("修正候補を再描画で確認できません")
            if finding != "match" or answer["missing"] or answer["correction"]:
                label = reader.FINDINGS[finding] if finding != "match" else "記号・音符の対応"
                self.hold(
                    i,
                    "原譜と照合 " + label + ("　" + "、".join(missing) if missing else ""),
                )
            if reason := compare.uncertainty(bar, a, b):
                raise reader.Incomplete(reason)
            if bar.get("rhythm_check"):
                raise reader.Incomplete("小節の拍数と音価を確認してください")
            return bars
        raise reader.Incomplete("修正後の再照合が巡回上限に達しました")

    def run(self, bars):
        from .pipeline import score

        self.update(stage="原譜の欄外を含めて画像化", vision="精密校正中")
        detail.source_views(self.p.folder, self.s, self.p.check)
        self.tails = verified_tails(self.p.folder, self.s)
        reason = "精密校正終了"
        try:
            try:
                self.credits(score(self.p.folder / self.s["best"]))
            except (ValueError, OSError, KeyError, ET.ParseError, zipfile.BadZipFile):
                self.p.check()
                self.hold(0, "表題・作編曲者の照合を完了できません", header=True)
            for i in range(len(bars)):
                if i + 1 in self.s["checked"]:
                    continue
                self.p.check()
                self.update(target=[i + 1])
                before = self.s["best"]
                try:
                    bars = self.measure(i, bars)
                except (
                    ValueError,
                    OSError,
                    KeyError,
                    IndexError,
                    TypeError,
                    ET.ParseError,
                    zipfile.BadZipFile,
                ) as exc:
                    self.p.check()
                    if self.s["best"] != before:
                        bars = music.inspect(score(self.p.folder / self.s["best"]))
                    why = str(exc) if isinstance(exc, (Problem, reader.Incomplete)) else "照合結果が不明です"
                    self.hold(i, why, retry=True)
                    self.update(rejected=self.s["rejected"] + [{"index": i, "reason": why}])
                    reason = "画像校正に未評価の区間があります"
                    if isinstance(exc, reader.Incomplete) and not reader.available(self.p.service):
                        reason = "画像モデル未接続"
                        break
                    continue
                checked = set(self.s["checked"]) | {i + 1}
                holds = [
                    h
                    for h in self.s["holds"]
                    if h["index"] != i
                    or h.get("deferred")
                    or not (h.get("structure") or h.get("retry") or h.get("fallback"))
                ]
                if bars[i]["issues"]:
                    holds.append(
                        {
                            "index": i,
                            "reason": "、".join(bars[i]["issues"]),
                            "structure": True,
                        }
                    )
                self.update(
                    checked=sorted(checked),
                    unchecked=len(bars) - len(checked),
                    holds=holds,
                )
        except Budget as stop:
            reason = str(stop)
        if len(self.s["checked"]) < len(bars) and reason == "精密校正終了":
            reason = "変更後に再照合が必要な区間があります"
        done = len(self.s["checked"])
        self.update(vision=f"Qwen 精密校正 {done}区間", unchecked=len(bars) - done, target=[], reason=reason)
