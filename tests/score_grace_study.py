"""Opt-in local study of synthetic slashed grace notes. No model, input file or network."""

from collections import Counter
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from xml.etree import ElementTree as ET

from qwen_local_harness.scores import adapters, music, pipeline, signature
from score_complex import counts


def study():
    root = ET.fromstring('<score-partwise version="4.0"><part-list><score-part id="P1">'
                         '<part-name>Flute</part-name></score-part></part-list><part id="P1"/></score-partwise>')
    for i, (a, b) in enumerate([("G4","C5"), ("D5","C5"), ("F4","G4"), ("B4","D5"),
                                ("A4","B4"), ("C5","A4"), ("G4","D5"), ("E5","D5")]):
        m = ET.SubElement(root.find("part"), "measure", number=str(i+1))
        notes = [(a, 1), (b, 4), ("E4", 2), ("G4", 2)]
        if i == 0:
            m.append(ET.fromstring("<attributes><divisions>2</divisions><key><fifths>0</fifths></key>"
                                   "<time><beats>4</beats><beat-type>4</beat-type></time>"
                                   "<clef><sign>G</sign><line>2</line></clef></attributes>"))
            notes = [("G4", 2), ("B4", 2), ("D5", 2), ("F4", 2)]
        if i == 4:
            ET.SubElement(m, "print", {"new-system": "yes"})
        if i in (2, 6):
            notes[1:2] = [(b, 2), ("A4", 1)]
        if i in (3, 5):
            notes[1:2] = [(b, 2), ("F4", 2)]
        for j, (pitch, ticks) in enumerate(notes):
            n = ET.SubElement(m, "note")
            ornament = j == 0 and i in (1, 3, 4, 5, 7)
            if ornament:
                ET.SubElement(n, "grace", slash="yes" if i != 4 else "no")
            n.append(ET.fromstring(f"<pitch><step>{pitch[0]}</step><octave>{pitch[1]}</octave></pitch>"))
            if not ornament:
                ET.SubElement(n, "duration").text = str(ticks)
            ET.SubElement(n, "voice").text = "1"
            ET.SubElement(n, "type").text = {1: "eighth", 2: "quarter", 4: "half"}[ticks]
            if i in (1, 3) and j == 1:
                n.append(ET.fromstring("<notations><ornaments><trill-mark/></ornaments></notations>"))
    return root


def metrics(truth, actual):
    def grace_notes(root):
        return Counter((i, j, music.pitch(note), g.get("slash", "no"))
                       for i, m in enumerate(root.findall("part/measure"))
                       for j, note in enumerate(m.findall("note")) for g in note.findall("grace"))

    target, observed = grace_notes(truth), grace_notes(actual)
    return dict(counts(truth, actual), graces=target.total(), matched=(target & observed).total(),
                missed=(target-observed).total(), unexpected=(observed-target).total(),
                meter_mismatch=sum(b["expected"] != b["end"] for b in music.inspect(actual)))


def run(folder, dpi):
    import pypdfium2 as pdf
    truth = study()
    start = time.monotonic()
    src, out = folder/"study.musicxml", folder/"study.pdf"
    src.write_bytes(ET.tostring(truth, encoding="utf8"))
    subprocess.run([adapters.executable("musescore", {}), "-o", out, src], cwd=folder, check=True,
                   timeout=90, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if dpi:
        with pdf.PdfDocument(out) as doc:
            if len(doc) != 1:
                raise ValueError("Unexpected page count")
            image = doc[0].render(scale=dpi/72).to_pil().convert("L")
            out = folder/"scan.pdf"
            image.save(out, resolution=dpi, quality=94)
    raw = out.read_bytes()
    job = folder/"1"
    job.mkdir()
    (job/"input").write_bytes(raw)
    (folder/"original").write_bytes(raw)
    value = signature("pdf", "1")
    value.update(raw)
    state = dict(kind="pdf", pages="1", choices={}, attempt=1, history=[], holds=[], rejected=[], pending=[],
                 tried=0, metadata={}, header_done=False, survey_rev=None, completed_pages=0, span=[], page=[],
                 measures=0, target=[], calls=0, checked=[], unchecked=0, vision="", mapped=False, reason="",
                 best=None, initial=None, opened=None, elapsed=0, notes_audited=False, fingerprint=value.hexdigest())
    worker = pipeline.Pipeline(None, job, state, state.update, threading.Event(), None)
    worker.prepare()
    omr = music.parse((job/"recognized.musicxml").read_bytes())
    draft = pipeline.score(job/state["best"])
    result = dict(dpi=dpi, raw=metrics(truth, omr), draft=metrics(truth, draft), calls=state["calls"],
                  mapped=state["mapped"], unchecked=state["unchecked"], seconds=round(time.monotonic()-start, 2),
                  deferred=[h["index"]+1 for h in state["holds"] if h.get("deferred")])
    if state["history"]:
        worker.work("undo")
        result["undo"] = state["best"] == state["initial"] and metrics(truth, pipeline.score(
            job/state["best"])) == result["raw"]
    return result


if __name__ == "__main__":
    for resolution in (0, 211):
        with tempfile.TemporaryDirectory(prefix="grace-study-") as directory:
            print(json.dumps(run(Path(directory).resolve(), resolution)), flush=True)
