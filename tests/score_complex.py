"""Opt-in, synthetic-only OMR experiment. Requires existing MuseScore and Audiveris."""

from collections import Counter
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from xml.etree import ElementTree as ET

from qwen_local_harness.scores import adapters, music, pipeline, signature


def study(variant=0):
    root = ET.fromstring('<score-partwise version="4.0"><part-list><score-part id="P1">'
                         '<part-name>Study</part-name></score-part></part-list><part id="P1"/></score-partwise>')
    part = root.find("part")
    for page in range(2):
        beats = 4-page if not variant else 3+page
        key = ((2, -2), (3, -1))[variant][page]
        clef = "F4" if page else "G2"
        base = (19 if page else 31) + variant
        for pattern in range(8):
            m = ET.SubElement(part, "measure", number=str(len(part)+1))
            if pattern == 0:
                if page:
                    ET.SubElement(m, "print", {"new-page": "yes"})
                m.append(ET.fromstring(
                    f"<attributes><divisions>12</divisions><key><fifths>{key}</fifths></key>"
                    f"<time><beats>{beats}</beats><beat-type>4</beat-type></time>"
                    f"<clef><sign>{clef[0]}</sign><line>{clef[1]}</line></clef></attributes>"))
            if pattern == 4:
                ET.SubElement(m, "print", {"new-system": "yes"})

            def note(i, d=12, chord=False, voice=1, triplet=None):
                n = ET.SubElement(m, "note")
                if chord:
                    ET.SubElement(n, "chord")
                if i is None:
                    ET.SubElement(n, "rest")
                else:
                    octave, index = divmod(base+i, 7)
                    step = "CDEFGAB"[index]
                    alter = int(key > 0 and step in "FCGDAEB"[:key]) - int(key < 0 and step in "BEADGCF"[:-key])
                    n.append(ET.fromstring(f"<pitch><step>{step}</step><alter>{alter}</alter>"
                                           f"<octave>{octave}</octave></pitch>"))
                ET.SubElement(n, "duration").text = str(d)
                ET.SubElement(n, "voice").text = str(voice)
                ET.SubElement(n, "type").text = {
                    4: "eighth", 6: "eighth", 12: "quarter", 18: "quarter", 24: "half", 36: "half", 48: "whole"
                }[d]
                if d in (18, 36):
                    ET.SubElement(n, "dot")
                if triplet is not None:
                    n.append(ET.fromstring("<time-modification><actual-notes>3</actual-notes>"
                                           "<normal-notes>2</normal-notes></time-modification>"))
                    ET.SubElement(n, "beam", number="1").text = ["begin", "continue", "end"][triplet]
                    if triplet != 1:
                        ET.SubElement(ET.SubElement(n, "notations"), "tuplet",
                                      type="start" if triplet == 0 else "stop", number="1")

            if pattern == 0:
                for j in range(beats):
                    note((j+variant)*2 % 7)
            elif pattern == 1:
                note(2, 18)
                note(3, 6)
                for j in range(beats-2):
                    note(5-j)
            elif pattern == 2:
                note(None)
                note(3)
                note(None, 6)
                note(1, 6)
                if beats == 4:
                    note(2)
            elif pattern == 3:
                for j in range(beats):
                    note(j)
                    note(j+2, chord=True)
            elif pattern == 4:
                for j in range(beats):
                    note(6-j)
                ET.SubElement(ET.SubElement(m, "backup"), "duration").text = str(beats*12)
                note(-1, beats*12, voice=2)
            elif pattern == 5:
                for j in range(3):
                    note(1+j, 4, triplet=j)
                for j in range(beats-1):
                    note(5-j)
            elif pattern == 6:
                for j in range(beats):
                    note([-3, -4, 9, 10][j])
            else:
                note(2, 24)
                for j in range(beats-2):
                    note(3-j)
    return root


