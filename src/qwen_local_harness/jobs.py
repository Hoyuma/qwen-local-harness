"""Detached background jobs: process identity, cross-process locks, stop requests and the runner.

A job is one harness operation (Qwen steps, a gate run, a review) executed in its own detached
process so it survives the MCP server. Liveness is decided by PID *and* process start time,
because Windows reuses PIDs quickly.
"""
import json
import os
import signal
import sqlite3
from contextlib import closing
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from . import procs
from .workspace import atomic_write

CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


# --- process identity --------------------------------------------------------------------

def process_start(pid):
    """Return an opaque start-time token for a running process, or None if it is not running."""
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
                return None  # STILL_ACTIVE
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *map(ctypes.byref, times)):
                return None
            return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            kernel.CloseHandle(handle)
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
            return None if fields[0] == "Z" else int(fields[19])
        except (OSError, IndexError, ValueError):
            return None
    result = procs.run(["ps", "-o", "lstart=,stat=", "-p", str(pid)], capture_output=True, text=True,
                       check=False)
    text = result.stdout.strip()
    return None if result.returncode or not text or text.split()[-1].startswith("Z") else " ".join(text.split()[:-1])


def identity(pid=None):
    pid = os.getpid() if pid is None else pid
    return {"pid": pid, "start": process_start(pid)}


def alive(owner):
    return bool(owner) and owner.get("start") is not None and process_start(owner.get("pid")) == owner["start"]


# --- cross-process locks -------------------------------------------------------------------

def _read(path, attempts=1):
    for attempt in range(attempts):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            # On Windows a reader can hit a sharing violation while the writer replaces the file.
            if attempt + 1 < attempts:
                time.sleep(0.05)
    return None


