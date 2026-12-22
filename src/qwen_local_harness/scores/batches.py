"""Bound the working set to a few pages. Publish only complete, validated recognition batches."""

import hashlib
import json
import re
import shutil
import tempfile
import zipfile
from xml.etree import ElementTree as ET

from ..workspace import atomic_write
from . import adapters, compare, courtesy, geometry, music, paper, partition, recognition
from .assembly import append_score
from .division_repair import repair_audiveris
from .music import Problem, require

BATCH = 4
MOVEMENT = "Audiveris が分けた楽章を接続。境界を確認してください"


def aligned_pages(root, coords, count):
    """Equal grand totals can hide a missing measure on one page and a surplus on the next."""
    if len(root.findall("part")) != 1:
        return False
    expected = []
    page = 1
    for i, measure in enumerate(root.findall("part/measure")):
        if i and measure.find("print[@new-page='yes']") is not None:
            page += 1
        expected.append(page)
    return page == count and expected == [c["page"] for c in coords]


def recognize_batch(folder, source, kind, numbers, choices, check, update, cache=None, repair=True):
    pages = adapters.decode(
        folder, kind, f"{numbers[0]}-{numbers[-1]}" if kind == "pdf" else "", check, source
    )
    require([row["page"] for row in pages] == numbers, "画像化したページが一致しません")
    skipped = []
    if kind == "pdf":
        update(stage="表紙と空の五線紙を検査")
        active = []
        for j, row in enumerate(pages):
            check()
            path = folder / f"p{j}.png"
            empty, bands = paper.inspect(adapters.load(path))
            if empty:
                skipped.append(row["page"])
                continue
            if bands:
                row["blank_bands"] = bands
            if len(active) != j:
                shutil.copyfile(path, folder / f"p{len(active)}.png")
            active.append(row)
        pages = active
        if not pages:
            return {"pages": [], "skipped": skipped}
    paths = [folder / f"p{i}.png" for i in range(len(pages))]
    update(stage="五線と小節線を検出")
    coords = compare.map_pages((adapters.load(p) for p in paths), folder / "source", check)
    from .counts import scan_page
    for i, row in enumerate(pages, 1):
        if not row.get("navigation_read") and not row.get("navigation"):
            labels = scan_page(adapters.load(paths[i-1]), (c["box"] for c in coords if c["page"] == i), check)
            if labels:
                row["scanned_counts"] = [label for label, _ in labels]
                row.setdefault("omr_digits", []).extend(box for _, box in labels)
    if kind == "pdf":
        from .printed import placement
        for i, row in enumerate(pages, 1):
            row["ruled_systems"] = adapters.ruled_page(coords, i)
            for label, box in row.pop("count_ink", []):
                at = placement(coords, [*label, i])
                if at is not None and box[3] < coords[at]["box"][1] + (
                        coords[at]["box"][3] - coords[at]["box"][1]) / 3:
                    row.setdefault("omr_digits", []).append(box)
    update(stage="Audiveris で認識")
    export_only = False
    try:
        raw = adapters.recognize(folder, pages, choices, check)
    except adapters.ReadOnlyBook:
        if len(pages) != 1 or not coords:
            raise
        update(stage="OMR の保存不可 ・ 単一ページを再出力して小節線と照合")
        # Keep incomplete archives out of recovery, layout and symbol search.
        failed = adapters.safe(folder / "omr")
        quarantine = adapters.safe(folder / "incomplete-book")
        require(failed.is_dir() and not quarantine.exists())
        failed.rename(quarantine)
        raw = adapters.export_page(folder, choices, check, coords, pages[0])
        export_only = True
    check()
    root = music.parse(raw)
    marker = folder / "movements.json"
    boundaries = json.loads(marker.read_bytes()) if marker.exists() else []
    # Only fresh Audiveris output is eligible. Preserve the original bytes,
    # and do not combine a timing correction with other automatic repairs.
    correction = repair_audiveris(root) if not boundaries and not export_only else None
    division = None
    if correction:
        root, division = correction
    extra = recognition.supplement(folder, root, coords) if not boundaries and not export_only and not division else []
    total = len(music.inspect(root))
    repaired, conflict = [], None
    if (repair and not division and not boundaries and not extra and len(root.findall("part")) == 1
            and total < len(coords) <= music.MAX_BARS):
        repaired, conflict = partition.repair(folder, root, coords, paths, choices, check, update, cache)
        if repaired:
            total = len(coords)
    if conflict is None and len(root.findall("part")) == 1 and not aligned_pages(root, coords, len(pages)):
        coords = geometry.remap(folder, folder / "source", paths, total, source=True, check=check) or coords
    reminders = []
    if not division and not export_only and not repaired and not boundaries and not extra and aligned_pages(root, coords, len(pages)):
        extra = recognition.tails(folder, root, coords, paths, check)
        recognition.join_stems(folder, root, coords, paths, extra, check)
        if not extra and not skipped and len(pages) > 1 and not any("stem_split" in c for c in coords):
            reminders = courtesy.compact(folder, root, coords, check)
        total = len(coords)
    (folder / "recognized.musicxml").write_bytes(raw)
    initial = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    (folder / "initial.musicxml").write_bytes(initial)
    return {
        "folder": folder.name,
        "export_only": export_only,
        "pages": pages,
        "skipped": skipped,
        "coords": coords,
        "extra": extra,
        "repaired": repaired,
        "courtesy": reminders,
        "division": division,
        "conflict": conflict,
        "boundaries": boundaries,
        "total": total,
        "digest": hashlib.sha256(initial).hexdigest(),
        "raw_digest": hashlib.sha256(raw).hexdigest(),
    }


