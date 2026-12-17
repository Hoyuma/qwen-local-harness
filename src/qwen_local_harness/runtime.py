"""Start, stop, inspect and reconfigure the local llama.cpp server described by qwen-runtime.toml.

Facts about the server (is it up, which n_ctx/model/build did it actually apply) come from
/health and /props. The reviewer (Claude) may only choose profiles and values that both the
machine settings and the project's [runtime] allowance permit; anything else is refused with
needs_operator_approval and can be run by a person through this CLI (actor operator).
Every change needs a reason and is written to the runtime audit log with its actor.
"""
import argparse
import ipaddress
import json
import os
import re
import shlex
import statistics
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from . import jobs, procs, project
from .workspace import atomic_write, digest

HTTP = build_opener(ProxyHandler({}))
TUNABLE = project.RUNTIME_KEYS
ACTORS = ("operator", "claude", "console", "api")
# Actors with the operator's rights. console (the operator screen) is recorded apart in the logs.
PEOPLE = ("operator", "console")
LIMITS = {"ctx": (512, 262144), "batch": (32, 8192), "ubatch": (32, 8192), "n_cpu_moe": (0, 256),
          "parallel": (1, 8)}


# --- settings ------------------------------------------------------------------------------

def _int(table, key, low, high, default=None):
    value = table.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{key} must be an integer from {low} to {high}")
    return value


def _strings(value, name):
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{name} must be a list of nonempty strings")
    return value


def load(path):
    path = Path(path).resolve(strict=True)
    data = path.read_bytes()
    doc = tomllib.loads(data.decode("utf-8-sig"))
    if set(doc) - {"server", "models", "profiles", "reconfigure", "guard", "benchmark"}:
        raise ValueError("Unknown runtime settings: " + ", ".join(sorted(set(doc) - {
            "server", "models", "profiles", "reconfigure", "guard", "benchmark"})))
    server, models, profiles = doc.get("server", {}), doc.get("models", {}), doc.get("profiles", {})
    rec, guard, bench = doc.get("reconfigure", {}), doc.get("guard", {}), doc.get("benchmark", {})
    host = server.get("host", "127.0.0.1")
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("server.host must be a loopback address")
    env = server.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise ValueError("server.env must map names to strings")
    if not models or not profiles:
        raise ValueError("Define at least one model and one profile")
    checked_models = {}
    for name, model in models.items():
        if not isinstance(model, dict) or len(set(model) & {"hf", "gguf"}) != 1 or set(model) - {"hf", "gguf"}:
            raise ValueError(f"models.{name} needs exactly one of hf or gguf")
        checked_models[name] = model
    checked_profiles = {}
    for name, profile in profiles.items():
        if not isinstance(profile, dict) or profile.get("model") not in checked_models:
            raise ValueError(f"profiles.{name}.model must name a defined model")
        values = {key: _int(profile, key, *LIMITS[key]) for key in TUNABLE}
        if values["ubatch"] > values["batch"]:
            raise ValueError(f"profiles.{name}: ubatch cannot exceed batch")
        checked_profiles[name] = {"model": profile["model"], **values,
                                  "extra_args": _strings(profile.get("extra_args", []), f"profiles.{name}.extra_args")}
    state_dir = Path(server.get("state_dir", path.parent / "state"))
    if not state_dir.is_absolute():
        state_dir = path.parent / state_dir
    if set(guard) - {"owner_file", "owner_name", "actors"}:
        raise ValueError("[guard] accepts owner_file, owner_name and actors")
    owner_name = guard.get("owner_name", "harness")
    owner_file = guard.get("owner_file")
    if not isinstance(owner_file, str) or not owner_file:
        raise ValueError("guard.owner_file is required")
    return {
        "path": str(path), "sha256": digest(data),
        "command": _strings(server.get("command"), "server.command"),
        "args": _strings(server.get("args", []), "server.args"),
        "host": host, "port": _int(server, "port", 1, 65535),
        "env": env, "startup_timeout": _int(server, "startup_timeout_seconds", 5, 900, 180),
        "state_dir": state_dir, "models": checked_models, "profiles": checked_profiles,
        "min_interval": _int(rec, "min_interval_seconds", 0, 86400, 600),
        "max_per_hour": _int(rec, "max_per_hour", 1, 30, 3),
        "pause_timeout": _int(rec, "pause_timeout_seconds", 5, 1800, 180),
        "owner_file": owner_file, "owner_name": owner_name,
        "guard_actors": guard_actors(guard, owner_name),
        "bench_tokens": _int(bench, "tokens", 64, 32768, 3000),
        "bench_runs": _int(bench, "runs", 1, 10, 3),
        "bench_predict": _int(bench, "n_predict", 1, 512, 32),
    }


