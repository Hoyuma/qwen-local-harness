"""What the console reads: the runtime settings (or, without them, /health and /props of
QWEN_BASE_URL), the GPU owner, the project registry and the tasks in each project's sessions.

Everything here only reads. The functions of runtime and tasks are called directly; the one write
that can happen is the one list_tasks already does everywhere: a job whose process vanished is
marked orphaned (jobs.refresh).
"""
import json
import hashlib
import os
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from .. import jobs, runtime, tasks

DEFAULT_BASE_URL = "http://127.0.0.1:8081"
TEXT_LIMIT = 4000
LIST_LIMIT = 200
LOG_TAIL_BYTES = 6000
REGISTRY_EXAMPLE = """# Projects the console shows. People edit this file; the console only reads it.
[[project]]
name = "inventory"
parent = "C:/work/qwen/inventory"   # the parent folder project_prepare made, or a folder with .mcp.json
"""
TASK_EVENTS = ("run_tests", "model_reply_rejected", "thinking", "stop_requested")


def clip(value, limit=TEXT_LIMIT):
    """A copy of a JSON value with long strings cut and long lists shortened to their last items."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"… [{len(value) - limit} more characters]"
    if isinstance(value, list):
        return [clip(item, limit) for item in value[-LIST_LIMIT:]]
    if isinstance(value, dict):
        return {str(key): clip(item, limit) for key, item in value.items()}
    return value


def read_json(path):
    try:
        return json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        return None


class Sources:
    """Where the console finds its files.

    home: the runtime folder (gpu-owner.txt, qwen-runtime.toml, console/). The runtime settings
    come from runtime_config, QWEN_RUNTIME_CONFIG or home/qwen-runtime.toml; the registry from
    projects_file or home/console/projects.toml."""

    def __init__(self, home, runtime_config=None, projects_file=None, base_url=None):
        self.home = Path(home)
        config = runtime_config or os.environ.get("QWEN_RUNTIME_CONFIG")
        if not config and (self.home / "qwen-runtime.toml").is_file():
            config = self.home / "qwen-runtime.toml"
        self.runtime_config = Path(config) if config else None
        self.projects_file = Path(projects_file) if projects_file else self.home / "console" / "projects.toml"
        self.base_url = base_url or os.environ.get("QWEN_BASE_URL") or DEFAULT_BASE_URL

    # --- runtime ----------------------------------------------------------------------------

    def config(self):
        """(settings, error). Read on every call, so an edited file is picked up."""
        if not self.runtime_config:
            return None, None
        try:
            return runtime.load(self.runtime_config), None
        except (OSError, ValueError, KeyError, TypeError) as error:
            return None, f"{type(error).__name__}: {error}"

    def probe(self):
        """Host and port of the server when there are no runtime settings (QWEN_BASE_URL)."""
        parts = urlsplit(self.base_url)
        return {"host": parts.hostname or "127.0.0.1", "port": parts.port or 80, "profiles": {}, "models": {}}

    def owner_file(self, cfg):
        return Path(cfg["owner_file"]) if cfg else self.home / "gpu-owner.txt"

    def server(self, cfg):
        """runtime.status, or without settings the same facts from /health and /props alone."""
        if cfg:
            result = runtime.status(cfg)
        else:
            probe = self.probe()
            up = runtime.health(probe)
            result = {"status": "running" if up else "stopped", "managed": False, "external": up,
                      "gpu_owner": runtime.owner({"owner_file": self.owner_file(None)}), "vram": runtime.vram()}
            if up:
                try:
                    result["props"] = runtime.props(probe)
                except (OSError, ValueError, KeyError) as error:
                    result["props_error"] = str(error)
        result["base_url"] = runtime.base_url(cfg or self.probe())
        return result

    def find_server(self, cfg):
        return runtime.find_server(cfg or self.probe())

    def server_detail(self, cfg):
        """Profiles and limits (shown only), the newest server log of a managed server."""
        detail = {"limits": runtime.LIMITS}
        if not cfg:
            return detail
        detail["profiles"] = runtime.profiles(cfg, {"allowed_profiles": [], "ranges": {}})
        detail["models"] = cfg["models"]
        logs = sorted((cfg["state_dir"] / "logs").glob("*.log"), key=lambda path: path.stat().st_mtime) \
            if (cfg["state_dir"] / "logs").is_dir() else []
        if logs:
            with logs[-1].open("rb") as log:
                log.seek(max(logs[-1].stat().st_size - LOG_TAIL_BYTES, 0))
                detail["log"] = {"path": str(logs[-1]), "tail": log.read().decode("utf-8", errors="replace")}
        return detail

    def records(self, cfg):
        """The runtime audit log and the GPU owner history, oldest first (the last LIST_LIMIT)."""
        history = self.owner_file(cfg).with_name("gpu-owner-history.jsonl")
        return {"runtime": clip(tasks.tail_audit(cfg["state_dir"] / "audit.jsonl", LIST_LIMIT)) if cfg else [],
                "runtime_log": str(cfg["state_dir"] / "audit.jsonl") if cfg else None,
                "owner_history": clip(tasks.tail_audit(history, LIST_LIMIT)), "owner_history_file": str(history)}

    # --- projects and tasks -----------------------------------------------------------------

    def projects(self):
        path = self.projects_file
        found = {"revision": hashlib.sha256(b"").hexdigest(), "registry": str(path), "exists": path.is_file(), "projects": [], "example": REGISTRY_EXAMPLE}
        if not found["exists"]:
            return found
        try:
            raw = path.read_bytes()
            found["revision"] = hashlib.sha256(raw).hexdigest()
            entries = tomllib.loads(raw.decode("utf-8-sig")).get("project", [])
            if not isinstance(entries, list):
                raise ValueError("[[project]] must be an array of tables")
        except (OSError, ValueError) as error:
            return {**found, "error": f"{type(error).__name__}: {error}"}
        found["projects"] = [read_project(entry, path.parent) for entry in entries]
        return found

    def tasks(self, projects):
        rows = []
        for item in projects["projects"]:
            if item.get("sessions_exists"):
                rows += [{**row, "project": item["name"]} for row in tasks.list_tasks(item["sessions"])]
        return sorted(rows, key=lambda row: row["updated_at"], reverse=True)

    def find_task(self, projects, task_id):
        """(project row, run directory) of a task, or (None, None). Raises ValueError for a bad id."""
        for item in projects["projects"]:
            if not item.get("sessions_exists"):
                continue
            try:
                run_dir = tasks.task_dir(item["sessions"], task_id)
            except OSError:
                continue
            if (run_dir / "checkpoint.json").is_file() or any((run_dir / "jobs").glob("*.json")):
                return item, run_dir
        return None, None

    def speed(self, projects):
        return tasks.recent_speed([item["sessions"] for item in projects["projects"] if item.get("sessions_exists")])


def read_project(entry, base):
    """A registry entry read as a project_prepare parent folder (sessions/, qwen-project.toml,
    repo/, prepared.json) or, when the folder has a .mcp.json naming QWEN_AGENT_SESSIONS, the
    older layout whose paths are in that file's env."""
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"] \
            or not isinstance(entry.get("parent"), str) or not entry["parent"]:
        return {"name": str((entry or {}).get("name", "?")) if isinstance(entry, dict) else "?",
                "error": "Each [[project]] needs name and parent (strings)"}
    parent = Path(entry["parent"])
    parent = parent if parent.is_absolute() else base / parent
    row = {"name": entry["name"], "parent": str(parent)}
    if not parent.is_dir():
        return {**row, "error": "The parent folder does not exist"}
    env = None if entry.get("managed_workspace") else legacy_env(parent / ".mcp.json")
    if entry.get("managed_workspace"):
        sessions, config = parent / "sessions", parent / "qwen-project.toml"
        row.update(layout="prepared" if (parent / "prepared.json").exists() else "managed",
                   workspace=entry["managed_workspace"], managed=True)
    elif env:
        sessions = Path(env["QWEN_AGENT_SESSIONS"])
        config = Path(env["QWEN_PROJECT_CONFIG"]) if env.get("QWEN_PROJECT_CONFIG") else None
        row.update(layout="legacy", workspace=env.get("QWEN_AGENT_WORKSPACE"), base_url=env.get("QWEN_BASE_URL"),
                   criteria=env.get("QWEN_AGENT_CRITERIA"), legacy_write_paths=env.get("QWEN_AGENT_WRITE_PATHS"))
    else:
        sessions, config = parent / "sessions", parent / "qwen-project.toml"
        row.update(layout="prepared" if (parent / "prepared.json").is_file() else "folder",
                   workspace=str(parent / "repo") if (parent / "repo").is_dir() else None,
                   draft=(parent / "qwen-project.draft.toml").is_file())
    row.update(sessions=str(sessions), sessions_exists=sessions.is_dir(),
               config=str(config) if config else None, config_exists=bool(config and config.is_file()))
    issues = []
    if not row.get("workspace") or not Path(row["workspace"]).is_dir():
        issues.append("作業フォルダーが見つかりません")
    if not sessions.is_dir():
        issues.append("記録先が見つかりません")
    if config and not config.is_file():
        issues.append("設定ファイルが見つかりません")
    if not row.get("managed"):
        codex = parent / ".codex/config.toml"
        try:
            servers = tomllib.loads(codex.read_text("utf-8-sig")).get("mcp_servers", {}) if codex.exists() else {}
            other = servers.get("qwen_local", {}).get("env", {})
            row["codex"] = bool(other)
            row["claude"] = bool(env)
            if other and any(other.get(k) != (env or {}).get(k) for k in
                             ("QWEN_AGENT_WORKSPACE", "QWEN_AGENT_SESSIONS", "QWEN_PROJECT_CONFIG", "QWEN_AGENT_WRITE_PATHS")):
                issues.append("Codex と Claude Code の設定が異なります")
        except (OSError, ValueError, AttributeError):
            issues.append("Codex 設定を読み取れません")
    row["issues"] = issues
    if row["config_exists"]:
        try:
            raw = config.read_bytes()
            document = tomllib.loads(raw.decode("utf-8-sig"))
            if len(raw) <= 65536 and not config.is_symlink():
                row["config_content"] = raw.decode("utf-8-sig")
                row["config_revision"] = hashlib.sha256(raw).hexdigest()
            row["autonomy"] = document.get("autonomy", "manual")
            row["runtime"] = document.get("runtime", {"allowed_profiles": [], "ranges": {}})
            for section in ("limits", "agent", "review"):
                row[section] = document.get(section, {})
            row["write"] = document.get("write", {})
            row["gate"] = document.get("gate", {})
        except (OSError, ValueError) as error:
            row["config_error"] = f"{type(error).__name__}: {error}"
    row["tasks"] = len({p.parent for p in sessions.glob("*/checkpoint.json")} |
                       {p.parent.parent for p in sessions.glob("*/jobs/*.json")}) if row["sessions_exists"] else 0
    return row