def batches(work, source, kind, numbers, choices, check, update, fingerprint, cache=None, repair=True):
    """Bisect incomplete books or timed-out jobs, not the score arbitrarily at each retry."""
    check()
    start, end = numbers[0], numbers[-1]
    marker = adapters.safe(work / f"{start}-{end}.json")
    if marker.is_file():
        state = json.loads(marker.read_bytes())
        require(state["fingerprint"] == fingerprint, "保存した原譜と照合できません")
        if not state.get("split"):
            active = [p["page"] for p in state["pages"]]
            skipped = state.get("skipped", [])
            require(
                re.fullmatch("part-[a-z0-9_]+", state["folder"])
                and active == sorted(active)
                and sorted(active + skipped) == numbers
            )
            part = adapters.safe(work / state["folder"])
            initial = adapters.safe(part / "initial.musicxml").read_bytes()
            require(
                hashlib.sha256(initial).hexdigest() == state["digest"], "保存した区間の版が変わっています"
            )
            update(stage="認識済みの区間を復元", span=[start, end])
            yield part, state
            return
    else:
        update(stage="原譜を画像化", span=[start, end])
        require(shutil.disk_usage(work).free > 512 << 20, "保存先の空き容量を増やしてから再試行してください")
        part = adapters.safe(tempfile.mkdtemp(dir=work, prefix="part-"))
        try:
            state = recognize_batch(part, source, kind, numbers, choices, check, update, cache, repair)
        except (
            ValueError,
            ET.ParseError,
            zipfile.BadZipFile,
            KeyError,
            TypeError,
            ArithmeticError,
        ) as error:
            check()
            if len(numbers) == 1:
                reason = str(error) if isinstance(error, Problem) else "認識結果を読み取れません"
                raise Problem(f"原譜 p.{start}　{reason}") from None
            atomic_write(marker, json.dumps({"split": True, "fingerprint": fingerprint}).encode())
        else:
            if not state["pages"]:
                yield part, state
                return
            state["fingerprint"] = fingerprint
            check()
            atomic_write(marker, json.dumps(state).encode())
            yield part, state
            return
    middle = len(numbers) // 2
    for half in (numbers[:middle], numbers[middle:]):
        yield from batches(work, source, kind, half, choices, check, update, fingerprint, cache, repair)