def guard_actors(guard, owner_name):
    """[guard] actors: GPU owner name -> the actors that may start, stop or change the server while
    that owner holds the GPU. Without the table: the harness owner, for claude and operator only."""
    table = guard.get("actors", {owner_name: ["claude", "operator"]})
    if not isinstance(table, dict) or not table or not all(
            isinstance(name, str) and name and isinstance(actors, list) and actors
            and all(actor in ACTORS for actor in actors) for name, actors in table.items()):
        raise ValueError("guard.actors must map owner names to nonempty lists of " + ", ".join(ACTORS))
    return {name: list(dict.fromkeys(actors)) for name, actors in table.items()}


def allowance(project_path):
    """The project's [runtime] table, or nothing allowed when there is no project settings file."""
    if not project_path:
        return {"allowed_profiles": [], "ranges": {}}
    document = tomllib.loads(Path(project_path).read_text(encoding="utf-8-sig"))
    return project.runtime_allowance(document.get("runtime", {}))


def base_url(cfg):
    return f"http://{cfg['host']}:{cfg['port']}"


def paths(cfg):
    folder = cfg["state_dir"]
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "state.json", folder / "audit.jsonl", folder


# --- facts ---------------------------------------------------------------------------------

def http(cfg, path, payload=None, timeout=3):
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(base_url(cfg) + path, data=data, headers={"Content-Type": "application/json"})
    with HTTP.open(request, timeout=timeout) as response:
        return json.load(response)


def health(cfg):
    try:
        return http(cfg, "/health").get("status") == "ok"
    except (OSError, ValueError):
        return False


def props(cfg):
    data = http(cfg, "/props")
    return {"model": data.get("model_alias"), "build": data.get("build_info"),
            "vision": bool((data.get("modalities") or {}).get("vision")),
            "n_ctx": data["default_generation_settings"]["n_ctx"], "slots": data.get("total_slots")}


def vram():
    try:
        out = procs.run(["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5, check=False).stdout.strip().splitlines()
        used, total = (int(v) for v in out[0].split(","))
        return {"used_mib": used, "total_mib": total}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def owner(cfg):
    """Return the GPU owner named in the coordinator's file, or None if it is missing/unreadable."""
    try:
        lines = [line.strip() for line in Path(cfg["owner_file"]).read_text(encoding="utf-8-sig").splitlines()]
        return next((line for line in lines if line), None)
    except OSError:
        return None


def read_state(cfg):
    state_file, _, _ = paths(cfg)
    try:
        return json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def managed(cfg):
    state = read_state(cfg)
    return state if state and jobs.alive(state.get("process")) else None


def audit(cfg, name, actor, reason, result):
    _, log, _ = paths(cfg)
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"name": name, "actor": actor, "reason": reason, "result": result,
                                 "at": time.time()}, ensure_ascii=False) + "\n")


def history(cfg):
    _, log, _ = paths(cfg)
    try:
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        return []


