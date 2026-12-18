"""Operator-written project settings (qwen-project.toml) for the automatic gate."""
import re
import tomllib
from pathlib import Path

from . import scope, tiers
from .workspace import digest

AUTONOMY = ("manual", "auto-until-pr", "full-auto")
PARSERS = ("unittest", "pytest", "exit_code")
RUNTIME_KEYS = ("ctx", "batch", "ubatch", "n_cpu_moe", "parallel")
SELF_TEST_RUNS = 6
SELF_TEST_SECONDS = 120          # default run_tests time limit (never above the gate's)
SCHEMAS = (1,)           # settings file versions this harness reads; a missing schema means 1
RESERVED_BRANCHES = ("main", "master")
MAX_GATE_SECONDS = 3600  # Gate runs are background jobs, so they are no longer bound by the MCP timeout.


def _strings(value, name, low, high):
    if (not isinstance(value, list) or len(value) < low or (high is not None and len(value) > high)
            or not all(isinstance(item, str) and item.strip() and len(item) <= 400 for item in value)):
        size = f"{low} to {high}" if high is not None else f"at least {low}"
        raise ValueError(f"{name} must list {size} nonempty strings")
    return value


def _integer(table, key, low, high, default):
    value = table.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{key} must be an integer from {low} to {high}")
    return value


def load(path, workspace):
    """Read and validate the settings. The file must stay outside the delegated workspace."""
    path = Path(path).resolve(strict=True)
    workspace = Path(workspace).resolve(strict=True)
    if path.is_relative_to(workspace):
        raise ValueError("Keep the project settings outside the delegated workspace")
    data = path.read_bytes()
    document = tomllib.loads(data.decode("utf-8-sig"))
    if "draft" in document:
        raise ValueError("This is a draft (draft = true): a person reviews it, saves it as qwen-project.toml "
                         "and deletes the draft line")
    unknown = set(document) - {"schema", "autonomy", "project", "write", "gate", "review", "limits", "runtime",
                               "agent"}
    if unknown:
        raise ValueError("Unknown project settings: " + ", ".join(sorted(unknown)))
    schema = document.get("schema", 1)
    if type(schema) is not int or schema not in SCHEMAS:
        raise ValueError(f"schema {schema!r} is not supported; this harness reads schema "
                         + ", ".join(map(str, SCHEMAS)))
    autonomy = document.get("autonomy", "manual")
    if autonomy not in AUTONOMY:
        raise ValueError("autonomy must be one of " + ", ".join(AUTONOMY))
    write = document.get("write", {})
    gate = document.get("gate", {})
    review = document.get("review", {})
    limits = document.get("limits", {})
    if not all(isinstance(table, dict) for table in (write, gate, review, limits)):
        raise ValueError("write, gate, review and limits must be tables")
    if set(write) - {"paths", "patterns", "max_pattern_files"}:
        raise ValueError("[write] accepts paths, patterns and max_pattern_files")
    patterns = [scope.check_pattern(item) for item in _strings(write.get("patterns", []), "write.patterns", 0,
                                                                  scope.MAX_PATTERNS)]
    if len(set(patterns)) != len(patterns):
        raise ValueError("write.patterns must be distinct")
    # The operator inventory can be larger than any one task.
    paths = _strings(write.get("paths", [] if patterns else None), "write.paths", 0 if patterns else 1, None)
    pattern_limit = _integer(write, "max_pattern_files", 1, scope.MAX_PATTERN_FILES, scope.PATTERN_FILES)
    if len({item.casefold() for item in paths}) != len(paths):
        raise ValueError("write.paths must be distinct")
    protected = _strings(gate.get("protected", []), "gate.protected", 0, 64)
    clash = [item for item in paths if scope.is_protected(item, protected)]
    if clash:
        raise ValueError("Writable paths cannot be protected: " + ", ".join(clash))
    settings = {
        "path": str(path),
        "sha256": digest(data),
        "schema": schema,
        "autonomy": autonomy,
        "write_paths": paths,
        "write_patterns": patterns,
        "pattern_limit": pattern_limit,
        "protected": protected,
        "max_runs": _integer(gate, "max_runs", 1, 8, 3),
        "max_rejects": _integer(review, "max_rejects", 0, 8, 2),
        "timeout_seconds": _integer(gate, "timeout_seconds", 1, MAX_GATE_SECONDS, 120),
        "result": gate.get("result", "exit_code"),
        "command": None,
        "limits": {"max_job_minutes": _integer(limits, "max_job_minutes", 1, 120, 10),
                   "max_task_minutes": _integer(limits, "max_task_minutes", 1, 1440, 120),
                   "max_steps": _integer(limits, "max_steps", 1, 400, 80),
                   "no_progress_steps": _integer(limits, "no_progress_steps", 4, 60, 12),
                   # Qwen's own test runs (run_tests): 0 removes the tool; never longer than the gate.
                   "self_test_runs": _integer(limits, "self_test_runs", 0, 20, SELF_TEST_RUNS)},
    }
    settings["limits"]["self_test_timeout_seconds"] = min(
        _integer(limits, "self_test_timeout_seconds", 1, MAX_GATE_SECONDS,
                 min(SELF_TEST_SECONDS, settings["timeout_seconds"])),
        settings["timeout_seconds"])
    if settings["result"] not in PARSERS:
        raise ValueError("gate.result must be one of " + ", ".join(PARSERS))
    named = gate.get("checks", {})
    if not isinstance(named, dict) or len(named) > 16:
        raise ValueError("gate.checks must be a table of at most 16 named commands")
    settings["checks"] = {}
    for name, check in named.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", name) or not isinstance(check, dict) or set(check) - {"command", "result"}:
            raise ValueError("Each gate.checks entry needs a simple name and command/result table")
        result = check.get("result", "exit_code")
        if result not in PARSERS:
            raise ValueError("gate.checks result must be one of " + ", ".join(PARSERS))
        settings["checks"][name] = {"command": _strings(check.get("command"), "gate.checks command", 1, 32),
                                    "result": result}
    if autonomy != "manual":
        settings["command"] = _strings(gate.get("command"), "gate.command", 1, 32)
    settings["runtime"] = runtime_allowance(document.get("runtime", {}))
    if "project" in document:
        settings["project"] = project_table(document["project"])
    agent = document.get("agent", {})
    if not isinstance(agent, dict) or set(agent) - {"mode", "think_steps", "instructions_file"}:
        raise ValueError("agent takes only mode, think_steps and instructions_file")
    if agent.get("mode", "auto") not in tiers.MODES:
        raise ValueError("agent.mode must be one of " + ", ".join(tiers.MODES))
    # Steps that may think (deliberate plan reviews only). 0, the default, keeps thinking off until
    # the template check and live measurements set a default.
    settings["agent"] = {"mode": agent.get("mode", "auto"),
                         "think_steps": _integer(agent, "think_steps", 0, 12, tiers.THINK_STEPS)}
    if "instructions_file" in agent:
        name = agent["instructions_file"]
        if not isinstance(name, str) or not name.strip() or len(name) > 400:
            raise ValueError("agent.instructions_file must be a nonempty path")
        instruction_path = Path(name)
        if not instruction_path.is_absolute():
            instruction_path = path.parent / instruction_path
        instruction_path = instruction_path.resolve(strict=True)
        if instruction_path.is_relative_to(workspace) or not instruction_path.is_file():
            raise ValueError("Keep the instructions file outside the delegated workspace")
        content = instruction_path.read_bytes()
        if not content or len(content) > 12000 or b"\x00" in content:
            raise ValueError("Instructions must be a nonempty UTF-8 file of at most 12000 bytes")
        text = content.decode("utf-8-sig")
        if not text.strip():
            raise ValueError("Instructions must not be empty")
        settings["instructions"] = {"path": str(instruction_path), "sha256": digest(content), "text": text}
    return settings


