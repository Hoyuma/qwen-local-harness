"""Versioned, geometry-independent handoff for local score consumers."""

from xml.etree import ElementTree as ET

from . import adapters, layout, music, pipeline
from .music import require


def build(folder, state):
    """Read only the winning revision. XML offsets are not printed bar numbers."""
    revision = state["best"]
    directory = folder / revision
    root = pipeline.score(directory)
    size = len(root.findall("part/measure"))
    require(size == state["measures"])
    rests = {}
    # An expansion is only valid with both its compressed source and its own plan.
    plan = directory / "layout.json"
    if plan.is_file():
        rests = pipeline.read_json(plan)["rests"]
    require(bool(rests) == (directory / "intervals.musicxml").is_file())
    positions = layout.spans(size, rests)
    if (directory / "intervals.musicxml").is_file():
        exported = music.parse(adapters.safe(directory / "score.musicxml").read_bytes(), assembled=True)
        expected = layout.expand(root, rests)
        require(ET.tostring(exported) == ET.tostring(expected), "展開後の楽譜と区間の対応を確認できません")
    checked = set(state["checked"])
    require(all(type(n) is int and 1 <= n <= size for n in checked))
    require(len(checked) == len(state["checked"]) and size - len(checked) == state["unchecked"])
    retry = set()
    reasons, findings = {}, []
    uncertain = None if state["mapped"] else 0
    for h in state["holds"]:
        index = h["index"]
        require(type(index) is int and 0 <= index < size)
        global_issue = h.get("scope") == "score" or h.get("header")
        if h.get("layout"):
            uncertain = min(index, uncertain if uncertain is not None else size)
        if h.get("retry") and not global_issue:
            retry.add(index)
        text = h["reason"]
        require(isinstance(text, str) and text.strip())
        findings.append([None if global_issue else index, reasons.setdefault(text, len(reasons))])
    for i, measure in enumerate(root.findall("part/measure")):
        if measure.find(".//multiple-rest") is not None and str(i) not in rests:
            uncertain = min(i, uncertain if uncertain is not None else size)
    return {
        "version": 2,
        "revision": revision,
        "mapped": state["mapped"],
        "uncertainFrom": uncertain,
        "intervals": [
            [start, count, "checked" if i + 1 in checked else "failed" if i in retry else "pending"]
            for i, (start, count) in enumerate(positions)
        ],
        "reasons": list(reasons),
        "findings": findings,
    }