def status(cfg, allowed=None):
    state = managed(cfg)
    up = health(cfg)
    result = {"status": "running" if up else "stopped", "managed": bool(state and up),
              "external": bool(up and not state), "gpu_owner": owner(cfg), "vram": vram()}
    if state:
        result.update(profile=state["profile"], params=state["params"], process=state["process"],
                      actor=state.get("actor"), adopted=state.get("adopted", False), started_at=state["started_at"])
    if up:
        try:
            result["props"] = props(cfg)
        except (OSError, ValueError, KeyError) as error:
            result["props_error"] = str(error)
    changes = [event for event in history(cfg) if event["name"] in ("reconfigure", "start", "stop")]
    if changes:
        result["last_change"] = {key: changes[-1].get(key) for key in ("name", "actor", "reason", "at")}
        result["last_change"]["status"] = changes[-1]["result"].get("status")
    return result


def profiles(cfg, allowed):
    state = managed(cfg)
    return {"profiles": cfg["profiles"], "allowed_profiles": allowed["allowed_profiles"],
            "allowed_ranges": allowed["ranges"], "current": state and {"profile": state["profile"],
                                                                        "params": state["params"]},
            "rate_limit": {"min_interval_seconds": cfg["min_interval"], "max_per_hour": cfg["max_per_hour"],
                           **rate(cfg)}}


# --- parameters and policy -----------------------------------------------------------------

def resolve(cfg, profile, overrides):
    if profile not in cfg["profiles"]:
        raise ValueError("Unknown profile: " + str(profile))
    params = {key: value for key, value in cfg["profiles"][profile].items()}
    for key, value in (overrides or {}).items():
        if key not in TUNABLE or type(value) is not int or not LIMITS[key][0] <= value <= LIMITS[key][1]:
            raise ValueError(f"Invalid override {key}={value!r}")
        params[key] = value
    if params["ubatch"] > params["batch"]:
        raise ValueError("ubatch cannot exceed batch")
    return {"profile": profile, **params}


def permitted(allowed, profile, overrides):
    reasons = []
    if profile not in allowed["allowed_profiles"]:
        reasons.append(f"profile {profile} is not in the project's allowed_profiles")
    for key, value in (overrides or {}).items():
        bounds = allowed["ranges"].get(key)
        if not bounds or not bounds[0] <= value <= bounds[1]:
            reasons.append(f"{key}={value} is outside the project's allowed range {bounds}")
    return reasons


def rate(cfg):
    now = time.time()
    done = [event["at"] for event in history(cfg) if event["name"] == "reconfigure"
            and event["result"].get("status") in ("reconfigured", "rolled_back", "rollback_failed")]
    recent = [at for at in done if now - at < 3600]
    wait = 0
    if done and now - done[-1] < cfg["min_interval"]:
        wait = cfg["min_interval"] - (now - done[-1])
    if len(recent) >= cfg["max_per_hour"]:
        wait = max(wait, 3600 - (now - recent[0]))
    return {"recent_hour": len(recent), "retry_after_seconds": round(wait)}


def argv(cfg, params):
    model = cfg["models"][params["model"]]
    source = ["-hf", model["hf"]] if "hf" in model else ["-m", model["gguf"]]
    return [*cfg["command"], *cfg["args"], *source, "-c", str(params["ctx"]), "-b", str(params["batch"]),
            "-ub", str(params["ubatch"]), "--n-cpu-moe", str(params["n_cpu_moe"]), "-np", str(params["parallel"]),
            *params["extra_args"], "--host", cfg["host"], "--port", str(cfg["port"])]


def model_name(cfg, params):
    model = cfg["models"][params["model"]]
    return model.get("hf") or Path(model["gguf"]).name


def same_model(cfg, params, alias):
    """Whether /props model_alias is the profile's model. With -hf it is the repo:quant string; with -m
    llama.cpp reports the file path as the server spelled it (a full Windows path in b13016), so a
    gguf model is compared by file name, ignoring case and the kind of slash."""
    model = cfg["models"][params["model"]]
    if "hf" in model:
        return alias == model["hf"]
    name = str(alias or "").replace("\\", "/").rsplit("/", 1)[-1]
    return name.lower() == Path(model["gguf"]).name.lower()