def evidence(root):
    if root is None:
        return {}, Counter()
    headers, events = {}, Counter()
    page, number = 1, 0
    for m, bar in zip(root.findall("part/measure"), music.inspect(root), strict=True):
        if number and m.find("print[@new-page='yes']") is not None:
            page += 1
            number = 0
        number += 1
        headers[page, number] = (bar["clef"], bar["key"], bar["meter"])
        for note, e in zip(m.findall("note"), bar["events"], strict=True):
            location = (page, number, e["staff"], e["voice"], e["start"], e["chord"])
            value = (e["pitch"], e["duration"], note.findtext("type"), len(note.findall("dot")),
                     note.findtext("time-modification/actual-notes"), note.findtext("time-modification/normal-notes"),
                     tuple((t.get("type"), t.get("number", "1")) for t in note.findall("notations/tuplet")))
            events[location, value] += 1
    return headers, events


def counts(expected, actual):
    """Match by page and ordinal. Never shift across a missing or inserted measure."""
    headers, wanted = evidence(expected)
    observed, got = evidence(actual)

    def slots(items):
        return Counter(location for location, _ in items.elements())

    absent = slots(wanted-got)
    added = slots(got-wanted)
    return dict(measures=len(headers), extra_measures=len(observed.keys()-headers.keys()),
                missing_measures=len(headers.keys()-observed.keys()),
                header_matches=sum(h == observed.get(i) for i, h in headers.items()),
                total=wanted.total(), exact=(wanted & got).total(), wrong=(absent & added).total(),
                missing=(absent-added).total(), extra=(added-absent).total())


def generate(folder, expected, dpi):
    import pypdfium2 as pdf

    xml = folder / "study.musicxml"
    xml.write_bytes(ET.tostring(expected, encoding="utf8"))
    path = xml.with_suffix(".pdf")
    subprocess.run([adapters.executable("musescore", {}), "-o", path, xml], cwd=folder,
                   check=True, timeout=90, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with pdf.PdfDocument(path) as doc:
        if len(doc) != 2:
            raise ValueError("Unexpected page count")
        if dpi:
            frames = [page.render(scale=dpi/72).to_pil().convert("L") for page in doc]
            path = folder / "scan.pdf"
            frames[0].save(path, save_all=True, append_images=frames[1:], resolution=dpi, quality=94)
    return path.read_bytes()


def run(folder, variant, dpi):
    expected = study(variant)
    job = folder / "1"
    job.mkdir()
    state = dict(kind="pdf", pages="1-2", choices={}, attempt=1, history=[], holds=[], rejected=[], pending=[],
                 tried=0, metadata={}, header_done=False, survey_rev=None, completed_pages=0, span=[], page=[],
                 measures=0, target=[], calls=0, checked=[], unchecked=0, vision="", mapped=False, reason="",
                 best=None, initial=None, opened=None, elapsed=0, notes_audited=False)
    start = time.monotonic()
    try:
        data = generate(folder, expected, dpi)
        (job / "input").write_bytes(data)
        (folder / "original").write_bytes(data)
        value = signature("pdf", "1-2")
        value.update(data)
        state.update(fingerprint=value.hexdigest())
        pipeline.Pipeline(None, job, state, state.update, threading.Event(), None).prepare()
        raw = music.parse((job / "recognized.musicxml").read_bytes())
        draft = pipeline.score(job / state["best"])
    except (ValueError, OSError, subprocess.SubprocessError, ET.ParseError) as error:
        return dict(error=type(error).__name__, unevaluated=counts(expected, None))
    return dict(variant=variant, dpi=dpi, raw=counts(expected, raw), draft=counts(expected, draft), calls=state["calls"],
                mapped=state["mapped"], checked=len(state["checked"]), unchecked=state["unchecked"],
                deferred=[h["index"]+1 for h in state["holds"] if h.get("deferred")],
                elapsed=round(time.monotonic()-start, 2))


if __name__ == "__main__":
    for variant, dpi in [(0, 0), (0, 156), (0, 235), (1, 193)]:
        with tempfile.TemporaryDirectory(prefix="synthetic-omr-") as name:
            print(json.dumps(run(Path(name).resolve(), variant, dpi)), flush=True)
