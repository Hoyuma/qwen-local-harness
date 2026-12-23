"""Immutable score revisions and a bounded review pass."""

import base64
import copy
import hashlib
import json
import os
import shutil
import time
import zipfile
from xml.etree import ElementTree as ET

from . import (
    adapters,
    batches,
    clear_score,
    clef_return,
    compare,
    detail,
    directed,
    expression,
    geometry,
    grace,
    layout,
    music,
    notation,
    paper,
    proof,
    reader,
    recovery,
    review,
    rhythm,
    scan_part,
    staff_context,
    techniques,
)
from .. import score_activity
from .music import Problem, require


def limit(key, default):
    value = os.environ.get("QWEN_SCORE_" + key, "")
    return int(value) if value.isdecimal() and len(value) <= 9 and int(value) > 0 else default


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")


def read_json(path):
    return json.loads(adapters.safe(path).read_bytes())


def score(folder):
    name = "intervals.musicxml" if (folder / "intervals.musicxml").is_file() else "score.musicxml"
    return music.parse(adapters.safe(folder / name).read_bytes(), assembled=True)


def crop(folder, index):
    path = adapters.safe(folder / f"bar{index}.png")
    return adapters.load(path) if path.exists() else None


def preview(folder, rev, index, mapped=True):
    bars = music.inspect(score(folder / rev))
    require(type(index) is int and 0 <= index < len(bars))
    left, right = crop(folder / "source", index), crop(folder / rev, index)
    matched = (
        len(read_json(folder / "source/map.json")) == len(bars) == len(read_json(folder / rev / "map.json"))
    )
    image = compare.pair_image([(index, left, right)]) if mapped and matched and left and right else b""
    stacked = bool(image) and (folder / "source/details.ready").exists()
    if stacked:
        views = detail.Views(folder)
        image = detail.pair(views.source(index), views.render(rev, index))
    return {
        "bar": bars[index],
        "image": base64.b64encode(image).decode(),
        "stacked": stacked,
    }


