"""Verify Audiveris sheet/page references and assemble compatible score-partwise fragments."""

import re
import zipfile
from xml.etree import ElementTree as ET

from . import music
from .music import require


def exports_in_order(book, paths, count):
    """A physical sheet may end one movement and start the next."""
    sheets = book.findall("sheet")
    ids = [str(n + 1) for n in range(count)]
    require(
        [s.get("number") for s in sheets] == ids
        and all("PAGE" in s.findtext("steps", "").split() and s.get("invalid") != "true" for s in sheets),
        "認識が完了していないページがあります",
    )
    expected = [(s.get("number"), page.get("id")) for s in sheets for page in s.findall("page")]
    scores = book.findall("score")
    groups = [
        [(p.get("sheet-number"), p.get("sheet-page-id")) for p in score.findall("page")] for score in scores
    ]
    actual = [ref for group in groups for ref in group]
    if not expected and len(scores) == 1:
        expected = [(i, None) for i in ids]
    require(
        all(groups)
        and actual == expected
        and len(set(actual)) == len(actual)
        and list(dict.fromkeys(s for s, _ in actual)) == ids
        and (len(scores) == 1 or all(p for _, p in actual)),
        "認識結果と原譜のページ対応が不明です",
    )
    require(len(scores) == len(paths), "楽章数と出力数が一致しません")
    if len(paths) > 1:
        indexed = {}
        for path in paths:
            match = re.fullmatch(r"book\.mvt([1-9]\d*)", path.stem)
            require(match and int(match[1]) not in indexed, "楽章の順序を確認できません")
            indexed[int(match[1])] = path
        require(set(indexed) == set(range(1, len(paths) + 1)), "楽章の番号が不連続です")
        paths = [indexed[i + 1] for i in range(len(paths))]
    return list(zip(paths, groups))


def append_score(root, other, new_page):
    """Keep every measure and its notation. Never infer a part mapping from titles."""
    parts = root.findall("part")
    incoming = other.findall("part")
    require(
        parts
        and len(parts) == len(incoming)
        and [p.get("id") for p in parts] == [p.get("id") for p in incoming],
        "区間によってパート構成が異なります。保存済みの区間を確認してください",
    )
    offset = len(parts[0].findall("measure"))
    for dest, src in zip(parts, incoming):
        measures = src.findall("measure")
        require(
            measures and measures[0].find("attributes/divisions") is not None,
            "区間の開始位置で音価の単位を確認できません",
        )
        layout = measures[0].find("print")
        if layout is None:
            layout = ET.Element("print")
            measures[0].insert(0, layout)
        layout.attrib.pop("new-system" if new_page else "new-page", None)
        layout.set("new-page" if new_page else "new-system", "yes")
        dest.extend(measures)
    return offset


def read_book(archive_path, exports, count):
    with zipfile.ZipFile(archive_path) as archive:
        music.members(archive, 256 << 20)
        require(archive.getinfo("book.xml").file_size < 4 << 20)
        book = music.parse(archive.read("book.xml"))
    ordered = exports_in_order(book, exports, count)
    root = None
    boundaries = []
    previous = None
    for path, refs in ordered:
        current = music.parse(music.read_score(path))
        breaks = current.findall("part[1]/measure/print[@new-page='yes']")
        require(len(breaks) >= len({s for s, _ in refs}) - 1, "MusicXML のページ対応が不明です")
        if root is None:
            root = current
        else:
            boundaries.append(append_score(root, current, refs[0][0] != previous))
        previous = refs[-1][0]
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), boundaries