def prepare(folder, state, check, update, cache=None, repair=True):
    """Recognize every page. Without repair, an independent reading settles missing barlines."""
    source = adapters.safe(folder / "input")
    kind = state["kind"]
    numbers = adapters.decode(folder, "plan", state["pages"], check) if kind == "pdf" else [1]
    require(numbers, "ページがありません")
    update(page=numbers, completed_pages=0, skipped=[])
    skipped = []
    lookup = {num: i for i, num in enumerate(numbers, 1)}
    work = adapters.safe(folder.parent / "segments")
    work.mkdir(exist_ok=True)
    dest = folder / "source"
    dest.mkdir()
    root = original = None
    coords, pages, supplements, issues = [], [], [], []
    mapped = True
    count = 0
    size = 0
    for offset in range(0, len(numbers), BATCH):
        for part, record in batches(
            work,
            source,
            kind,
            numbers[offset : offset + BATCH],
            state["choices"],
            check,
            update,
            state["fingerprint"],
            cache,
            repair,
        ):
            check()
            if record.get("skipped"):
                skipped = skipped + record["skipped"]
                update(skipped=skipped, completed_pages=len(pages) + len(skipped))
                if not record["pages"]:
                    continue
            initial = music.parse(adapters.safe(part / "initial.musicxml").read_bytes())
            raw_bytes = adapters.safe(part / "recognized.musicxml").read_bytes()
            require(
                hashlib.sha256(raw_bytes).hexdigest() == record["raw_digest"],
                "保存した認識結果が変わっています",
            )
            raw = music.parse(raw_bytes)
            if (root is None and kind == "pdf" and len(initial.findall("part")) == 1
                    and record["coords"] and record["coords"][0]["page"] == 1
                    # Without the key the text layer was never read, as in a
                    # segment saved by an older version. Check the picture.
                    and record["pages"][0].get("image_only", True) and record["pages"][0]["page"] == 1):
                from .scan_part import check_label
                check_label(record["pages"][0], record["coords"][0]["box"], part / "p0.png", check)
            # On resume, derive the conversion and its hold from the raw
            # export again. Missing/altered metadata must never clear a hold.
            if record.get("division") is not None or any(
                (d.text or "").strip() == "0" for d in raw.iter("divisions")
            ):
                candidate = repair_audiveris(raw)
                require(
                    candidate and not record["boundaries"] and not record.get("export_only")
                    and candidate[1] == record.get("division")
                    and candidate[1]["bars"] == record["total"]
                    and ET.tostring(initial) == ET.tostring(candidate[0]),
                    "認識結果の音価単位を再検証できません。原譜を確認してください",
                )
                issues.append({
                    "scope": "score", "index": count, "boundary": True, "deferred": True,
                    "structure": True, "division_repair": candidate[1]["factor"], "reason": candidate[1]["reason"],
                })
                # Older consumers only inspect per-bar holds.
                for i in range(record["total"]):
                    issues.append({
                        "index": count + i, "deferred": True, "structure": True,
                        "division_repair": candidate[1]["factor"], "reason": candidate[1]["reason"],
                    })
            size += max(len(raw_bytes), (part / "initial.musicxml").stat().st_size)
            require(
                size <= music.BOOK_LIMIT and count + record["total"] <= music.MAX_BARS,
                "合計64 MiB または12,000小節を超えました。ページ範囲を指定してください",
            )
            if root is None:
                root, original = initial, raw
            else:
                append_score(root, initial, True)
                append_score(original, raw, True)
                issues.append(
                    {
                        "index": count,
                        "boundary": True,
                        "reason": f"原譜 p.{record['pages'][0]['page']} から別区間を接続。調・拍子とつながりを確認してください",
                    }
                )
            for n in record["boundaries"]:
                issues.append(
                    {
                        "index": count + n,
                        "boundary": True,
                        "reason": MOVEMENT,
                    }
                )
            for i in record.get("repaired", []):
                issues.append({
                    "index": count + i, "boundary": True, "repartitioned": True,
                    "reason": "原譜の小節線と2回の再認識から区間を復元しました。音と区切りを確認してください",
                })
            for i in record.get("courtesy", []):
                issues.append({
                    "index": count + i, "boundary": True, "deferred": True,
                    "reason": "改ページの前後に同じ調号と拍子があります。予告とみなした区間と音符を確認してください",
                })
            if record.get("export_only"):
                for i in range(record["total"]):
                    issues.append({
                        "index": count + i, "boundary": True, "layout": True, "deferred": True,
                        "reason": "OMR 保存不可のため単一ページから再出力しました。記号と小節境界は要確認です",
                    })
            if record.get("conflict") is not None:
                issues.append({
                    "index": count + record["conflict"], "layout": True,
                    "reason": "小節線と認識区間が一致せず、分割を保留しました。後続の小節位置を確認してください",
                })
            supplements.extend(count + i for i in record["extra"])
            mapped &= aligned_pages(initial, record["coords"], len(record["pages"]))
            for i, c in enumerate(record["coords"]):
                check()
                if c.get("possible_courtesy"):
                    issues.append({
                        "index": count+i, "boundary": True, "layout": True, "deferred": True,
                        "reason": "改ページ直前の音符が次ページの調号・拍子と重なります。小節数を原譜と確認してください",
                    })
                shutil.copyfile(adapters.safe(part / f"source/bar{i}.png"), dest / f"bar{len(coords)}.png")
                coords.append(dict(c, page=lookup[record["pages"][c["page"] - 1]["page"]]))
            pages.extend(record["pages"])
            count += record["total"]
            update(completed_pages=len(pages) + len(skipped), measures=count)
    require(pages, "表紙・空の五線紙のみと判定しました。演奏部分のページ範囲を確認してください")
    excluded = set(skipped)
    require(
        [p["page"] for p in pages] == [n for n in numbers if n not in excluded],
        "原譜の全ページを確認できません",
    )
    (folder / "recognized.musicxml").write_bytes(
        ET.tostring(original, encoding="utf-8", xml_declaration=True)
    )
    (folder / "mapping.json").write_text(json.dumps(pages))
    (dest / "map.json").write_text(json.dumps(coords))
    update(span=[])
    return root, coords, supplements, issues, mapped