# --- process control -----------------------------------------------------------------------

def launch(cfg, params):
    """Start the server and wait until /props shows the requested values. Kills it on failure."""
    _, _, folder = paths(cfg)
    log = folder / "logs" / f"server-{time.strftime('%Y%m%d-%H%M%S')}-{params['profile']}.log"
    log.parent.mkdir(exist_ok=True)
    started = time.monotonic()
    process, breakaway = jobs.spawn(argv(cfg, params), log, env={**os.environ, **cfg["env"]})
    identity = jobs.identity(process.pid)
    failure = None
    while True:
        if process.poll() is not None:
            failure = f"server exited with code {process.returncode}"
            break
        if health(cfg):
            try:
                applied = props(cfg)
            except (OSError, ValueError, KeyError) as error:
                failure = "props unavailable: " + str(error)
                break
            mismatch = []
            if applied["n_ctx"] != params["ctx"]:
                mismatch.append(f"n_ctx {applied['n_ctx']} != {params['ctx']}")
            if not same_model(cfg, params, applied["model"]):
                mismatch.append(f"model {applied['model']} != {model_name(cfg, params)}")
            if mismatch:
                failure = "applied values differ: " + "; ".join(mismatch)
                break
            return {"ok": True, "process": identity, "breakaway": breakaway, "props": applied, "log": str(log),
                    "startup_seconds": round(time.monotonic() - started, 2)}
        if time.monotonic() - started > cfg["startup_timeout"]:
            failure = f"startup timed out after {cfg['startup_timeout']} s"
            break
        time.sleep(0.5)
    jobs.kill_tree(process.pid)
    try:
        process.wait(15)
    except subprocess.TimeoutExpired:
        pass
    tail = log.read_bytes()[-1500:].decode("utf-8", errors="replace") if log.exists() else ""
    hint = "out of memory" if any(word in tail.lower() for word in ("out of memory", "failed to allocate",
                                                                       "cudamalloc")) else None
    return {"ok": False, "error": failure, "hint": hint, "log": str(log), "log_tail": tail,
            "startup_seconds": round(time.monotonic() - started, 2)}


def terminate(cfg, state, timeout=30):
    jobs.kill_tree(state["process"]["pid"])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not jobs.alive(state["process"]) and not health(cfg):
            return True
        time.sleep(0.3)
    return False


def record_state(cfg, params, launched, actor, adopted=False):
    state_file, _, _ = paths(cfg)
    state = {"profile": params["profile"], "params": params, "process": launched["process"],
             "props": launched.get("props"), "actor": actor, "started_at": time.time(), "adopted": adopted,
             "argv": None if adopted else argv(cfg, params), "config_sha256": cfg["sha256"]}
    atomic_write(state_file, json.dumps(state, ensure_ascii=False, indent=1).encode())
    return state


def take_model_lock(cfg, pause, reason):
    """Hold the development lock and the model lock, so no model job runs and nothing is answered
    while the server changes. Optionally ask running model jobs to pause at a checkpoint.
    Release with release_model_lock."""
    me = {**jobs.identity(), "job_id": "runtime"}
    url = base_url(cfg)
    slot, path = jobs.dev_lock_path(url), jobs.model_lock_path(url)
    deadline = time.monotonic() + cfg["pause_timeout"]
    paused = []
    have_slot = False
    while True:
        if not have_slot:
            holder = jobs.acquire(slot, me)
            have_slot = holder is True
        if have_slot:
            holder = jobs.acquire(path, me)
            if holder is True:
                return me, paused, None
        if holder and not pause:
            if have_slot:
                jobs.release(slot, me)
            return None, paused, {"status": "model_busy", "holder": holder}
        if holder and holder.get("checkpoint") and holder.get("task_id") not in paused:
            request = {"mode": "checkpoint", "reason": "runtime change: " + reason, "actor": "harness",
                       "at": time.time()}
            atomic_write(jobs.stop_path(holder["checkpoint"]), json.dumps(request).encode())
            paused.append(holder.get("task_id"))
        if time.monotonic() > deadline:
            if have_slot:
                jobs.release(slot, me)
            return None, paused, {"status": "pause_timeout", "holder": holder}
        time.sleep(0.5)


