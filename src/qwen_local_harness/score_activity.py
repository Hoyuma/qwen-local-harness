"""Ephemeral Kanade worker progress. This is never a scheduler or a task store."""
from contextlib import contextmanager, suppress
import json
import os
import time
import uuid

from . import demand, jobs, runtime
from .workspace import atomic_write


def from_kanade(sources):
    # Kanade 0.4.2 passes vision_session.VisionSources. Do not call config():
    # that would start the model before the first image request.
    cls = type(sources)
    return (getattr(sources, "score_origin", None) == "kanade" or
            (cls.__module__.split(".")[-1] == "vision_session" and cls.__name__ == "VisionSources"))


def _counts(state):
    return dict(stage=state.get("stage", "")[:96], pages=len(state.get("page", [])),
                completed=state.get("completed_pages", 0), span=state.get("span", [])[:2],
                target=state.get("target", [])[:16], measures=state.get("measures", 0),
                checked=(max(0, state["measures"] - state["unchecked"]) if state.get("mapped") else None),
                calls=state.get("calls", 0), holds=len(state.get("holds", [])))


@contextmanager
def progress(pipe):
    if not from_kanade(getattr(pipe.service, "sources", None)):
        yield
        return
    original = pipe.update
    path = None
    try:
        config = os.getenv("KANADE_RUNTIME") or os.getenv("QWEN_RUNTIME_CONFIG")
        endpoint = None
        if config:
            with suppress(OSError, ValueError, KeyError, TypeError):
                endpoint = jobs.model_lock_path(runtime.base_url(runtime.load(config))).name
        folder = jobs.model_lock_path().parent
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"kanade-{uuid.uuid4().hex}.json"
        worker = dict(**jobs.identity(), since=time.time(), endpoint=endpoint)
        previous = None

        def publish(**patch):
            nonlocal previous
            original(**patch)
            counts = _counts(pipe.s)
            if previous != counts:
                with suppress(OSError):
                    atomic_write(path, json.dumps(dict(worker, progress=counts)).encode())
                    previous = counts

        pipe.update = publish
    except OSError:
        pass  # Monitoring must not block recognition.
    try:
        yield
    finally:
        pipe.update = original
        if path:
            with suppress(OSError):
                path.unlink(missing_ok=True)


def _public(data):
    # Only counters and the pipeline's stage name cross the console boundary.
    def number(value):
        return type(value) is int and 0 <= value <= 10**9

    fields = ("pages", "completed", "measures", "checked", "calls", "holds")
    result = {key: data[key] for key in fields if number(data.get(key))}
    for key in ("span", "target"):
        if isinstance(data.get(key), list):
            result[key] = [n for n in data[key][:16] if number(n)]
    if isinstance(data.get("stage"), str):
        result["stage"] = data["stage"][:96]
    return result


def _workers(lock):
    with suppress(OSError):
        for path in lock.parent.glob("kanade-*.json"):
            with suppress(OSError, ValueError, TypeError, OverflowError, RecursionError):
                if path.is_symlink() or path.stat().st_size > 8192:
                    continue
                item = json.loads(path.read_bytes())
                if (isinstance(item, dict) and item.get("endpoint") in (None, lock.name)
                        and isinstance(item.get("progress"), dict) and jobs.alive(item)):
                    yield item


def snapshot(url, holder):
    """One row per live worker, even while both the FIFO and the job lock mention it."""
    lock = jobs.model_lock_path(url)
    active = {}
    now = time.time()

    def row(owner):
        key = (owner["pid"], owner["start"])
        entry = active.setdefault(key, dict(status="running", phase="recognition"))
        since = owner.get("since", owner.get("at"))
        if type(since) in (float, int) and 0 < since <= now:
            entry.setdefault("elapsed", int(now - since))
        return entry

    for worker in _workers(lock):
        row(worker)["progress"] = _public(worker["progress"])
    for position, owner in enumerate(demand.waiting_owners(url), 1):
        if owner.get("kind") == "score":
            row(owner).update(status="queued", phase="queue", position=position)
    job = jobs.live_holder(jobs.dev_lock_path(url))
    if job and job.get("kind") == "score":
        entry = row(job)
        entry.pop("position", None)
        entry.update(status="running", phase="shared")
    if holder and holder.get("kind") == "score":
        phase = "inference" if holder.get("job_id") == "inference" else "exclusive"
        row(holder).update(status="running", phase=phase)
    return sorted(active.values(), key=lambda item: item.get("position", 0))