def legacy_env(path):
    data = read_json(path) if Path(path).is_file() else None
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    for server in (servers or {}).values():
        env = server.get("env") if isinstance(server, dict) else None
        if isinstance(env, dict) and isinstance(env.get("QWEN_AGENT_SESSIONS"), str):
            return env
    return None


def task_detail(project, run_dir):
    """Everything the task screen shows: the summary, tier, plan, gate and reviews, thinking,
    run_tests results, rejected replies and the task's jobs (newest first)."""
    state = run_dir / "checkpoint.json"
    detail = {"task_id": run_dir.name, "project": project["name"], "run_dir": str(run_dir)}
    try:
        detail["summary"] = tasks.checkpoint_summary(state, run_dir.name)
    except (OSError, ValueError, KeyError) as error:
        detail["summary"] = {"status": "unavailable_task", "error": str(error)}
    raw = state.read_bytes() if state.is_file() else None
    try:
        saved = json.loads(raw) if raw else {}
    except ValueError:
        saved = {}
    detail.update({key: saved.get(key) for key in (
        "tier", "tier_fixed", "think_used", "plan", "plan_updates", "invalid_replies", "write_paths", "workspace")})
    detail["objective"] = saved.get("objective")
    detail["flow"] = saved.get("flow")
    if saved.get("project") and project.get("workspace") and Path(saved.get("workspace", "")).resolve()==Path(project["workspace"]).resolve():
        from .. import autogate
        from ..workspace import Files
        try:
            detail.update(autogate.review_diff(Files(Path(project["workspace"])),state,saved["write_paths"],
                          patterns=autogate.write_scope(saved)[1],protected=autogate.write_scope(saved)[2]))
        except (OSError, ValueError, KeyError):
            detail["diff"] = "差分を取得できません"
    detail["reviews"] = (saved.get("reviews") or [])[-10:]
    detail["behavior"] = {"pending": (saved.get("behavior") or {}).get("pending"),
                          "results": ((saved.get("behavior") or {}).get("results") or [])[-5:]}
    events = tasks.tail_audit(state.with_suffix(".audit.jsonl"), 1000, names=TASK_EVENTS)
    detail["run_tests"] = [event.get("result") for event in events if event["name"] == "run_tests"][-10:]
    detail["rejected_replies"] = [{key: value for key, value in (event.get("result") or {}).items()
                                   if key not in ("timings", "usage")}
                                  for event in events if event["name"] == "model_reply_rejected"][-10:]
    detail["thinking"] = [event.get("result") for event in events if event["name"] == "thinking"][-20:]
    detail["stop_requests"] = [event.get("result") for event in events if event["name"] == "stop_requested"][-5:]
    found = tasks.task_jobs(run_dir)
    detail["summary"].update(tasks.describe(run_dir, saved, found))
    detail["summary"]["task_id"] = run_dir.name
    if not detail["objective"] and (run_dir / "objective.txt").is_file():
        detail["objective"] = (run_dir / "objective.txt").read_text("utf-8", errors="replace")
    if raw is not None:
        detail["revision"] = hashlib.sha256(raw).hexdigest()
    found.reverse()
    detail["jobs"] = [{**tasks.view(job), "created_at": job["created_at"], "finished_at": job.get("finished_at")}
                      for job in found[:10]]
    return {**clip(detail), "objective": detail["objective"]}