def project_table(table):
    """[project]: where the clone came from (project_prepare compares it with its record)."""
    if not isinstance(table, dict) or set(table) - {"name", "source", "base", "branch_prefix"}:
        raise ValueError("[project] accepts name, source, base and branch_prefix")
    if not all(isinstance(value, str) and value.strip() and len(value) <= 400 for value in table.values()):
        raise ValueError("[project] values must be nonempty strings")
    source = table.get("source", "")
    if re.match(r"^[a-z][a-z0-9+.-]*://", source) or re.match(r"^[^/\\]+@[^:]+:", source):
        raise ValueError("project.source must be a local path")
    prefix = table.get("branch_prefix", "qwen/")
    if (prefix.rstrip("/") in (*RESERVED_BRANCHES, table.get("base")) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", prefix)
            or ".." in prefix):
        raise ValueError("project.branch_prefix must be a branch name prefix other than main, master or the base")
    return {**table, "branch_prefix": prefix}


def runtime_allowance(table):
    """What the reviewer may choose by itself: listed profiles and [low, high] ranges per value."""
    if not isinstance(table, dict) or set(table) - {"allowed_profiles", "ranges"}:
        raise ValueError("[runtime] accepts allowed_profiles and ranges")
    profiles = table.get("allowed_profiles", [])
    if profiles:
        _strings(profiles, "runtime.allowed_profiles", 1, 32)
    ranges = table.get("ranges", {})
    if not isinstance(ranges, dict) or set(ranges) - set(RUNTIME_KEYS):
        raise ValueError("runtime.ranges accepts " + ", ".join(RUNTIME_KEYS))
    for key, bounds in ranges.items():
        if (not isinstance(bounds, list) or len(bounds) != 2 or not all(type(v) is int for v in bounds)
                or not 0 <= bounds[0] <= bounds[1]):
            raise ValueError(f"runtime.ranges.{key} must be [low, high] integers")
    return {"allowed_profiles": list(profiles), "ranges": dict(ranges)}


def current_sha256(path):
    return digest(Path(path).read_bytes())
