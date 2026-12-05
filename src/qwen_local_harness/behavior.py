"""Operator-recorded behavior results tied to the exact tested source bytes."""
import json
import uuid

from . import scope
from .workspace import digest


def configure(files, paths, attempts, patterns=None, protected=None):
    """The snapshot that tests and reviews are bound to: the listed paths, plus (with write
    patterns) every file that matches them when the snapshot is taken, so a file created or
    removed through a pattern changes the snapshot and needs a new test and review."""
    paths=[paths] if isinstance(paths,str) else paths
    if not (0 if patterns else 1)<=len(paths)<=64 or len({path.casefold() for path in paths})!=len(paths):
        raise ValueError("Supply 1 to 64 distinct behavior paths")
    gate={"limit":attempts,"pending":None,"results":[]}
    if len(paths)==1 and not patterns:
        gate["path"]=paths[0]
    else:
        gate["paths"]=sorted(paths)
    if patterns:
        gate["patterns"]=list(patterns)
        gate["protected"]=list(protected or [])
    snapshot(files,gate)
    return gate


def snapshot(files, gate):
    if "path" in gate:
        return digest(files.read_bytes(files.path(gate["path"])))
    return manifest_digest(manifest(files,gate))


def manifest(files, gate):
    paths=list(gate["paths"])
    if gate.get("patterns"):
        paths+=[path for path in scope.pattern_files(files.root,gate["patterns"],gate["protected"]) if path not in paths]
    return {path:digest(files.read_bytes(files.path(path))) for path in paths}


def manifest_digest(entries):
    return digest(json.dumps(entries,sort_keys=True,separators=(",",":")).encode("utf-8"))


def latest(files, gate):
    current=snapshot(files,gate)
    return next((row for row in reversed(gate["results"]) if row["sha256"]==current),None)


def request_check(files, gate):
    if gate["pending"] is not None:
        return {"status":"operator_review_required",**gate["pending"]}
    checked=latest(files,gate)
    if checked is not None:
        return checked
    if len(gate["results"])>=gate["limit"]:
        return {"status":"behavior_budget_exhausted","limit":gate["limit"]}
    pending={"request_id":str(uuid.uuid4())}
    if "path" in gate:
        pending.update(path=gate["path"],sha256=snapshot(files,gate))
    else:
        entries=manifest(files,gate)
        pending.update(manifest=entries,sha256=manifest_digest(entries))
    gate["pending"]=pending
    return {"status":"operator_review_required",**pending}


def record(files, gate, verdict):
    pending=gate["pending"]
    if not pending:
        raise ValueError("No operator result is pending")
    if set(verdict)!={"request_id","sha256","passed","failed","failures"}:
        raise ValueError("Invalid result fields")
    if any(verdict[k]!=pending[k] for k in ("request_id","sha256")):
        raise ValueError("Result does not match the pending request")
    if snapshot(files,gate)!=pending["sha256"]:
        raise ValueError("Source changed since the test request")
    passed,failed,failures=(verdict[k] for k in ("passed","failed","failures"))
    if (type(passed) is not int or type(failed) is not int or min(passed,failed)<0
            or not passed+failed or not isinstance(failures,list) or len(failures)>12
            or any(type(item) is not str or not item.strip() or len(item)>280 for item in failures)
            or bool(failed)!=bool(failures)):
        raise ValueError("Invalid counts or diagnostics")
    entry={**verdict,"status":"passed" if failed==0 else "failed"}
    if "manifest" in pending:
        entry["manifest"]=pending["manifest"]
    gate["results"].append(entry)
    gate["pending"]=None
    return entry


def refresh_request(files, gate):
    pending=gate["pending"]
    if not pending or snapshot(files,gate)==pending["sha256"]:
        raise ValueError("Refresh requires a pending request whose snapshot has changed")
    gate["pending"]=None
    gate["superseded"]=(gate.get("superseded",[])+[pending])[-8:]
    return request_check(files,gate)


def finish_status(files, gate):
    try:
        current=latest(files,gate)
    except (ValueError,OSError) as exc:
        return {"accepted":False,"error":"Cannot verify current snapshot: "+str(exc)}
    if current is None or current["status"]!="passed":
        return {"accepted":False,"error":"A passing behavior result for the current source is required.",
                "latest":current}
    return {"accepted":True,"result":current}