def attention(cfg_error, server, projects, rows, records):
    """What the overview should point at: settings that do not load, tasks that halted or cannot be
    read, jobs that failed or were orphaned, a failed rollback, registry problems."""
    notes = []
    if cfg_error:
        notes.append({"kind": "config_error", "text": cfg_error})
    if projects.get("error"):
        notes.append({"kind": "registry_error", "text": projects["error"]})
    for item in projects["projects"]:
        if item.get("error") or item.get("config_error"):
            notes.append({"kind": "project_error", "project": item["name"],
                          "text": item.get("error") or item["config_error"]})
    for row in rows:
        if row.get("archived") and not row.get("running_job"):
            continue
        if row.get("halted") or row["status"] in ("halted", "unavailable_task", "interrupted_write", "stale_approval"):
            notes.append({"kind": row["status"], "project": row["project"], "task_id": row["task_id"],
                          "text": row.get("pause_reason") or row["status"]})
        last = row.get("last_job") or {}
        if last.get("status") in ("failed", "orphaned"):
            notes.append({"kind": f"job_{last['status']}", "project": row["project"], "task_id": row["task_id"],
                          "text": f"{last.get('kind')} job {last.get('job_id')} {last['status']}"})
    changes = [event for event in records["runtime"] if isinstance(event.get("result"), dict)]
    if changes and changes[-1]["result"].get("status") == "rollback_failed":
        notes.append({"kind": "rollback_failed", "text": changes[-1].get("reason") or "rollback_failed"})
    if server.get("props_error"):
        notes.append({"kind": "props_error", "text": server["props_error"]})
    return notes