class Pipeline:
    def __init__(self, service, folder, state, update, cancelled, lock):
        self.lock = lock
        self.service, self.folder, self.s = service, folder, state
        self.update, self.cancelled = update, cancelled
        self.deadline = time.monotonic() + limit("SECONDS", float("inf"))
        if service and getattr(service, "sources", None) is service:
            service.deadline = self.deadline
        self.choices = state["choices"]
        self.source = folder / "source"
        self.readings = {}

    def check(self):
        require(not self.cancelled.is_set(), "キャンセルしました")
        remaining = self.deadline - time.monotonic()
        require(remaining > 0, "全体の制限時間に達しました")
        return remaining

    def draw(self, root):
        self.check()
        rev = "r" + str(len(list(self.folder.glob("r[0-9]*"))))
        directory = self.folder / rev
        directory.mkdir()
        xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        plan = self.s.get("layout")
        if plan:
            write_json(directory / "layout.json", plan)
            if plan["rests"]:
                require(len(xml) <= music.BOOK_LIMIT)
                (directory / "intervals.musicxml").write_bytes(xml)
                xml = ET.tostring(layout.expand(root, plan["rests"]), encoding="utf-8", xml_declaration=True)
        require(len(xml) <= music.BOOK_LIMIT, "結合後の楽譜が64 MiBを超えました")
        (directory / "score.musicxml").write_bytes(xml)
        images = adapters.render(directory, self.choices, self.check)
        require(
            adapters.safe(directory / "score.musicxml").read_bytes() == xml,
            "書き出し中に楽譜が変更されました",
        )
        coords = (
            [] if (directory / "layout.ok").exists() else compare.map_pages(images, directory, self.check)
        )
        total = len(root.findall("part/measure"))
        if len(coords) != total and len(root.findall("part")) == 1:
            paths = sorted(
                directory.glob("print*.png"),
                key=lambda p: int(p.stem.split("-")[-1]) if "-" in p.stem else 1,
            )
            if paths and (
                (directory / "layout.ok").exists()
                or adapters.print_positions(directory, self.choices, self.check)
            ):
                coords = geometry.remap(directory, directory, paths, total, check=self.check) or coords
        if plan and plan["rests"]:
            proof.native(directory)
        write_json(directory / "map.json", coords)
        self.check()
        return rev, coords

    def first_render(self, root, issues):
        try:
            return self.draw(root)
        except adapters.ReadbackError as error:
            self.check()
            changes = recovery.disconnected_tuplets(root)
            if not changes:
                raise
            self.update(stage="声部間で切れた連符を検査し再描画", target=[i + 1 for i in changes])
            repaired = copy.deepcopy(root)
            for i, m in changes.items():
                repaired.find("part")[i] = m
            rev, coords = self.draw(repaired)
            directed.validate_native(proof.native(error.folder), proof.native(self.folder / rev), changes)
            for i, m in changes.items():
                root.find("part")[i] = m
                issues.append(
                    {
                        "index": i,
                        "boundary": True,
                        "reason": "MuseScore 再読込時に声部をまたいで逆転した連符指定を外しました。音価・声部を確認してください",
                    }
                )
            self.update(target=[])
            return rev, coords

    def prepare(self):
        with score_activity.progress(self):
            try:
                return self._prepare()
            finally:
                self.readings.clear()

    def _prepare(self):
        self.update(stage="原譜を検査")
        try:
            self.measured = None
            pages, scan = self.page_images()
            if scan and self.second_reading(pages):
                return
            root, coords, supplements, issues, aligned = batches.prepare(
                self.folder, self.s, self.check, self.update, self.readings
            )
            self.check()
            readings = None
            if (pages and len(root.findall("part")) == 1
                    and all((n.text or "1") == "1" for n in root.iter("staves"))):
                self.update(stage="原譜の記号を直接計測")
                # Too few bars were certain to build on them. Those that both readings share still settle.
                readings = self.measured if scan else self.measure_pages(pages)
        finally:
            shutil.rmtree(self.folder / "scan", ignore_errors=True)
        self.check()
        original = None
        corrected_unit = any(h.get("division_repair") for h in issues)
        if not corrected_unit and aligned and coords and len(root.findall("part")) == 1 and len(root.find("part")) == len(coords):
            self.update(stage="原譜の段割りと長休符を照合")
            original = copy.deepcopy(root)

            def read(mask, i):
                cfg = reader.available(self.service) if self.service else None
                if not cfg:
                    return None
                self.update(target=[i + 1])
                try:
                    return proof.Proof(self, cfg).rest_count(mask)
                except (reader.Incomplete, proof.Budget):
                    return None

            plan, warnings = layout.prepare(root, coords, lambda i: crop(self.source, i), read)
            self.update(layout=plan, target=[])
            issues.extend(warnings)
        bars = music.inspect(root)
        self.update(stage="MuseScore で初版を描画", measures=len(bars))
        try:
            rev, printed = self.first_render(root, issues)
        except Problem:
            self.check()
            if original is None or not (self.s.get("layout") or {}).get("rests"):
                raise
            self.update(layout=None, stage="長休符の対応が不確かなため認識時の版を保持")
            issues.append(
                {
                    "index": 0,
                    "layout": True,
                    "scope": "score",
                    "reason": "長休符の再読込を検証できません。小節数と段割りを確認してください",
                }
            )
            root = original
            rev, printed = self.first_render(root, issues)
        bars = music.inspect(root)
        issues.extend(techniques.holds(self.folder / rev, bars, self.choices, self.check))
        if len(bars) > 1 and self.s.get("layout") and not (self.folder / rev / "layout.ok").is_file():
            issues.append(
                {"index": 0, "scope": "score", "layout": True, "reason": "原譜と段ごとの小節数が一致するか確認してください"}
            )
        restored = [h["index"] for h in issues if h.get("repartitioned")]
        if restored:
            native = proof.native(self.folder / rev).findall("./Score/Staff/Measure")
            require(len(native) == len(bars), "復元後の小節数が一致しません")
            for i in restored:
                require(
                    [int(n.text) for n in native[i].findall(".//Note/pitch")]
                    == [recovery.midi_pitch(e["pitch"]) for e in bars[i]["events"]],
                    "復元後の音高・音数が一致しません",
                )
        issues += [
            {"index": i, "reason": "、".join(b["issues"]), "structure": True}
            for i, b in enumerate(bars)
            if b["issues"]
        ]
        for i in supplements:
            issues.append(
                {
                    "index": i,
                    "reason": "段末の全音符を補完しました。臨時記号・タイ・トレモロを確認してください",
                }
            )
        mapped = aligned and len(coords) == len(printed) == len(bars) and len(root.findall("part")) == 1
        if not mapped:
            issues.append(
                {
                    "index": 0,
                    "scope": "score",
                    "reason": f"比較不能　原譜の譜表区間 {len(coords)} ／ XML {len(bars)} ／ 描画 {len(printed)}。欠落や複数譜表を確認してください",
                }
            )
        self.update(
            best=rev,
            initial=rev,
            holds=issues,
            mapped=mapped,
            vision="画像校正は未実施",
            unchecked=len(bars),
            metadata=notation.metadata(root),
        )
        if corrected_unit:
            self.update(reason="音価単位を換算した候補です。自動変更を停止しました")
            return
        if self.s.get("kind") in ("pdf", "png", "jpeg"):
            from .printed import page_labels
            path = self.folder / "mapping.json"
            pages = read_json(path) if path.is_file() else []
            labels = page_labels(pages, self.s.get("page") or [p["page"] for p in pages])
            if (len(pages) > 1 and any(not p.get("navigation_read") for p in pages)
                    and any(not label[0].startswith("×") for label in labels)):
                labels = [["uncertain", 0, 0, 0]]
            if labels or (mapped and root.find(".//repeat[@direction='backward']") is not None):
                bars = self.printed_route(root, coords, labels, bars, original)
        if mapped:
            self.audit(bars, readings=readings)
        else:
            self.update(reason="小節対応が不確かなため自動変更を停止")

    def page_images(self):
        """Render the selected pages once for the direct reader. Report whether all are scans."""
        kind = self.s.get("kind")
        if kind not in ("pdf", "png", "jpeg") or not (self.folder / "input").is_file():
            return [], False
        work = self.folder / "scan"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir()
        pages, scan = [], True
        try:
            numbers = adapters.decode(self.folder, "plan", self.s["pages"], self.check) if kind == "pdf" else [1]
            self.update(stage="原譜を画像化", page=numbers)
            for number in numbers:
                self.check()
                place = work / f"p{number}"
                place.mkdir()
                row = adapters.decode(
                    place, kind, str(number) if kind == "pdf" else "", self.check, self.folder / "input"
                )[0]
                scan = scan and bool(row.get("scanned"))
                empty, _ = paper.inspect(adapters.load(place / "p0.png"))
                if not empty:
                    pages.append({"number": number, "path": place / "p0.png", "row": row})
        except (Problem, OSError, KeyError, IndexError):
            # The ordinary route reports an unreadable input with its own reason.
            self.check()
            return [], False
        return pages, scan and bool(pages)

    def measure_pages(self, pages):
        return clear_score.read_pages([p["path"] for p in pages], self.folder / "scan", self.check)

    def second_reading(self, pages):
        """Build a scanned score from the direct reading, with Audiveris as its independent check.

        A copied-out part is unreadable for Audiveris, so it is not run there. False leaves
        the ordinary route: several staves, or pictures in which too few bars can be measured.
        """
        self.update(stage="原譜の記号を直接計測")
        readings = self.measure_pages(pages)
        # A page without any staff is a cover. One that failed to read is not.
        kept = [(p, r) for p, r in zip(pages, readings) if r is None or r["bars"]]
        pages, readings = [p for p, _ in kept], [r for _, r in kept]
        self.measured = readings
        if not clear_score.readable(readings):
            return False
        recognized, warnings = None, []
        if not clear_score.handwritten(readings):
            self.update(stage="Audiveris で認識して照合")
            try:
                recognized, _, _, warnings, _ = batches.prepare(
                    self.folder, self.s, self.check, self.update, self.readings, repair=False
                )
            except Problem:
                self.check()
            if any(h.get("division_repair") for h in warnings):
                recognized = None  # its note values were rescaled: not an independent check
        result = clear_score.combine(readings, recognized)
        if result is None:
            # The ordinary route recognizes again, with the repairs that this comparison left out.
            shutil.rmtree(self.source, ignore_errors=True)
            shutil.rmtree(self.folder.parent / "segments", ignore_errors=True)
            self.update(measures=0, completed_pages=0, skipped=[])
            return False
        numbers = self.s["page"]
        images, listed = [p["path"] for p in pages], [p["number"] for p in pages]
        order = {number: i for i, number in enumerate(numbers, 1)}
        self.source.mkdir(exist_ok=True)

        def place(coords):
            clear_score.crops(images, coords, self.source, self.check)
            write_json(self.source / "map.json", [dict(c, page=order[listed[c["page"] - 1]]) for c in coords])

        root, coords, rests = result["root"], result["coords"], result["rests"]
        checked, issues, places = result["checked"], result["holds"], result["places"]
        place(coords)
        if recognized is None or not (self.folder / "mapping.json").is_file():
            write_json(self.folder / "mapping.json", [p["row"] for p in pages])
            (self.folder / "recognized.musicxml").write_bytes(
                ET.tostring(root, encoding="utf-8", xml_declaration=True)
            )
        self.update(
            stage="MuseScore で初版を描画",
            layout=clear_score.layout_plan(coords, rests),
            measures=len(coords),
            completed_pages=len(numbers),
            skipped=[n for n in numbers if n not in listed],
            span=[],
            target=[],
        )
        try:
            rev, _ = self.draw(root)
        except Problem:
            self.check()
            # Without a native long rest or line plan, every silent bar gets its own address.
            positions = layout.spans(len(coords), rests)
            root = layout.expand(root, rests)
            coords = [c for c, (_, n) in zip(coords, positions) for _ in range(n)]
            place(coords)
            checked = [start + k + 1 for i, (start, n) in enumerate(positions) if i + 1 in checked for k in range(n)]
            issues = [dict(h, index=positions[h["index"]][0]) for h in issues]
            places = [p for p, (_, n) in zip(result["places"], positions) for _ in range(n)]
            self.update(layout=None, measures=len(coords))
            try:
                rev, _ = self.draw(root)
            except Problem:
                self.check()
                self.update(layout=None, measures=0, completed_pages=0, skipped=[])
                shutil.rmtree(self.source, ignore_errors=True)
                shutil.rmtree(self.folder.parent / "segments", ignore_errors=True)
                return False
        bars = music.inspect(root)
        held = {h["index"] for h in issues}
        for i, bar in enumerate(bars):
            faults = [text for text in bar["issues"] if text != "長休符の小節数"]
            if faults and i not in held:
                issues.append({"index": i, "reason": "、".join(faults), "structure": True})
                held.add(i)
        for h in warnings:
            i = result["pairs"].get(h["index"]) if h.get("reason") == batches.MOVEMENT and recognized is not None else None
            if i is not None:
                i = i if self.s.get("layout") else layout.spans(len(result["coords"]), rests)[i][0]
                issues.append({"index": i, "reason": h["reason"], "boundary": True})
                held.add(i)
        first = pages[0]
        if first["number"] == 1 and coords and coords[0]["page"] == 1:
            scan_part.check_label(first["row"], coords[0]["box"], first["path"], self.check)
        write_json(self.folder / "mapping.json", [p["row"] for p in pages])
        if any(p["row"].get("navigation") for p in pages):
            issues.append({"index": 0, "scope": "score", "deferred": True, "structure": True,
                           "reason": clear_score.NAVIGATION})
        mapping = read_json(self.folder / "mapping.json")
        for i, reason in staff_context.label_holds(root, mapping, read_json(self.source / "map.json"), self.check):
            issues.append({"index": i, "reason": reason})
            held.add(i)
        checked = [n for n in checked if n - 1 not in held]
        clear_score.keep_pages(
            self.folder,
            images,
            [p["row"] for p in pages],
            coords,
            places,
            self.s["skipped"],
            self.s["fingerprint"],
        )
        write_json(self.folder / "mapping.json", [p["row"] for p in pages])
        shutil.rmtree(self.folder / "scan", ignore_errors=True)
        self.update(
            best=rev,
            initial=rev,
            holds=issues,
            mapped=len(bars) == len(coords),
            checked=checked,
            unchecked=len(bars) - len(checked),
            notes_audited=True,
            metadata=notation.metadata(root),
            vision=f"原譜の直接計測 {len(checked)}区間",
            reason="照合終了" if len(checked) == len(bars) else f"要確認 {len(bars) - len(checked)}区間",
        )
        return True

    def printed_route(self, root, coords, labels, bars, original):
        from . import printed

        pending = {"index": 0, "scope": "score", "deferred": True, "structure": True,
                   "reason": "原譜の反復と移動標識を確認してください"}
        moves = any(not label[0].startswith("×") for label in labels)
        if moves and (self.s.get("skipped") or (self.s.get("page") or [1])[0] != 1
                      or any(h.get("boundary") and not h.get("deferred") for h in self.s["holds"])):
            self.update(holds=self.s["holds"] + [pending])
            return bars
        if (not self.s["mapped"] or original is None or not printed.aligned(original, coords)
                or (self.s.get("layout") or {}).get("rests")
                or any(h.get("repartitioned") or h.get("scope") == "score" for h in self.s["holds"])):
            self.update(holds=self.s["holds"] + [pending])
            return bars
        proposed = copy.deepcopy(root)

        def read_bar(i):
            self.check()
            return crop(self.source, i)

        notes = printed.recover(proposed, coords, labels, read_bar)
        holds = self.s["holds"] + [{"index": i, "reason": why, "deferred": True, "structure": True}
                                   for i, why in notes]
        self.update(holds=holds)
        changed = {i: m for i, m in enumerate(proposed.find("part"))
                   if ET.tostring(m) != ET.tostring(root.find("part")[i])}
        if not changed:
            return bars
        self.update(stage="反復回数と移動標識を再描画して照合")
        try:
            candidate = self.validated_render(proposed, set(changed))
            before = proof.native(self.folder / self.s["best"])
            after = proof.native(self.folder / candidate)
            directed.validate_native(before, after, changed)
            printed.validate_marks(changed, after)
            updated = music.inspect(proposed)
        except (ValueError, OSError, ET.ParseError, zipfile.BadZipFile, Problem):
            self.check()
            self.update(holds=holds + [pending])
            return bars
        reasons = {i: [reason for j, reason in notes if i == j] for i in changed}
        self.accept(candidate, min(changed), {"recovered": reasons, "navigation": True}, False, holds)
        return updated

    def features(self, rev, bars):
        result = []
        for i, bar in enumerate(bars):
            self.check()
            a = compare.feature(crop(self.source, i), bar)
            b = compare.feature(crop(self.folder / rev, i), bar)
            result.append((a, b))
        return result

    def recover(self, bars, *, new_import=False):
        """Audit even when the model is offline. Commit the checked repair as an undoable revision."""
        rev = self.s["best"]
        if not (self.folder / rev / "score.mscz").is_file() or not (self.folder.parent / "segments").is_dir():
            return bars
        self.update(stage="原譜の符頭と書き出した音数を照合")
        root = score(self.folder / rev)
        holds = [h for h in self.s["holds"] if h.get("deferred") or not h.get("gap")]
        gaps = {}

        def remaining():
            seen = {(h["index"], h["reason"]) for h in holds}
            return holds + [
                {"index": i, "reason": v, "gap": True} for i, v in gaps.items() if (i, v) not in seen
            ]

        try:

            def confirm(i):
                cfg = reader.available(self.service) if self.service else None
                if not cfg:
                    return False
                self.update(stage="Qwen で連符の数字を再確認", target=[i + 1])
                reviewer = proof.Proof(self, cfg)
                im = crop(self.source, i)
                try:
                    return all(
                        reviewer.ask(reader.tuplet(view))["count"] == "3" for view in (im, proof.enlarged(im))
                    )
                except (proof.Budget, reader.Incomplete):
                    return False

            returns = {}
            changes, gaps = recovery.plan(self.folder, self.s, root, self.check, self.update, confirm, self.readings,
                                          new_import=new_import, returns=returns)
            prior = proof.native(self.folder / rev)
            native_bars = prior.findall("./Score/Staff/Measure")
            require(len(native_bars) == len(bars), "MSCZ の小節対応を確認できません")
            for i, (m, bar) in enumerate(zip(native_bars, bars)):
                count = len(m.findall(".//Note/pitch"))
                xml = sum(e["pitch"] != "rest" for e in bar["events"])
                if count < xml:
                    gaps[i] = f"書き出しで音抜けの疑い　MusicXML {xml} ／ MSCZ {count} 音"
            tried = self.s.get("tried", 0)
            if changes and tried < limit("CANDIDATES", float("inf")):
                if returns:
                    require(set(returns) == set(changes))
                    prior_holds = copy.deepcopy(self.s["holds"])
                    revision_id = self.comparison_id(min(returns), None, also=returns)
                self.update(
                    stage="音符を補完して再描画", tried=tried + 1, target=[i + 1 for i in sorted(changes)]
                )
                part = root.find("part")
                for i, m in changes.items():
                    part[i] = m
                updated = music.inspect(root)
                require(all(u == bars[i] for i, u in enumerate(updated) if i not in changes))
                require(
                    all(
                        not set(updated[i]["issues"]) - set(bars[i]["issues"])
                        for i in changes
                        if updated[i]["meter"] == bars[i]["meter"]
                        or len(updated[i]["events"]) > len(bars[i]["events"])
                    ),
                    "音符補完後に拍数が一致しません",
                )
                if returns:
                    candidate, reviews, stamp = self.validated_render(root, set(changes), clef_review=True)
                else:
                    candidate = self.validated_render(root, set(changes))
                rendered = proof.native(self.folder / candidate)
                recovery.verify(prior, rendered, changes)
                labels = {}
                if returns:
                    native_after = rendered.findall("./Score/Staff/Measure")
                    for i in sorted(returns):
                        labels[i] = clef_return.verify(
                            native_after[i], updated[i], bars[i], crop(self.source, i),
                            crop(self.folder / candidate, i), returns[i],
                        )
                    self.verify_original()
                    if (self.s["best"] != rev or self.s.get("history") or self.s.get("checked")
                            or prior_holds != self.s["holds"] or self.s.get("previous_review")
                            or revision_id != self.comparison_id(min(returns), None, also=returns)):
                        self.update(target=[], reason="拍子の照合中に対象版または保留内容が変わりました")
                        return bars
                holds = [
                    h
                    for h in holds
                    if h.get("deferred") or h["index"] not in changes or not h.get("structure")
                ]
                for i in sorted(changes):
                    if i in returns:
                        gaps.pop(i, None)
                        holds.append({"index": i, "deferred": True,
                                      "reason": "音部記号と拍子の切替候補です。原譜の音高・拍数・移調を確認してください"})
                        continue
                    added = recovery.additions(bars[i], updated[i])
                    if changes[i].find("note/grace") is not None:
                        grace.verify(native_bars[i], rendered.findall("./Score/Staff/Measure")[i],
                                     bars[i], updated[i], crop(self.source, i), crop(self.folder / candidate, i))
                        added = ["斜線付き前打音 " + updated[i]["events"][0]["pitch"]]
                        holds.append({"index": i, "deferred": True,
                                      "reason": "前打音を補いました。斜線・音高・拍数を原譜と確認してください"})
                    if (len(bars[i]["events"]) == 4 and len(updated[i]["events"]) == 5
                            and changes[i].find("backup") is not None and not bars[i]["complex"]
                            and changes[i].findall("note")[-1].findtext("type") == "whole"):
                        recovery.verify_bass(changes[i], rendered.findall("./Score/Staff/Measure")[i],
                                             bars[i], crop(self.source, i), crop(self.folder / candidate, i))
                        holds.append({"index": i, "deferred": True,
                                      "reason": "下の声部の全音符を補いました。声部・音高・音価を原譜と確認してください"})
                    if added:
                        if len(updated[i]["events"]) > len(bars[i]["events"]):
                            gaps.pop(i, None)
                        labels[i] = added
                    if updated[i]["issues"]:
                        holds.append(
                            {"index": i, "structure": True, "reason": "、".join(updated[i]["issues"])}
                        )
                require(labels)
                if returns:
                    require(stamp == self.clef_candidate_id(candidate, returns), "照合後の候補が変わりました")
                self.accept(candidate, min(labels), {"recovered": labels}, False, remaining(),
                            reviews=reviews if returns else None)
                checked = [n for n in self.s["checked"] if n - 1 not in changes]
                self.update(checked=checked, unchecked=len(bars) - len(checked), pending=[])
                return updated
        except (
            ValueError,
            ArithmeticError,
            TypeError,
            OSError,
            KeyError,
            IndexError,
            ET.ParseError,
            zipfile.BadZipFile,
        ) as exc:
            self.check()
            why = str(exc) if isinstance(exc, Problem) else "音符の照合を完了できません"
            holds.append({"index": 0, "scope": "score", "reason": why, "gap": True})
        self.update(holds=remaining(), target=[])
        return bars

    def recheck_techniques(self, bars):
        if not any(b.get("playing") for b in bars):
            return
        holds = list(self.s["holds"])
        known = {(h["index"], h["reason"]) for h in holds if h.get("technical")}
        holds.extend(h for h in techniques.holds(self.folder / self.s["best"], bars, self.choices, self.check)
                     if (h["index"], h["reason"]) not in known)
        blocked = {h["index"]+1 for h in holds if h.get("technical")}
        checked = [n for n in self.s.get("checked", []) if n not in blocked]
        self.update(holds=holds, checked=checked, unchecked=len(bars)-len(checked))

    def recheck_expressions(self):
        holds = list(self.s["holds"])
        known = {(h["index"], h["reason"]) for h in holds if h.get("expression")}
        for item in expression.holds(self.folder, self.s, self.check):
            key = item["index"], item["reason"]
            if key not in known:
                holds.append(item)
                known.add(key)
        blocked = {h["index"] + 1 for h in holds if h.get("expression")}
        if blocked:
            checked = [n for n in self.s.get("checked", []) if n not in blocked]
            self.update(holds=holds, checked=checked, unchecked=self.s["measures"]-len(checked))

    def audit(self, bars, *, resumed=False, readings=None):
        if any(h.get("division_repair") for h in self.s.get("holds", ())):
            self.update(holds=self.clear_offers(), reason="音価単位を換算した候補です。自動変更を停止しました")
            return
        if resumed:
            self.recheck_techniques(bars)
        if not self.s.get("notes_audited"):
            # Recognizing pages again at two more sizes only helps bars that are still in doubt.
            if not readings or len(clear_score.confirmed(readings, score(self.folder / self.s["best"]))) < len(bars):
                bars = self.recover(bars, new_import=not resumed)
            self.update(notes_audited=True)
        self.recheck_expressions()
        fresh = not resumed and not any(self.s.get(key) for key in (
            "calls", "survey_rev", "pending", "checked", "history", "holds", "rejected", "previous_review"
        )) and self.s.get("operation") not in ("resume", "recheck")
        # On resume, require a fresh independent model reading for a
        # previously offered pitch before allowing the user to act on it.
        self.update(holds=self.clear_offers())
        rev = self.s["best"]
        # A repair may have changed a bar: compare the current edition.
        agreed = clear_score.confirmed(readings, score(self.folder / rev)) if readings else ()
        if agreed and not self.s.get("checked"):
            held = {h["index"] for h in self.s["holds"]}
            sure = sorted(i + 1 for i in agreed if i < len(bars) and i not in held and not bars[i]["issues"])
            self.update(checked=sure, unchecked=len(bars) - len(sure))
        if self.service and self.s["calls"] < limit("INFERENCES", float("inf")) and (self.folder / rev / "score.mscz").exists():
            cfg = reader.available(self.service)
            if cfg:
                proof.Proof(self, cfg).run(bars)
                return
        features = self.features(rev, bars)
        order = sorted(
            range(len(bars)),
            key=lambda i: not (bars[i]["issues"] or features[i][0] != features[i][1]),
        )
        proposals = {}
        offline_sharps = {}
        octave = {i for i in order if compare.octave_delta(bars[i], *features[i])}
        timed = {i for i in order if bars[i].get("rhythm_check")}
        advisory = timed | {i for i in order if compare.advisory_delta(bars[i], *features[i])}
        targeted = octave | advisory
        # Geometry alone may still be used by a fresh, offline job. Never
        # downgrade a model-assisted check on disagreement or resumption.
        assisted = self.service is not None or not fresh
        holds = list(self.s["holds"])
        for i in order:
            original, drawn = features[i]
            if i + 1 in self.s["checked"]:
                continue
            if (not original or not drawn) and not bars[i]["issues"]:
                holds.append({"index": i, "reason": "記号の対応を確定できません", "fallback": True})
            elif original and drawn and original != drawn:
                holds.append({"index": i, "reason": "原譜と描画で記号の位置または形が異なります"})
            if i in targeted and assisted:
                continue
            for n, action, before, after, why in compare.evidence(bars[i], original, drawn):
                if action == "set_duration":
                    continue
                candidate = review.propose(bars[i], rev, bars[i]["events"][n], action, before, after, why)
                if action == "set_alter":
                    if fresh and len(bars[i]["events"]) == 1:
                        offline_sharps[i] = candidate
                else:
                    proposals[i] = candidate
        seen = {(h["index"], h["reason"]) for h in self.s["holds"]}
        extra = [h for h in holds[len(self.s["holds"]) :] if (h["index"], h["reason"]) not in seen]
        self.update(stage="原譜と描画を照合", holds=self.s["holds"] + extra)
        # Save the model's untrusted deltas with the exact revision. Resume only unvisited bars.
        evaluated = sorted(set(self.s.get("checked", [])))
        errors = []
        # No pitch or duration from a previous run can bypass a new visual check.
        remaining = set(range(len(bars))) - {n - 1 for n in evaluated}
        # A structural contradiction needs a human check, not a model call.
        blocked = {i for i in remaining if techniques.hold(bars[i])}
        blocked.update(h["index"] for h in self.s["holds"] if h.get("technical") or h.get("expression"))
        remaining.difference_update(blocked)
        priorities = {index: n for n, index in enumerate(order)}
        groups = [
            [j for j in range(i, min(i + 4, len(bars))) if j in remaining] for i in range(0, len(bars), 4)
        ]
        # Split out visually isolated candidates. One image call per group, still
        # subject to the same per-job inference cap, cancellation and resume ledger.
        focused = remaining & targeted
        groups = [[i for i in group if i not in focused] for group in groups]
        groups.extend([i] for i in sorted(focused))
        groups = sorted(
            filter(bool, groups),
            key=lambda group: min(priorities[i] for i in group),
            reverse=True,
        )
        unavailable = False
        while groups:
            indices = groups.pop()
            if self.s["calls"] >= limit("INFERENCES", float("inf")):
                errors.append("推論回数上限")
                break
            self.check()
            self.update(stage="Qwen 画像校正", target=[i + 1 for i in indices], vision="照合中")
            try:
                pairs = [(i, crop(self.source, i), crop(self.folder / rev, i)) for i in indices]
                suggested, error = review.infer(self.service, pairs, bars, rev, self.check)
            except (OSError, ValueError, TypeError, IndexError, KeyError, AttributeError, RecursionError):
                self.check()
                suggested, error = [], "照合結果を取得できません"
            self.check()
            if error in ("モデル未接続", "画像非対応"):
                if error == "モデル未接続" and not self.s["calls"] and not errors:
                    proposals.update(offline_sharps)
                errors.append(error)
                break
            if error:
                overflow = error in ("入力枠不足", "小節情報が入力枠を超過")
                if (overflow or error.startswith("比較画像")) and len(indices) > 1:
                    mid = len(indices) // 2
                    groups.extend([indices[mid:], indices[:mid]])
                    continue
                if not overflow:
                    self.update(calls=self.s["calls"] + 1)
                if error == "推論失敗" and not unavailable and self.s["calls"] < limit("INFERENCES", float("inf")):
                    unavailable = True
                    groups.append(indices)
                    continue
                errors.append(error)
                failed = [{"index": i, "reason": error, "retry": True} for i in indices]
                self.update(holds=self.s["holds"] + [h for h in failed if h not in self.s["holds"]])
                if error.startswith("提案"):
                    self.update(rejected=self.s.get("rejected", []) + failed)
                if error == "推論失敗":
                    break
                continue
            unavailable = False
            uncertain = {i: reason for i in indices if (reason := compare.uncertainty(bars[i], *features[i]))}
            for i in timed.intersection(indices):
                uncertain.setdefault(i, "音価候補は原譜で確認してください")
            evaluated = sorted(set(evaluated) | {i + 1 for i in indices if i not in uncertain})
            for i, p in suggested:
                if i not in targeted and p["action"] in ("set_pitch", "set_alter"):
                    row = {"index": i, "reason": "対象音の確認が必要なため音高の自動補正を保留します"}
                    self.update(rejected=self.s["rejected"] + [row], holds=self.s["holds"] + [row])
                else:
                    proposals.setdefault(i, p)
            self.update(
                calls=self.s["calls"] + 1,
                holds=[
                    h for h in self.s["holds"]
                    if h["index"] not in indices or h.get("deferred") or not h.get("retry")
                ] + [{"index": i, "reason": why, "retry": True} for i, why in uncertain.items()],
                checked=evaluated,
                unchecked=len(bars) - len(evaluated),
                survey_rev=rev,
                pending=list(proposals.items()),
            )
        if self.service is None:
            proposals.update(offline_sharps)
        label = "Qwen 画像校正 " + str(len(evaluated)) + "件" if evaluated else "比較成立なし"
        self.update(
            vision=label,
            target=[],
        )
        # A model suggestion for an old revision must never be replayed on a changed bar.
        for i, p in list(proposals.items())[: limit("CANDIDATES", len(proposals))]:
            self.check()
            if i in blocked:
                continue
            if i in advisory and assisted:
                self.offer(i, p)
                continue
            current = music.inspect(score(self.folder / self.s["best"]))
            if p["revision"] != self.s["best"]:
                if current[i] != bars[i]:
                    continue
                a = features[i][0]
                b = compare.feature(crop(self.folder / self.s["best"], i), current[i])
                matches = [
                    e
                    for e in compare.evidence(current[i], a, b)
                    if current[i]["events"][e[0]]["event_id"] == p["event_id"] and e[1] == p["action"]
                ]
                if not matches:
                    self.update(
                        holds=self.s["holds"]
                        + [
                            {
                                "index": i,
                                "reason": "別の版での提案です。再確認してください",
                            }
                        ]
                    )
                    continue
                p = dict(p, revision=self.s["best"])
            try:
                self.change(i, p, False)
            except (Problem, OSError, ValueError) as exc:
                self.check()
                self.reject(
                    i,
                    p,
                    str(exc) if isinstance(exc, Problem) else "候補を描画できません",
                )
        remaining = len(bars) - len(self.s.get("checked", []))
        reason = "候補数上限" if len(proposals) > limit("CANDIDATES", len(proposals)) else "照合終了"
        if remaining:
            reason = (errors[-1] if errors else "変更後の再照合が必要です") + f"（未評価 {remaining} 区間）"
            label = f"Qwen 画像校正　現行版で比較成立 {len(bars) - remaining} 区間"
        self.update(pending=[], unchecked=remaining, reason=reason, vision=label, target=[])

    def comparison_id(self, i, proposal, *, also=()):
        """Bind one local suggestion to both crops, its edition and exact event."""
        root = self.folder / self.s["best"]
        values = [self.s["fingerprint"], i, proposal]
        required = [self.source / f"bar{i}.png", root / f"bar{i}.png", root / "score.musicxml"]
        for j in sorted(also):
            if j != i:
                values.append(j)
                required.extend([self.source / f"bar{j}.png", root / f"bar{j}.png"])
        optional = [root / "intervals.musicxml"]
        if i and self.s.get("kind") == "pdf":
            optional.extend((self.folder / "mapping.json", self.source / "map.json"))
        for file in required + optional:
            if file in optional and not file.exists():
                values.append(None)
                continue
            with adapters.safe(file).open("rb") as stream:
                values.append(hashlib.file_digest(stream, "sha256").hexdigest())
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()

    def offer(self, i, p):
        """A new local comparison is never permission to edit or rebase."""
        if self.protected_duration(i):
            row = {"index": i, "reason": "手修正または保留があるため変更しません", "retry": True}
        elif self.s["best"] != p["revision"]:
            row = {"index": i, "reason": "版が変わったため候補を再確認してください", "retry": True}
        else:
            title = "音価" if p["action"] == "set_duration" else "音高"
            row = {"index": i, "reason": title+"候補を原譜と確認してください", "proposal": p,
                   "advisory": self.comparison_id(i, p)}
        if row not in self.s["holds"]:
            self.update(holds=self.s["holds"] + [row])

    def reject(self, i, p, reason):
        self.update(
            rejected=self.s["rejected"] + [{"index": i, "reason": reason}],
            holds=self.s["holds"] + [{"index": i, "reason": reason, "proposal": p}],
        )

    def clef_candidate_id(self, revision, indices):
        folder = self.folder / revision
        files = ['score.musicxml', 'score.mscz'] + [f'bar{i}.png' for i in sorted(indices)]
        digests = []
        for name in files:
            self.check()
            with adapters.safe(folder / name).open("rb") as stream:
                digests.append(hashlib.file_digest(stream, "sha256").digest())
        return tuple(digests)

    def validated_render(self, new, index, *, clef_review=False):
        before = score(self.folder / self.s["best"])
        bars = music.inspect(new)
        if techniques.present(before) or any(b.get("playing") for b in bars):
            techniques.guard(music.inspect(before), bars)
        candidate, coords = self.draw(new)
        if clef_review:
            stamp = self.clef_candidate_id(candidate, index)
        if (self.folder / self.s["best"] / "layout.ok").exists():
            require((self.folder / candidate / "layout.ok").exists(), "再描画で原譜の段割りが変わりました")
        actual = score(self.folder / candidate)
        require(
            ET.tostring(actual) == ET.tostring(new) and len(coords) == len(bars) and self.s["mapped"],
            "対象外の変更または小節対応の不一致",
        )
        targets = index if isinstance(index, set) else {index}
        reviews = expression.guard(self.folder, self.s, self.check, candidate, targets, clef_review=clef_review)
        if any(b.get("playing") for b in bars):
            changes = techniques.readback(self.folder / candidate, bars, self.choices, self.check)
            known = {h["index"]: h["reason"] for h in self.s["holds"] if h.get("technical")}
            require(all(i not in targets and known.get(i) == reason for i, reason in changes.items()),
                    "再描画で奏法・調弦を照合できません")
        if (self.folder / self.s["best"] / "score.mscz").is_file() and not isinstance(index, set):
            recovery.guard(
                proof.native(self.folder / self.s["best"]), proof.native(self.folder / candidate), index
            )
        old_features = self.features(self.s["best"], bars)
        new_features = self.features(candidate, bars)
        for j, (before, after) in enumerate(zip(old_features, new_features)):
            if j not in targets and before[1] is not None:
                require(after[1] == before[1], "対象外の記号が変化しました")
        return (candidate, reviews, stamp) if clef_review else candidate

    def protected_duration(self, i):
        """This edit-history check applies to pitch and accidental offers too."""
        for h in self.s.get("history", []):
            affected = h.get("proposal", {}).get("directed", {})
            if h.get("manual") and (h.get("index") == i or i in affected or str(i) in affected):
                return True
        return any(h.get("deferred") and (h.get("index") == i or h.get("scope") == "score")
                   for h in self.s["holds"])

    def clear_offers(self, *, remaining=None):
        """Invalidate stale suggestions, never a user's decision to defer."""
        holds = []
        for h in self.s["holds"] if remaining is None else remaining:
            if not h.get("advisory") and h.get("proposal", {}).get("action") != "set_duration":
                holds.append(h)
            elif h.get("deferred"):
                holds.append({"index": h["index"], "reason": "本人が保留した候補です", "deferred": True})
            elif remaining is not None:
                holds.append({"index": h["index"], "reason": "版変更のため候補を再確認してください", "retry": True})
        return holds

    def verify_offer(self, i, p, advisory):
        require(not self.protected_duration(i), "手修正または保留のある小節です")
        require(any(h.get("index") == i and h.get("proposal") == p and h.get("advisory") == advisory
                    for h in self.s["holds"]), "候補は取り下げられています")
        require(p["revision"] == self.s["best"] and advisory == self.comparison_id(i, p),
                "候補または比較対象が変わっています")
        self.verify_original()

    def verify_original(self):
        from . import signature

        for path in (self.folder.parent / "original", self.folder / "input"):
            with adapters.safe(path).open("rb") as saved:
                value = hashlib.file_digest(saved, lambda: signature(self.s["kind"], self.s["pages"]))
                require(value.hexdigest() == self.s["fingerprint"], "保存された原譜が変わっています")

    def reference_crop(self, root, i):
        image = crop(self.source, i)
        if i and root.findall("part/measure")[i-1].find(
                "barline/repeat[@direction='backward'][@times='8']") is not None:
            return proof.reference_image(image, i, proof.verified_tails(self.folder, self.s), root)
        return image

    def change(self, i, p, manual, *, advisory=None):
        rev = self.s["best"]
        require(not any(h.get("expression") and h["index"] == i for h in self.s["holds"]),
                "原譜の記号と再描画を確認してください")
        require(p["revision"] == rev, "古い版の提案です")
        timing = p["action"] == "set_duration"
        require(not timing or (manual and advisory is not None), "音価は再照合後に個別に採用してください")
        if manual and advisory is None:
            # Only a correction explicitly entered by the user has no
            # comparison fingerprint. Old model offers need a new survey.
            require(p["action"] == "set_pitch" and p.get("evidence") == "本人の指定"
                    and any(h.get("index") == i and h.get("proposal") == p
                            and h.get("reason") == "本人の修正候補" and not h.get("deferred")
                            for h in self.s["holds"]), "旧候補を原譜と再照合してください")
        if advisory is not None:
            require(manual)
            self.verify_offer(i, p, advisory)
        root = score(self.folder / rev)
        bars = music.inspect(root)
        bar = bars[i]
        if not manual and self.service is not None and p["action"] == "set_pitch":
            # An independently confirmed octave is still a suggestion.
            # Keep this common boundary for both survey and grouped review.
            original = compare.feature(self.reference_crop(root, i), bar)
            drawn = compare.feature(crop(self.folder / rev, i), bar)
            delta = compare.octave_delta(bar, original, drawn)
            require(delta and bar["events"][delta[0]]["event_id"] == p["event_id"]
                    and delta[1:4] == (p["action"], p["before"], p["after"]),
                    "オクターブと対象音の対応を確認できません")
            self.offer(i, p)
            return
        new = music.apply(root, bars, i, p, unmarked=advisory is not None and not timing)
        self.update(stage="候補を再描画", target=[i + 1])
        candidate = self.validated_render(new, i)
        actual = music.inspect(new)
        original = self.reference_crop(root, i) if not manual or advisory is not None else crop(self.source, i)
        source = compare.feature(original, bar)
        drawn = compare.feature(crop(self.folder / rev, i), bar)
        changed = compare.feature(crop(self.folder / candidate, i), actual[i])
        verified = any(
            bar["events"][n]["event_id"] == p["event_id"]
            and p["action"] == action
            and str(p["after"]) == after
            for n, action, _, after, _ in compare.evidence(bar, source, drawn)
        )
        if advisory is not None and timing:
            change = rhythm.delta(bar, original, crop(self.folder / rev, i))
            require(change and bar["events"][change[0]]["event_id"] == p["event_id"]
                    and change[1:3] == (p["before"], p["after"]), "音価と原譜の対応を確認できません")
            result = rhythm.read(crop(self.folder / candidate, i), actual[i])
            require(result and result[0] == rhythm.read(original, bar)[0]
                    and result[0] == [e["duration"] for e in actual[i]["events"]]
                    and actual[i]["end"] == actual[i]["expected"] and not actual[i]["issues"],
                    "再描画と原譜の音価が一致しません")
            for version, expected in ((rev, bar), (candidate, actual[i])):
                measures = proof.native(self.folder / version).findall("./Score/Staff/Measure")
                require(len(measures) == len(bars))
                rhythm.verify_native(measures[i], expected)
            self.verify_offer(i, p, advisory)
        elif advisory is not None:
            delta = compare.advisory_delta(bar, source, drawn) or compare.octave_delta(bar, source, drawn)
            verified = (delta and bar["events"][delta[0]]["event_id"] == p["event_id"]
                        and delta[1:4] == (p["action"], p["before"], p["after"]))
        if not timing and verified and (advisory is not None or (not manual and p["action"] == "set_pitch")):
            # A successful export alone says nothing about the pitches imported by Studio.
            for version, expected in ((rev, bar), (candidate, actual[i])):
                native = proof.native(self.folder / version)
                measure = native.findall("./Score/Staff/Measure")[i]
                if measure.findall(".//Note/pitch"):
                    heard = [n.text for n in measure.findall(".//Note/pitch")]
                    verified &= heard == [str(recovery.midi_pitch(e["pitch"])) for e in expected["events"]]
                else:
                    verified = False
        if advisory is not None and not timing:
            require(verified and source == changed and source != drawn and not actual[i]["issues"],
                    "音高候補と再描画の一致を確認できません")
            self.verify_offer(i, p, advisory)
        if not manual and not (
            verified and source == changed and source != drawn and not actual[i]["issues"]
        ):
            self.reject(i, p, "独立した画像根拠または改善を確認できません")
            return
        holds = [
            h
            for h in self.s["holds"]
            if h["index"] != i or h.get("deferred") or h.get("proposal") != p
        ]
        self.accept(candidate, i, p, manual, holds)

    def accept(self, candidate, i, p, manual, holds, *, reviews=None):
        self.check()
        prior_holds = self.s["holds"]
        if reviews is not None:
            require(not manual and p.get("recovered") and not self.s["history"])

            def with_review(items, warnings):
                merged = list(items)
                seen = {(h["index"], h["reason"]) for h in items if h.get("expression")}
                for item in warnings:
                    key = item["index"], item["reason"]
                    if key not in seen:
                        merged.append(item)
                        seen.add(key)
                return merged

            # Save both sets in the same revision update. A later mapping
            # read can fail, and undo must restore a protected source too.
            prior_holds = with_review(prior_holds, reviews[0])
            holds = with_review(holds, reviews[1])
        rev = self.s["best"]
        history = self.s["history"] + [
            {
                "rev": rev,
                "holds": prior_holds,
                "index": i,
                "proposal": p,
                "manual": manual,
            }
        ]
        affected = p.get("directed") or p.get("recovered") or ([] if i is None else [i])
        changed = {int(index) + 1 for index in affected}
        require(not any(h.get("expression") and h["index"] + 1 in changed for h in self.s["holds"]),
                "原譜の記号と再描画を確認してください")
        checked = [n for n in self.s.get("checked", []) if n not in changed]
        # Never expose a previous edition's suggestion as an actionable item.
        holds = self.clear_offers(remaining=holds)
        self.update(
            checked=checked,
            unchecked=self.s["measures"] - len(checked),
            best=candidate,
            focus=None,
            history=history,
            holds=holds,
            target=[],
            stage="変更を採用",
            metadata=notation.metadata(score(self.folder / candidate)),
        )

    def work(self, operation, item=None):
        self.check()
        if operation in ("focus", "focus_accept", "apply"):
            self.recheck_expressions()
        if operation in ("focus", "focus_accept", "apply", "recheck"):
            require(not any(h.get("division_repair") for h in self.s.get("holds", ())),
                    "換算後の音価を原譜と確認し、換算の保留をすべて解消してください")
        if operation == "start":
            self.prepare()
        elif operation == "focus":
            require(self.s["mapped"], "原譜との位置対応を確認できません")
            item = directed.selection(item, self.s["measures"])
            cfg = reader.available(self.service)
            require(cfg, "画像対応のローカルモデルを起動してください")
            self.update(focus=None, calls=0, tried=0, stage="指定範囲を準備")
            try:
                directed.Directed(self, cfg, item).run_range()
            except proof.Budget as exc:
                self.update(reason=str(exc) + "。指定範囲の変更は採用していません")
        elif operation == "focus_accept":
            directed.approve(self)
        elif operation == "recheck":
            cfg = reader.available(self.service)
            require(cfg, "画像対応のローカルモデルを起動してください")
            bars = music.inspect(score(self.folder / self.s["best"]))
            holds = [
                h
                for h in self.clear_offers()
                if (h.get("layout")
                or h.get("boundary")
                or h.get("deferred")
                or h.get("proposal")
                or "補完" in h["reason"])
            ]
            holds.extend(
                {"index": i, "reason": "、".join(b["issues"]), "structure": True}
                for i, b in enumerate(bars)
                if b["issues"]
            )
            self.update(
                previous_review=copy.deepcopy({key: self.s.get(key) for key in ("best", "holds", "checked", "rejected")}),
                holds=holds,
                checked=[],
                unchecked=len(bars),
                pending=[],
                header_done=False,
                calls=0,
                tried=0,
                rejected=[],
                focused=[],
            )
            self.recheck_techniques(bars)
            bars = self.recover(bars)
            self.update(notes_audited=True)
            self.recheck_expressions()
            proof.Proof(self, cfg).run(bars)
        elif operation == "resume":
            self.audit(music.inspect(score(self.folder / self.s["best"])), resumed=True)
        elif operation == "apply":
            self.change(item["index"], item["proposal"], True, advisory=item.get("advisory"))
        elif operation == "undo":
            previous = self.s["history"][-1]
            local = "directed" in previous["proposal"]
            self.update(
                best=previous["rev"],
                focus=None,
                metadata=notation.metadata(score(self.folder / previous["rev"])),
                checked=self.s["checked"] if local else [],
                unchecked=self.s["unchecked"] if local else self.s["measures"],
                header_done=local and self.s.get("header_done", False),
                pending=self.s.get("pending", []) if local else [],
                holds=previous["holds"],
                history=self.s["history"][:-1],
                reason="前の版に戻しました",
            )
        self.check()
        if operation in ("start", "open", "initial"):
            rev = self.s["initial"] if operation == "initial" else self.s["best"]
            self.update(stage="最良版確定" if operation != "initial" else "初版を準備")
            self.check()
            # A cancel acknowledged before this point wins over the final desktop handoff.
            with self.lock:
                self.check()
                adapters.launch(self.folder / rev, self.choices, self.check)
                self.update(opened=rev, stage="起動要求済み")
        outstanding = self.s["holds"] or self.s.get("unchecked") or self.s.get("focus")
        self.update(stage="確認待ち" if outstanding else "完了", target=[])