def release_model_lock(cfg, me):
    url = base_url(cfg)
    jobs.release(jobs.model_lock_path(url), me)
    jobs.release(jobs.dev_lock_path(url), me)


def benchmark(cfg):
    """Prompt-processing and generation speed at a fixed input length, after one warm-up run."""
    words = " ".join(f"item{i} weight {i % 97}" for i in range(cfg["bench_tokens"]))
    tokens = http(cfg, "/tokenize", {"content": words}, timeout=30)["tokens"][:cfg["bench_tokens"]]
    prompt_ms, gen_tps = [], []
    for run in range(cfg["bench_runs"] + 1):
        data = http(cfg, "/completion", {"prompt": tokens, "n_predict": cfg["bench_predict"], "cache_prompt": False,
                                         "temperature": 0, "seed": run}, timeout=600)
        if run:
            prompt_ms.append(data["timings"]["prompt_ms"])
            gen_tps.append(data["timings"]["predicted_per_second"])
    return {"input_tokens": len(tokens), "runs": cfg["bench_runs"],
            "prompt_ms": {"median": round(statistics.median(prompt_ms), 1), "max": round(max(prompt_ms), 1)},
            "gen_tps": {"median": round(statistics.median(gen_tps), 2), "min": round(min(gen_tps), 2)}}


# --- operations ----------------------------------------------------------------------------

def guarded(cfg, actor):
    """Refuse unless the GPU owner file names an owner whose [guard] actors entry lists the actor."""
    current = owner(cfg)
    allowed = cfg["guard_actors"].get(current, []) if current else []
    if actor not in allowed:
        return {"status": "gpu_not_assigned", "gpu_owner": current, "actor": actor, "owner_file": cfg["owner_file"],
                "allowed_actors": allowed,
                "note": "Only the coordinator changes the owner file; the server is changed only by the actors "
                        "that [guard] actors lists for the current owner"}
    return None


def start(cfg, allowed, profile, overrides, reason, actor):
    if refusal := guarded(cfg, actor):
        return refusal
    params = resolve(cfg, profile, overrides)
    if actor in ("claude", "api") and (why := permitted(allowed, profile, overrides)):
        return {"status": "needs_operator_approval", "requested": params, "why": why}
    if managed(cfg) and health(cfg):
        return {"status": "already_running", "current": managed(cfg)["params"]}
    if health(cfg):
        return {"status": "external_server", "note": "A server not started by the harness is running; "
                "a person can register it once with the adopt command."}
    me, _, busy = take_model_lock(cfg, False, reason)
    if busy:
        return busy
    try:
        launched = launch(cfg, params)
        if launched["ok"]:
            record_state(cfg, params, launched, actor)
            result = {"status": "started", "params": params, **{k: launched[k] for k in (
                "props", "startup_seconds", "log", "breakaway")}}
        else:
            result = {"status": "start_failed", "params": params, **launched}
    finally:
        release_model_lock(cfg, me)
    audit(cfg, "start", actor, reason, result)
    return result


def stop(cfg, reason, actor, pause_jobs=False):
    if refusal := guarded(cfg, actor):
        return refusal
    state = managed(cfg)
    if not state:
        return {"status": "external_server" if health(cfg) else "not_running"}
    me, paused, busy = take_model_lock(cfg, pause_jobs, reason)
    if busy:
        return {**busy, "paused_tasks": paused}
    try:
        stopped = terminate(cfg, state)
        if stopped:
            paths(cfg)[0].unlink(missing_ok=True)
        result = {"status": "stopped" if stopped else "stop_failed", "profile": state["profile"],
                  "paused_tasks": paused}
    finally:
        release_model_lock(cfg, me)
    audit(cfg, "stop", actor, reason, result)
    return result