def acquire(path, owner):
    """Create the lock atomically; reclaim it only when its recorded owner is no longer alive."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = _read(path)
            if holder is None:
                try:
                    if time.time() - path.stat().st_mtime < 5:
                        return None  # Being written right now.
                except OSError:
                    continue
            elif alive(holder):
                return holder
            stale = path.with_name(f"{path.name}.stale-{uuid.uuid4().hex}")
            try:
                os.replace(path, stale)
                stale.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({**owner, "at": time.time()}, stream)
        return True
    return _read(path) or None


def release(path, owner):
    holder = _read(path)
    if holder and holder.get("pid") == owner["pid"] and holder.get("start") == owner["start"]:
        Path(path).unlink(missing_ok=True)


def model_lock_path(base_url=None):
    """One lock per model endpoint, shared by every MCP process and demo on this machine."""
    parts = urlsplit(base_url or os.environ.get("QWEN_BASE_URL", "http://127.0.0.1:8081"))
    name = f"model-{parts.hostname}-{parts.port}.lock".replace(":", "_")
    return Path(os.environ.get("QWEN_MODEL_LOCK_DIR", Path(tempfile.gettempdir()) / "qwen-local-harness")) / name


# Sharing the model between development jobs, chat and apps.
#
# - The development lock (model-<host>-<port>.jobs) is held by a model job for its whole run, as
#   the model lock was before: other model jobs queue, and runtime start, stop and
#   reconfigure take it too, so the server never restarts between the steps of a job.
# - The model lock is held only while one request is answered. A job holds it for each step and
#   lets it go while its tools, tests and reviews run, so a chat or app request can be answered.
# - Development comes first: while a job waits for its next step (the .devwait marker), the
#   console service starts no new request. A job lets at most one waiting request (the .inference
#   marker) go before each of its steps, so chat and apps are answered one request at a time
#   between the steps and never hold up a job for longer than that.

def dev_lock_path(base_url=None):
    return model_lock_path(base_url).with_suffix(".jobs")


def dev_wait_path(base_url=None):
    return model_lock_path(base_url).with_suffix(".devwait")


def inference_wait_path(base_url=None):
    return model_lock_path(base_url).with_suffix(".inference")


def live_holder(path):
    holder = _read(path, attempts=3)
    return holder if holder and alive(holder) else None


def model_busy(base_url=None):
    """Who holds the model or a model job runs: the holder record, or None."""
    return live_holder(model_lock_path(base_url)) or live_holder(dev_lock_path(base_url))


class ModelWaitStopped(Exception):
    """A stop request arrived while a job waited for its turn on the model."""


YIELD_SECONDS = 2.0   # how long a job's step waits for one waiting chat or app request to start


def take_turn(owner, stop=None, base_url=None, yield_seconds=YIELD_SECONDS):
    """Hold the model lock for one step of a job. Returns the seconds spent waiting.

    stop() is checked while waiting; when it returns true, ModelWaitStopped is raised."""
    path, marker, others = model_lock_path(base_url), dev_wait_path(base_url), inference_wait_path(base_url)
    started = time.monotonic()
    path.parent.mkdir(parents=True, exist_ok=True)   # the first lock on a machine creates the folder
    # Let one waiting request go first: give it a moment to take the free lock.
    if live_holder(others):
        give_way = time.monotonic() + yield_seconds
        while time.monotonic() < give_way and live_holder(others) and not live_holder(path):
            time.sleep(0.1)
    atomic_write(marker, json.dumps({**owner, "at": time.time()}).encode())
    try:
        while (holder := acquire(path, owner)) is not True:
            if stop and stop():
                raise ModelWaitStopped()
            # Re-assert the marker in case a reader removed a copy left by a dead process.
            if not marker.exists():
                atomic_write(marker, json.dumps({**owner, "at": time.time()}).encode())
            time.sleep(0.2)
    finally:
        release(marker, owner)
    return time.monotonic() - started


def end_turn(owner, base_url=None):
    release(model_lock_path(base_url), owner)


# --- stop requests ------------------------------------------------------------------------

def stop_path(checkpoint):
    return Path(checkpoint).with_name("STOP")


def stop_requested(checkpoint):
    return _read(stop_path(checkpoint)) if stop_path(checkpoint).exists() else None


def process_table():
    """POSIX: {pid: (ppid, pgid)} for every process, from ps (Linux and macOS)."""
    result = procs.run(["ps", "-A", "-o", "pid=,ppid=,pgid="], capture_output=True, text=True, check=False)
    table = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            pid, ppid, pgid = map(int, parts)
            table[pid] = (ppid, pgid)
    return table


def tree_targets(pid, table):
    """The process, its descendants, and the process groups led by any of them.
    A child started in its own session (the gate) leads its own group, so it is found here even
    though killing the parent's group would miss it."""
    children = {}
    for child, (parent, _) in table.items():
        children.setdefault(parent, []).append(child)
    tree = [pid]
    for current in tree:
        tree.extend(child for child in sorted(children.get(current, [])) if child not in tree)
    groups = sorted({member for member in tree if member in table and table[member][1] == member})
    return tree, groups


