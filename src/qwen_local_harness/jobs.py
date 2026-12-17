"""Detached background jobs: process identity, cross-process locks, stop requests and the runner.

A job is one harness operation (Qwen steps, a gate run, a review) executed in its own detached
process so it survives the MCP server. Liveness is decided by PID *and* process start time,
because Windows reuses PIDs quickly.
"""
import json
import os
import signal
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


def start(run_dir, kind, argv, uses_model, extra=None, *, model_url=None):
    """Record and launch a job. Returns the job record (status starting)."""
    job_id = str(uuid.uuid4())
    path = job_dir(run_dir) / f"{job_id}.json"
    job = {"job_id": job_id, "task_id": Path(run_dir).name, "kind": kind, "argv": argv, "path": str(path),
           "uses_model": uses_model, "status": "starting", "created_at": time.time(), **(extra or {})}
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
    if job and job["status"] in ("starting", "running"):
        owner = job.get("runner") or read_job(Path(path).with_suffix(".launch"))
        # Before the runner registers itself, allow a moment for the launch record to appear.
        if owner and not alive(owner) and (job.get("runner") or time.time() - job["created_at"] > 2):
            job = read_job(path)
            if job["status"] in ("starting", "running"):
                job.update(status="orphaned", finished_at=time.time())
                write_job(path, job)
    return job


# --- runner (executes inside the detached process) -----------------------------------------

def run(path):
    from . import agent, project_prepare, runtime
    path = Path(path)
    job = read_job(path)
    me = identity()
    job.update(status="running", runner=me, started_at=time.time())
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
        if checkpoint:
            stop_path(checkpoint).unlink(missing_ok=True)
        if job["uses_model"]:
            holder = acquire(model_lock_path(), {**me, "job_id": job["job_id"], "task_id": job["task_id"],
                                                 "checkpoint": str(checkpoint)})
            if holder is not True:
                job.update(status="rejected", result={"status": "model_busy", "holder": holder})
                return
            held.append(model_lock_path())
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