def reconfigure(cfg, allowed, profile, overrides, reason, actor, bench=False, force=False, pause_jobs=True):
    if refusal := guarded(cfg, actor):
        return refusal
    state = managed(cfg)
    if not state:
        return {"status": "external_server" if health(cfg) else "not_running",
                "note": "Reconfigure needs a server started (or adopted) by the harness."}
    profile = profile or state["profile"]
    params = resolve(cfg, profile, overrides)
    if actor in ("claude", "api") and (why := permitted(allowed, profile, overrides)):
        return {"status": "needs_operator_approval", "current": state["params"], "requested": params, "why": why}
    if params == state["params"]:
        return {"status": "unchanged", "params": params}
    limit = rate(cfg)
    if limit["retry_after_seconds"] > 0 and not (force and actor in PEOPLE):
        return {"status": "rate_limited", **limit}
    me, paused, busy = take_model_lock(cfg, pause_jobs, reason)
    if busy:
        return {**busy, "paused_tasks": paused}
    started = time.monotonic()
    result = {"from": state["params"], "to": params, "paused_tasks": paused}
    try:
        if bench:
            result["benchmark_before"] = benchmark(cfg)
        if not terminate(cfg, state):
            result["status"] = "stop_failed"
            return result
        launched = launch(cfg, params)
        if launched["ok"]:
            record_state(cfg, params, launched, actor)
            result.update(status="reconfigured", props=launched["props"], startup_seconds=launched["startup_seconds"],
                          log=launched["log"])
        else:
            result.update(failure={k: launched[k] for k in ("error", "hint", "log", "log_tail")})
            back = launch(cfg, state["params"])
            if back["ok"]:
                record_state(cfg, state["params"], back, state.get("actor", actor), state.get("adopted", False))
                result.update(status="rolled_back", props=back["props"])
            else:
                paths(cfg)[0].unlink(missing_ok=True)
                result.update(status="rollback_failed", rollback_error=back["error"], notify_operator=True)
        if bench and result["status"] in ("reconfigured", "rolled_back"):
            result["benchmark_after"] = benchmark(cfg)
    finally:
        release_model_lock(cfg, me)
        result["seconds"] = round(time.monotonic() - started, 1)
        audit(cfg, "reconfigure", actor, reason, result)
    if paused:
        result["next"] = "resume_workspace_task for each paused task"
    return result


def adopt(cfg, pid, profile, reason, actor="operator"):
    """Operator-only: register a server that was started outside the harness."""
    if actor not in PEOPLE:
        return {"status": "needs_operator_approval", "note": "adopt is an operator command"}
    if refusal := guarded(cfg, actor):
        return refusal
    if managed(cfg):
        return {"status": "already_managed"}
    process = jobs.identity(pid)
    if process["start"] is None or not health(cfg):
        return {"status": "not_running", "pid": pid}
    params = resolve(cfg, profile, None)
    applied = props(cfg)
    if applied["n_ctx"] != params["ctx"] or not same_model(cfg, params, applied["model"]):
        return {"status": "profile_mismatch", "props": applied, "profile": params}
    state = record_state(cfg, params, {"process": process, "props": applied}, actor, adopted=True)
    result = {"status": "adopted", "profile": profile, "process": process, "props": applied}
    audit(cfg, "adopt", actor, reason, result)
    return {**result, "state": state["profile"]}


# --- finding an external server (for adopt) -------------------------------------------

def listening_pids(port):
    """PIDs listening on the TCP port on this machine (netstat on Windows, lsof or ss elsewhere)."""
    if os.name == "nt":
        out = procs.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, errors="replace", timeout=10,
                        check=False).stdout
        found = set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING" \
                    and parts[1].rsplit(":", 1)[-1] == str(port) and parts[4].isdigit():
                found.add(int(parts[4]))
        return sorted(found)
    out = procs.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, text=True,
                    timeout=10, check=False).stdout
    return sorted({int(item) for item in out.split() if item.isdigit()})