def kill_tree(pid):
    if os.name == "nt":
        procs.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
        return
    table = process_table()
    if pid not in table:
        try:
            table[pid] = (0, os.getpgid(pid))
        except (ProcessLookupError, PermissionError):
            return
    tree, groups = tree_targets(pid, table)
    own = os.getpgrp()
    for group in groups:
        if group != own:
            try:
                os.killpg(group, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    # A process that does not lead its group (an adopted server) is killed by PID.
    for member in tree:
        try:
            os.kill(member, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def gate_path(checkpoint):
    """Identity of a running gate command, so a hard stop can end it even if its runner is gone."""
    return Path(checkpoint).with_name("gate.proc")


def stop_now(run_dir, holder, wait=5.0):
    """Kill the job's runner tree, then any gate it started, and wait until both are gone.
    Returns the identities still alive (empty when everything stopped)."""
    kill_tree(holder["pid"])
    gate_file = gate_path(Path(run_dir) / "checkpoint.json")
    gate = _read(gate_file)
    if gate and alive(gate):
        kill_tree(gate["pid"])
    deadline = time.monotonic() + wait
    left = [owner for owner in (holder, gate) if owner and alive(owner)]
    while left and time.monotonic() < deadline:
        time.sleep(0.05)
        left = [owner for owner in left if alive(owner)]
    if gate and not alive(gate):
        gate_file.unlink(missing_ok=True)
    return left


# --- job files ----------------------------------------------------------------------------

def job_dir(run_dir):
    path = Path(run_dir) / "jobs"
    path.mkdir(exist_ok=True)
    return path


def write_job(path, job):
    atomic_write(Path(path), json.dumps(job, ensure_ascii=False, indent=1).encode())


def read_job(path):
    return _read(path, attempts=20)


def spawn(argv, log, env=None):
    """Start a process detached from the MCP server (and, where allowed, from its Job Object).
    On Windows it gets a hidden console (CREATE_NO_WINDOW, added by procs) rather than none
    (DETACHED_PROCESS), so its console children (tests, git, taskkill) open no windows either."""
    with open(log, "ab") as output:
        options = dict(stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, close_fds=True, env=env)
        if os.name != "nt":
            return procs.popen(argv, start_new_session=True, **options), False
        flags = CREATE_NEW_PROCESS_GROUP
        try:
            return (procs.popen(argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **options),
                    bool(CREATE_BREAKAWAY_FROM_JOB))
        except OSError:
            return procs.popen(argv, creationflags=flags, **options), False


ACTIVE = ("starting", "queued", "running")
QUEUE_SECONDS = 1800


def input_stamp(argv):
    """Bind a pending model job to the submitted inputs, including new pattern matches."""
    from . import agent, project, scope
    from .workspace import Files, digest

    args = agent.build_parser().parse_args(argv)
    files = Files(args.workspace)
    data = {"workspace": str(files.root)}
    for path in (args.state, args.task, args.criteria):
        if path:
            data[str(path)] = digest(path.read_bytes()) if path.exists() else None
    saved = json.loads(args.state.read_bytes()) if args.resume else {}
    config = args.project_config or saved.get("project", {}).get("path")
    paths = saved.get("write_paths") or args.write_path or []
    patterns = []
    if config:
        policy = project.load(config, files.root)
        data["policy"] = [policy["path"], policy["sha256"], policy.get("instructions", {}).get("sha256")]
        if args.requested_write_path is not None:
            policy = scope.task_settings(files, policy, args.requested_write_path)
        paths = saved.get("write_paths", policy["write_paths"])
        patterns = [] if args.requested_write_path else (
            saved.get("write_patterns", []) if args.resume else policy["write_patterns"])
        matched = scope.pattern_files(files.root, patterns, policy["protected"])
        count = len(set(paths).union(matched)) if not args.resume or saved.get("total_budget") else len(matched)
        if count > policy["pattern_limit"]:
            raise scope.ScopeLimit(count, policy["pattern_limit"])
        paths = paths + matched
    data["files"] = {}
    for name in set(paths + (args.behavior_path or [])):
        path = files.path(name)
        data["files"][name] = digest(files.read_bytes(path)) if path.exists() else None
    return digest(json.dumps(data, sort_keys=True).encode())


def wait_for_development(path, job, owner, checkpoint):
    """Order live runners by admission to the endpoint queue. Never hold SQLite while sleeping."""
    lock = dev_lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + QUEUE_SECONDS
    with closing(sqlite3.connect(lock.with_suffix(".queue.sqlite3"), isolation_level=None)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS waiting (id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT)")
        ticket = db.execute("INSERT INTO waiting(owner) VALUES (?)", (json.dumps(owner),)).lastrowid
        try:
            while True:
                if stop_requested(checkpoint):
                    return "cancelled"
                if time.monotonic() >= deadline:
                    return "queue_timeout"
                rows = db.execute("SELECT id, owner FROM waiting WHERE id <= ? ORDER BY id", (ticket,)).fetchall()
                ahead = 0
                for number, record in rows:
                    if number == ticket:
                        break
                    if alive(json.loads(record)):
                        ahead += 1
                    else:
                        db.execute("DELETE FROM waiting WHERE id = ?", (number,))
                if not ahead and acquire(lock, owner) is True:
                    return None
                if job.get("queue_position") != ahead + 1:
                    job.update(status="queued", queue_position=ahead + 1)
                    write_job(path, job)
                time.sleep(0.25)
        finally:
            db.execute("DELETE FROM waiting WHERE id = ?", (ticket,))


def start(run_dir, kind, argv, uses_model, extra=None, *, model_url=None):
    """Record and launch a job. Returns the job record (status starting)."""
    job_id = str(uuid.uuid4())
    path = job_dir(run_dir) / f"{job_id}.json"
    job = {"job_id": job_id, "task_id": Path(run_dir).name, "kind": kind, "argv": argv, "path": str(path),
           "uses_model": uses_model, "status": "starting", "created_at": time.time(), **(extra or {})}
    if uses_model:
        job["input_stamp"] = input_stamp(argv)
    write_job(path, job)
    process, breakaway = spawn([sys.executable, "-X", "utf8", "-m", "qwen_local_harness.jobs", str(path)],
                               path.with_suffix(".log"),
                               env={**os.environ, "QWEN_BASE_URL": model_url} if model_url else None)
    # A sidecar avoids racing with the runner, which owns the job file once it starts.
    write_job(path.with_suffix(".launch"), {**identity(process.pid), "breakaway": breakaway})
    return read_job(path) or job, path


def refresh(path):
    """Read a job and mark it orphaned if its process vanished without finishing."""
    job = read_job(path)
    if job and job["status"] in ACTIVE:
        owner = job.get("runner") or read_job(Path(path).with_suffix(".launch"))
        # Before the runner registers itself, allow a moment for the launch record to appear.
        if owner and not alive(owner) and (job.get("runner") or time.time() - job["created_at"] > 2):
            job = read_job(path)
            if job["status"] in ACTIVE:
                job.update(status="orphaned", finished_at=time.time())
                write_job(path, job)
    return job


# --- runner (executes inside the detached process) -----------------------------------------

def run(path):
    from . import agent, project_prepare, runtime
    path = Path(path)
    job = read_job(path)
    me = identity()
    job.update(runner=me)
    write_job(path, job)
    checkpoint = Path(job["checkpoint"]) if job.get("checkpoint") else None
    # Runtime jobs belong to no task; their own operations take the model lock when needed.
    task_lock = checkpoint.with_name("job.lock") if checkpoint else path.parent / "runtime.lock"
    held = []
    try:
        holder = acquire(task_lock, {**me, "job_id": job["job_id"]})
        if holder is not True:
            job.update(status="rejected", result={"status": "runtime_busy" if not checkpoint else "task_busy",
                                                  "holder": holder})
            return
        held.append(task_lock)
        if checkpoint and (stop_requested(checkpoint) or {}).get("job_id") != job["job_id"]:
            stop_path(checkpoint).unlink(missing_ok=True)
        if job["uses_model"]:
            from . import registry
            owner = {**me, "job_id": job["job_id"], "task_id": job["task_id"], "checkpoint": str(checkpoint)}
            refusal = wait_for_development(path, job, owner, checkpoint)
            if refusal:
                job.update(status="cancelled" if refusal == "cancelled" else "rejected", result={"status": refusal})
                return
            held.append(dev_lock_path())
            try:
                registry.check_binding()
                if job.get("managed_registry"):
                    binding = registry.binding(job["managed_registry"], job["workspace"])
                    if Path(binding["QWEN_AGENT_SESSIONS"]) != checkpoint.parent.parent:
                        raise ValueError("Project binding changed")
                changed = input_stamp(job["argv"]) != job["input_stamp"]
            except (OSError, ValueError, KeyError):
                changed = True
            if stop_requested(checkpoint):
                job.update(status="cancelled", result={"status": "cancelled"})
                return
            if changed:
                job.update(status="rejected", result={"status": "queue_inputs_changed"})
                return
        job.pop("queue_position", None)
        job.update(status="running", started_at=time.time())
        write_job(path, job)
        modules = {"runtime": runtime.cli, "project_prepare": project_prepare.cli}
        result = modules.get(job.get("module"), agent.cli)(job["argv"])
        job.update(status="finished", result=result)
    except SystemExit as exit_:
        job.update(status="failed", result={"status": "worker_error", "exit_code": exit_.code})
    except Exception as error:  # Report every failure in the job file instead of losing it.
        job.update(status="failed", result={"status": "worker_error", "diagnostic":
                                            (str(error) + "\n" + traceback.format_exc())[-1200:]})
    finally:
        if task_lock in held and checkpoint:
            if request := stop_requested(checkpoint):
                job["stop"] = request
            stop_path(checkpoint).unlink(missing_ok=True)
        job["finished_at"] = time.time()
        write_job(path, job)
        for lock in held:
            release(lock, me)


if __name__ == "__main__":
    run(sys.argv[1])