FLAGS = {"-c": "ctx", "--ctx-size": "ctx", "-b": "batch", "--batch-size": "batch", "-ub": "ubatch",
         "--ubatch-size": "ubatch", "--n-cpu-moe": "n_cpu_moe", "-ncmoe": "n_cpu_moe", "-np": "parallel",
         "--parallel": "parallel", "-m": "gguf", "--model": "gguf", "-hf": "hf", "--hf-repo": "hf"}


def process_command_line(pid):
    """(executable path, command line) of a running process, or (None, None) when unreadable."""
    if os.name == "nt":
        script = (f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
                  "if ($p) { @{exe = $p.ExecutablePath; cmd = $p.CommandLine} | ConvertTo-Json -Compress }")
        out = procs.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                        capture_output=True, text=True, timeout=20, check=False).stdout.strip()
        try:
            data = json.loads(out)
            return data.get("exe"), data.get("cmd")
        except ValueError:
            return None, None
    try:
        parts = Path(f"/proc/{int(pid)}/cmdline").read_bytes().split(b"\0")
        words = [part.decode(errors="replace") for part in parts if part]
        return (os.readlink(f"/proc/{int(pid)}/exe") if words else None), subprocess.list2cmdline(words)
    except OSError:
        out = procs.run(["ps", "-o", "args=", "-p", str(int(pid))], capture_output=True, text=True, check=False)
        return None, out.stdout.strip() or None


def split_command_line(text):
    words = shlex.split(text, posix=False) if os.name == "nt" else shlex.split(text)
    return [word[1:-1] if len(word) >= 2 and word[0] == word[-1] == '"' else word for word in words]


def parse_server_args(words):
    """The profile values a llama-server command line sets: ctx, batch, ubatch, n_cpu_moe, parallel,
    and gguf or hf. Unparseable numbers are left out."""
    found = {}
    for flag, value in zip(words, words[1:]):
        key = FLAGS.get(flag)
        if not key:
            continue
        if key in ("gguf", "hf"):
            found[key] = value
        elif value.lstrip("-").isdigit():
            found[key] = int(value)
    return found


def profile_candidates(cfg, found):
    """Profiles whose values match what the command line sets, best first, with the differences."""
    rows = []
    for name, profile in cfg["profiles"].items():
        model = cfg["models"][profile["model"]]
        differences = {key: {"profile": profile[key], "process": found.get(key)} for key in TUNABLE
                       if found.get(key, profile[key]) != profile[key]}
        source = "hf" if "hf" in model else "gguf"
        if source in found:
            same = found[source] == model[source] if source == "hf" else \
                Path(found[source]).name.lower() == Path(model[source]).name.lower()
            if not same:
                differences["model"] = {"profile": model[source], "process": found[source]}
        rows.append({"profile": name, "matches": not differences, "differences": differences})
    return sorted(rows, key=lambda row: len(row["differences"]))


def find_server(cfg):
    """API-4: the process listening on the server port, its command line and the profiles it matches,
    so adopt needs no PID typed by hand. Reads only; adopt still checks /props."""
    pids = listening_pids(cfg["port"])
    servers = []
    for pid in pids:
        exe, command = process_command_line(pid)
        found = parse_server_args(split_command_line(command)) if command else {}
        servers.append({"pid": pid, "executable": exe, "command_line": command, "values": found,
                        "candidates": profile_candidates(cfg, found) if command else []})
    return {"port": cfg["port"], "listening": servers}


# --- GPU owner -----------------------------------------------------------------------------

OWNER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def owner_history(cfg):
    return Path(cfg["owner_file"]).with_name("gpu-owner-history.jsonl")


def set_owner(cfg, name, reason, actor):
    """Operator-only: hand the GPU to another owner. Refused while a model job holds the model lock or
    a runtime job runs. Writes the owner file atomically and appends the change to the history next
    to it and to the runtime audit log. COORDINATION.md is the coordinator's and is not touched."""
    if actor not in PEOPLE:
        return {"status": "needs_operator_approval", "note": "set-owner is an operator command"}
    if not isinstance(name, str) or not OWNER_NAME.fullmatch(name):
        raise ValueError("The owner name must be 1 to 64 letters, digits, '.', '_' or '-'")
    holder = jobs.model_busy(base_url(cfg))
    if holder:
        return {"status": "model_busy", "holder": holder}
    _, _, folder = paths(cfg)
    holder = jobs._read(folder / "runtime.lock")
    if holder and jobs.alive(holder):
        return {"status": "runtime_busy", "holder": holder}
    previous = owner(cfg)
    if previous == name:
        return {"status": "unchanged", "gpu_owner": name}
    atomic_write(Path(cfg["owner_file"]), (name + "\n").encode())
    change = {"from": previous, "to": name, "actor": actor, "reason": reason, "at": time.time()}
    with owner_history(cfg).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(change, ensure_ascii=False) + "\n")
    result = {"status": "owner_set", "from": previous, "to": name,
              "allowed_actors": cfg["guard_actors"].get(name, [])}
    audit(cfg, "set_owner", actor, reason, result)
    return result


# --- command line --------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(prog="qwen_local_harness.runtime", description=__doc__)
    p.add_argument("command", choices=("status", "profiles", "start", "stop", "reconfigure", "adopt", "find-server",
                                       "set-owner"))
    p.add_argument("--config", default=os.environ.get("QWEN_RUNTIME_CONFIG"))
    p.add_argument("--project", default=os.environ.get("QWEN_PROJECT_CONFIG"))
    p.add_argument("--actor", choices=ACTORS, default="operator")
    p.add_argument("--owner", help="set-owner: the new GPU owner name")
    p.add_argument("--reason")
    p.add_argument("--profile")
    p.add_argument("--set", action="append", default=[], metavar="KEY=INT", help="Override ctx, batch, ubatch, n_cpu_moe or parallel")
    p.add_argument("--benchmark", action="store_true")
    p.add_argument("--pause-jobs", action="store_true")
    p.add_argument("--force", action="store_true", help="Operator only: ignore the restart rate limit")
    p.add_argument("--pid", type=int)
    return p


def cli(argv_):
    args = build_parser().parse_args(argv_)
    if not args.config:
        raise ValueError("Set --config or QWEN_RUNTIME_CONFIG")
    cfg = load(args.config)
    allowed = allowance(args.project)
    overrides = {}
    for item in args.set:
        key, _, value = item.partition("=")
        overrides[key] = int(value)
    if args.command == "status":
        return status(cfg)
    if args.command == "profiles":
        return profiles(cfg, allowed)
    if args.command == "find-server":
        return find_server(cfg)
    reason = (args.reason or "").strip()
    if not reason or len(reason) > 600:
        raise ValueError("A reason of 1 to 600 characters is required")
    if args.command == "start":
        return start(cfg, allowed, args.profile, overrides, reason, args.actor)
    if args.command == "stop":
        return stop(cfg, reason, args.actor, args.pause_jobs)
    if args.command == "reconfigure":
        return reconfigure(cfg, allowed, args.profile, overrides, reason, args.actor, args.benchmark, args.force)
    if args.command == "set-owner":
        if args.actor not in PEOPLE or not args.owner:
            raise ValueError("set-owner is an operator command and needs --owner")
        return set_owner(cfg, args.owner, reason, args.actor)
    if args.actor not in PEOPLE or args.pid is None or not args.profile:
        raise ValueError("adopt is an operator command and needs --pid and --profile")
    return adopt(cfg, args.pid, args.profile, reason, args.actor)


if __name__ == "__main__":
    try:
        print(json.dumps(cli(sys.argv[1:]), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as error:
        print(f"qwen_local_harness.runtime: {error}", file=sys.stderr)
        raise SystemExit(2)
