"""Automatic gate: harness-run tests (facts) plus a recorded reviewer verdict (judgment).

The harness runs only the operator's fixed command from qwen-project.toml and binds the
outcome to the request ID and SHA-256 of the tested snapshot. A reviewer (Claude) can
approve or reject that exact snapshot but can never create or alter a test result.
"""
import difflib
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import behavior, jobs, procs, project, scope
from .workspace import atomic_write, digest

SKIP_DIRS = scope.SKIP_DIRS
INLINE_MANIFEST = 5000   # larger baselines are stored once, outside the frequently rewritten checkpoint
ENV_KEEP = ("SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP", "COMSPEC", "HOME",
            "USERPROFILE", "LANG", "LC_ALL")


def is_auto(state):
    return state.get("project", {}).get("autonomy", "manual") != "manual"


# --- deterministic facts about the workspace -------------------------------------------

def manifest(root):
    """SHA-256 of every regular file below root, skipping caches and VCS metadata."""
    root = Path(root)
    entries = {}
    for current, folders, names in os.walk(root):
        folders[:] = sorted(name for name in folders if name not in SKIP_DIRS
                            and scope.traversable(Path(current) / name))
        for name in sorted(names):
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            hasher = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1 << 20), b""):
                    hasher.update(chunk)
            entries[relative] = hasher.hexdigest()
    return entries


def protected_manifest(entries, patterns):
    return {path: sha for path, sha in entries.items()
            if scope.is_protected(path, patterns)}


def write_scope(state):
    """(write paths, write patterns, protected patterns) of a task."""
    return (state.get("write_paths") or [], state.get("write_patterns") or [],
            (state.get("project") or {}).get("protected_patterns", []))


def scope_report(entries, baseline, write_paths, patterns=(), protected=()):
    changed = sorted(path for path in set(entries) | set(baseline)
                     if entries.get(path) != baseline.get(path))
    return {"changed": changed, "out_of_scope": [path for path in changed
                                                 if not scope.writable(path, write_paths, patterns, protected)]}


def baseline_path(checkpoint):
    return Path(checkpoint).with_name("baseline.json")


def review_diff(files, checkpoint, write_paths, limit=6000, patterns=(), protected=()):
    saved = json.loads(baseline_path(checkpoint).read_text(encoding="utf-8"))
    parts = []
    # Pattern files: those there now and those there at the start (a removed file shows as deleted).
    extra = sorted({*scope.pattern_files(files.root, patterns, protected),
                    *(path for path in saved if scope.writable(path, (), patterns, protected))} - set(write_paths))
    for path in [*write_paths, *extra]:
        before = saved.get(path)
        try:
            after = files.read_bytes(files.path(path)).decode("utf-8-sig")
        except (ValueError, OSError):
            after = None
        if before == after:
            continue
        if before is None and after == "":
            parts.append(f"--- /dev/null\n+++ b/{path}\n")
            continue
        parts.append("".join(difflib.unified_diff(
            (before or "").splitlines(True), (after or "").splitlines(True),
            fromfile="a/" + path if before is not None else "/dev/null",
            tofile="b/" + path if after is not None else "/dev/null")))
    text = "".join(parts)
    return {"diff": text[:limit], "diff_truncated": len(text) > limit}


# --- task setup and guards ---------------------------------------------------------------

def configure(files, state, checkpoint, settings):
    """Bind a new task to the operator's settings, the protected files and a baseline."""
    entries = manifest(files.root)
    state["write_paths"] = settings["write_paths"]
    if settings.get("narrowed"):
        state["narrowed"] = True
    patterns = settings.get("write_patterns") or []
    if patterns:
        state["write_patterns"] = patterns
        state["pattern_limit"] = settings["pattern_limit"]
        state["total_budget"] = True
    state["behavior"] = behavior.configure(files, settings["write_paths"], settings["max_runs"], patterns,
                                           settings["protected"], project_task=True)
    state["project"] = {
        "path": settings["path"], "sha256": settings["sha256"], "autonomy": settings["autonomy"],
        "protected": protected_manifest(entries, settings["protected"]),
        "protected_patterns": settings["protected"], "baseline": entries,
        "max_rejects": settings["max_rejects"], "rejects": 0,
        "limits": settings["limits"], "started_at": time.time(),
        "agent": settings.get("agent", {"mode": "auto"}),
    }
    if len(entries) > INLINE_MANIFEST:
        path = Path(checkpoint).with_suffix(".manifest.json")
        raw = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode()
        atomic_write(path, raw)
        state["project"].pop("baseline")
        state["project"]["manifest"] = {"path": str(path.resolve()), "sha256": digest(raw)}
    if "instructions" in settings:
        state["project"]["instructions"] = settings["instructions"]
    state["reviews"] = []
    texts = {}
    for path in [*settings["write_paths"], *scope.pattern_files(files.root, patterns, settings["protected"])]:
        try:
            texts[path] = files.read_bytes(files.path(path)).decode("utf-8-sig")
        except (ValueError, OSError):
            texts[path] = None
    atomic_write(baseline_path(checkpoint), json.dumps(texts, ensure_ascii=False).encode())
    # Keep exact bytes for an optional applyable patch, including BOMs and line endings.
    raw = {}
    total = 0
    for path in texts:
        try:
            data = files.read_bytes(files.path(path))
        except (ValueError, OSError):
            if path in entries:
                raw = None
                break
            raw[path] = None
            continue
        if entries.get(path) != digest(data):
            raw = None
            break
        total += len(data)
        if total > 16_000_000:
            raw = None
            break
        raw[path] = base64.b64encode(data).decode("ascii")
    if raw is not None:
        atomic_write(Path(checkpoint).with_name("baseline-bytes.json"), json.dumps(raw).encode())
    else:
        Path(checkpoint).with_name("baseline-bytes.json").unlink(missing_ok=True)


def baseline_entries(meta):
    """Load a hash-bound external baseline, or a small or legacy inline one."""
    if "baseline" in meta:
        return meta["baseline"]
    record = meta["manifest"]
    raw = Path(record["path"]).read_bytes()
    if digest(raw) != record["sha256"]:
        raise ValueError("Task baseline changed")
    return json.loads(raw)


def task_remaining(state):
    """Seconds left under [limits] max_task_minutes, or None when the task has no such limit."""
    meta = state.get("project") or {}
    limits = meta.get("limits")
    if not limits or "started_at" not in meta:
        return None
    return meta["started_at"] + limits["max_task_minutes"] * 60 - time.time()


def guard(files, state):
    """Return a halt reason when settings, protected files or out-of-scope files changed."""
    meta = state.get("project")
    if not meta:
        return None
    try:
        if project.current_sha256(meta["path"]) != meta["sha256"]:
            return {"reason": "config_changed", "path": meta["path"]}
    except OSError:
        return {"reason": "config_changed", "path": meta["path"], "error": "unreadable"}
    if instructions := meta.get("instructions"):
        try:
            if project.current_sha256(instructions["path"]) != instructions["sha256"]:
                return {"reason": "instructions_changed", "path": instructions["path"]}
        except OSError:
            return {"reason": "instructions_changed", "path": instructions["path"], "error": "unreadable"}
    left = task_remaining(state)
    if left is not None and left <= 0:
        return {"reason": "time_limit", "limit_minutes": meta["limits"]["max_task_minutes"]}
    entries = manifest(files.root)
    now = protected_manifest(entries, meta["protected_patterns"])
    if now != meta["protected"]:
        changed = sorted(p for p in set(now) | set(meta["protected"]) if now.get(p) != meta["protected"].get(p))
        return {"reason": "protected_changed", "paths": changed[:20]}
    try:
        baseline = baseline_entries(meta)
    except (ValueError, OSError, KeyError):
        return {"reason": "baseline_unavailable"}
    report = scope_report(entries, baseline, *write_scope(state))
    if report["out_of_scope"]:
        return {"reason": "out_of_scope_change", "paths": report["out_of_scope"][:20]}
    if state.get("write_patterns"):
        count = len(scope.task_files(files.root, state))
        if count > state["pattern_limit"]:
            return {"reason": "needs_operator_config", "detail": "pattern_limit", "files": count,
                    "limit": state["pattern_limit"],
                    "note": "More files match write.patterns than [write] max_pattern_files allows."}
    return None


def halt(state, detail):
    state["halted"] = {**detail, "at": time.time(), "notify_operator": True}
    state["pause_reason"] = "halted"
    return {"status": "halted", **state["halted"]}


# --- gate status ---------------------------------------------------------------------------

def plan_hash(state):
    # Progress, next action and evidence are not part of the proposed test cases.
    plan = state.get("plan") or {}
    normalized = {k:v for k,v in plan.items() if k not in ("next","evidence","steps")}
    normalized["steps"] = [step["text"].strip() for step in plan.get("steps", [])]
    return digest(json.dumps(normalized, sort_keys=True, ensure_ascii=False).encode())


def approved(state, stage, sha):
    event = state["flow"].get(stage, {})
    return event.get("verdict") == "approve" and event.get("sha256") == sha


def stage_needed(files, state):
    if "flow" not in state:
        return None
    if not state.get("plan") or not approved(state, "plan", plan_hash(state)):
        return "plan"
    if not approved(state, "implementation", behavior.snapshot(files, state["behavior"])):
        return "implementation"
    return None


def stage_review(files, state, review, checkpoint):
    flow = state.get("flow")
    stage = review["stage"]
    if not flow or stage not in ("plan", "implementation") or not is_auto(state):
        return {"status": "invalid_stage"}
    if reason := guard(files, state):
        return halt(state, reason)
    if not state.get("plan") or stage_needed(files, state) != stage:
        return {"status": "wrong_stage"}
    sha = plan_hash(state) if stage == "plan" else behavior.snapshot(files, state["behavior"])
    if review.get("sha256") != sha:
        return {"status": "stale_review", "current_sha256": sha}
    verdict = review.get("verdict")
    reasons = review.get("reasons")
    if verdict not in ("approve", "reject", "receive") or not isinstance(reasons, str) or not 0 < len(reasons.strip()) <= 1200:
        raise ValueError("Invalid stage review")
    event = dict(stage=stage, sha256=sha, verdict=verdict, reasons=reasons.strip(),
                 actor=flow["parent"], at=time.time(), id=str(uuid.uuid4()))
    flow["events"].append(event)
    flow[stage] = event
    flow.pop("result", None)
    if stage == "plan":
        flow.pop("implementation", None)
    state["final"] = None
    if verdict == "reject":
        state["behavior"]["pending"] = None
        state["reviewer_note"] = reasons
        state["pause_reason"] = "review_rejected"
        state["recent_calls"] = []
    elif verdict == "approve":
        state["pause_reason"] = "gate_required" if stage == "implementation" else "plan_approved"
    return {"status": {"approve":"approved", "reject":"rejected", "receive":"received"}[verdict], "review":event}


def current_review(files, state):
    sha = behavior.snapshot(files, state["behavior"])
    if "flow" in state:
        row = state["flow"].get("result", {})
        tested = behavior.latest(files, state["behavior"])
        if tested and not stage_needed(files, state) and row.get("request_id") == tested["request_id"]:
            return row
        return None
    return next((row for row in reversed(state.get("reviews", [])) if row["sha256"] == sha), None)


def status(files, state):
    """Unified finish condition. Manual keeps the operator contract; auto requires AND."""
    gate = state.get("behavior")
    if not gate:
        return None
    verdict = behavior.finish_status(files, gate)
    if not is_auto(state) or not verdict["accepted"]:
        return verdict
    if verdict["result"].get("source") != "harness":
        return {"accepted": False, "error": "Automatic mode requires a harness-run test result.",
                "latest": verdict["result"]}
    review = current_review(files, state)
    if not review or review["verdict"] != "approve":
        return {"accepted": False, "error": "An approving review of the current source is required.",
                "result": verdict["result"], "review": review}
    return {"accepted": True, "result": verdict["result"], "review": review}


# --- running the fixed test command --------------------------------------------------------

def _command(argv):
    first = sys.executable if argv[0] == "{python}" else shutil.which(argv[0])
    if not first:
        raise ValueError("Gate command not found: " + argv[0])
    return [first, *argv[1:]]


def _environment():
    env = {key: os.environ[key] for key in ENV_KEEP if key in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    return env


def _execute(argv, cwd, timeout, checkpoint=None, extra_env=None):
    options = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    start = time.monotonic()
    process = procs.popen(argv, cwd=cwd, env={**_environment(), **(extra_env or {})}, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **options)
    # The gate runs in its own process group / session; record it so task_stop(now) can end it
    # even after the runner that started it has been killed.
    marker = jobs.gate_path(checkpoint) if checkpoint else None
    if marker:
        atomic_write(marker, json.dumps(jobs.identity(process.pid)).encode())
    deadline = start + timeout
    timed_out = stopped = False
    try:
        while True:
            try:
                output, _ = process.communicate(timeout=min(0.5, max(deadline - time.monotonic(), 0.01)))
                break
            except subprocess.TimeoutExpired:
                stopped = bool(checkpoint and jobs.stop_requested(checkpoint))
                timed_out = time.monotonic() >= deadline
                if stopped or timed_out:
                    jobs.kill_tree(process.pid)
                    output, _ = process.communicate()
                    break
    finally:
        if marker:
            marker.unlink(missing_ok=True)
    return {"exit_code": process.returncode, "timed_out": timed_out, "stopped": stopped,
            "output": output.decode("utf-8", errors="replace"),
            "duration_ms": round((time.monotonic() - start) * 1000)}


def parse(kind, output, exit_code, timed_out):
    passed = failed = 0
    failures = []
    if kind == "unittest":
        ran = re.findall(r"^Ran (\d+) tests? in", output, re.M)
        summary = re.findall(r"^FAILED \(([^)]*)\)", output, re.M)
        counts = dict(re.findall(r"(\w+)=(\d+)", summary[-1])) if summary else {}
        failed = int(counts.get("failures", 0)) + int(counts.get("errors", 0))
        skipped = int(counts.get("skipped", 0)) + int(counts.get("expected failures", 0))
        if ran:
            passed = max(int(ran[-1]) - failed - skipped, 0)
        failures = [f"{kind_}: {name}" for kind_, name in re.findall(r"^(FAIL|ERROR): (.+)$", output, re.M)]
    elif kind == "pytest":
        lines = [line for line in output.splitlines() if re.search(r"\d+ (passed|failed|errors?)\b", line)]
        if lines:
            counts = re.findall(r"(\d+) (passed|failed|errors?)\b", lines[-1])
            passed = sum(int(n) for n, word in counts if word == "passed")
            failed = sum(int(n) for n, word in counts if word != "passed")
        failures = re.findall(r"^(?:FAILED|ERROR) (\S+)", output, re.M)
    if timed_out:
        failed, failures = max(failed, 1), ["timeout"] + failures
    elif exit_code == 0 and passed + failed == 0 and kind == "exit_code":
        passed = 1
    elif passed + failed == 0 and kind != "exit_code":
        failed, failures = 1, [f"No test results detected (exit code {exit_code})"]
    if exit_code != 0 and failed == 0:
        failed, failures = 1, [f"exit code {exit_code}"]
    failures = [item.strip()[:280] for item in failures if item.strip()][:12]
    if failed and not failures:
        failures = [f"{failed} failing test(s); see log"]
    return passed, failed, failures


def run_named_check(files, state, checkpoint, name):
    """Run an operator-registered supplementary check; it never substitutes for the main gate."""
    if not is_auto(state):
        return {"status": "disabled_in_manual_mode"}
    if reason := guard(files, state):
        return halt(state, reason)
    settings = project.load(state["project"]["path"], files.root)
    check = settings["checks"].get(name)
    if not check:
        return {"status": "unknown_check", "available": sorted(settings["checks"])}
    before = behavior.snapshot(files, state["behavior"])
    outcome = _execute(_command(check["command"]), files.root, settings["timeout_seconds"], checkpoint)
    if outcome["stopped"]:
        return {"status": "stopped", "name": name}
    if reason := guard(files, state):
        return halt(state, {**reason, "during": "named_check"})
    if behavior.snapshot(files, state["behavior"]) != before:
        return halt(state, {"reason": "source_changed_during_gate"})
    passed, failed, failures = parse(check["result"], outcome["output"], outcome["exit_code"], outcome["timed_out"])
    log = Path(checkpoint).with_name(f"check-{uuid.uuid4()}.log")
    atomic_write(log, outcome["output"].encode("utf-8"))
    result = {"status": "passed" if failed == 0 and outcome["exit_code"] == 0 else "failed", "name": name,
              "sha256": before, "passed": passed, "failed": failed, "failures": failures,
              "exit_code": outcome["exit_code"], "timed_out": outcome["timed_out"],
              "duration_ms": outcome["duration_ms"], "config_sha256": settings["sha256"],
              "command_sha256": digest(json.dumps(check["command"]).encode()), "log_path": str(log)}
    state.setdefault("named_checks", []).append(result)
    return {**result, "output_tail": outcome["output"][-1500:],
            "note": "Supplementary check only; the main gate and review are still required."}


def run_gate(files, state, checkpoint):
    """Run the operator's fixed command for the current snapshot and record the outcome."""
    if not is_auto(state):
        return {"status": "disabled_in_manual_mode"}
    if state.get("halted"):
        return {"status": "halted", **state["halted"]}
    if reason := guard(files, state):
        return halt(state, reason)
    if stage := stage_needed(files, state):
        return {"status": "review_required", "stage": stage}
    settings = project.load(state["project"]["path"], files.root)
    gate = state["behavior"]
    if gate["pending"] and behavior.snapshot(files, gate) != gate["pending"]["sha256"]:
        behavior.refresh_request(files, gate)
    requested = behavior.request_check(files, gate) if not gate["pending"] else {
        "status": "operator_review_required", **gate["pending"]}
    if requested.get("status") == "behavior_budget_exhausted":
        return halt(state, {"reason": "gate_budget_exhausted", "limit": gate["limit"]})
    if requested.get("status") != "operator_review_required":
        return {"status": "already_tested", "result": requested,
                **review_diff(files, checkpoint, state["write_paths"], patterns=write_scope(state)[1],
                              protected=write_scope(state)[2])}
    pending = gate["pending"]
    argv = _command(settings["command"])
    outcome = _execute(argv, files.root, settings["timeout_seconds"], checkpoint)
    if outcome["stopped"]:
        state["pause_reason"] = "stopped_by_request"
        return {"status": "stopped", "request_id": pending["request_id"], "sha256": pending["sha256"],
                "duration_ms": outcome["duration_ms"], "note": "No result was recorded; the request stays pending."}
    if reason := guard(files, state):
        gate["pending"] = None
        return halt(state, {**reason, "during": "gate"})
    if behavior.snapshot(files, gate) != pending["sha256"]:
        gate["pending"] = None
        return halt(state, {"reason": "source_changed_during_gate"})
    passed, failed, failures = parse(settings["result"], outcome["output"], outcome["exit_code"],
                                     outcome["timed_out"])
    log = Path(checkpoint).with_name(f"gate-{pending['request_id']}.log")
    atomic_write(log, outcome["output"].encode("utf-8"))
    entry = {"request_id": pending["request_id"], "sha256": pending["sha256"],
             "passed": passed, "failed": failed, "failures": failures,
             "status": "passed" if failed == 0 and outcome["exit_code"] == 0 else "failed",
             "source": "harness", "exit_code": outcome["exit_code"], "timed_out": outcome["timed_out"],
             "duration_ms": outcome["duration_ms"], "config_sha256": settings["sha256"],
             "command_sha256": digest(json.dumps(settings["command"]).encode()), "log_path": str(log)}
    if "manifest" in pending:
        entry["manifest"] = pending["manifest"]
    gate["results"].append(entry)
    gate["pending"] = None
    state["pause_reason"] = "review_required" if entry["status"] == "passed" else "gate_failed"
    tail = outcome["output"][-1500:]
    return {"status": entry["status"], "result": entry, "output_tail": tail,
            "scope": scope_report(manifest(files.root), baseline_entries(state["project"]), *write_scope(state)),
            **review_diff(files, checkpoint, state["write_paths"], patterns=write_scope(state)[1],
                          protected=write_scope(state)[2])}


# --- Qwen's own test runs (run_tests) ------------------------------------------------------

UNITTEST_SELECTOR = re.compile(r"[A-Za-z_][\w.]*")
PYTEST_SELECTOR = re.compile(r"[\w./-]+\.py(::[\w\[\]-]+)*")
SELF_TEST_NOTE = ("Self-test result for your information only: it does not count for the gate. "
                  "Call request_behavior when the change is ready.")
SELF_TEST_TIMEOUT_NOTE = ("The tests did not finish within {seconds} s. This run was not counted. The full tests take "
                          "longer: pass a selector for one test, or call request_behavior when the change is ready.")
SELF_TEST_CACHED_NOTE = ("These files were already tested without a selector; this is that result, not a new run. "
                         "Change the files first, or call request_behavior when the change is ready.")


def self_test_command(argv, kind, selector, protected):
    """The gate command narrowed to `selector`, and the extra environment it needs. Raises
    ValueError for a malformed selector, one outside the protected test files, or a command that
    cannot be narrowed. Only the selector comes from Qwen; options and the command stay fixed."""
    if not selector:
        return argv, {}
    if len(selector) > 200:
        raise ValueError("Keep the selector within 200 characters")
    if kind == "unittest" and "unittest" in argv and UNITTEST_SELECTOR.fullmatch(selector):
        parts = selector.split(".")
        modules = {"/".join(parts[:end]) + ".py" for end in range(1, len(parts) + 1)}
        if not any(path == module or path.endswith("/" + module) for path in protected for module in modules):
            raise ValueError("The selector must name a test in the protected test files")
        # -k keeps discovery (and isolated mode) as configured and runs only the matching tests.
        return argv + ["-k", selector], {}
    if kind == "pytest" and any("pytest" in part for part in argv) and PYTEST_SELECTOR.fullmatch(selector):
        if selector.split("::")[0] not in protected:
            raise ValueError("The selector must name a test in the protected test files")
        return argv + [selector], {}
    if kind == "unittest":
        raise ValueError("Use a unittest name such as test_module.TestClass.test_method")
    if kind == "pytest":
        raise ValueError("Use a pytest node id such as tests/test_x.py::test_name")
    raise ValueError("This project's test command does not take a selector; omit it")


def run_self_test(files, state, checkpoint, selector=None):
    """Run the operator's test command (optionally narrowed) for Qwen's information. The result is
    kept in state["self_tests"], never in the gate's results, and does not use the gate's runs."""
    if not is_auto(state) or not state.get("behavior"):
        raise ValueError("run_tests is available only with an automatic test gate")
    limits = state["project"]["limits"]
    if not selector:
        # A full run on files already fully tested repeats it: return that result instead.
        current = behavior.snapshot(files, state["behavior"])
        earlier = next((entry for entry in reversed(state.get("self_tests", []))
                        if entry["selector"] is None and entry["sha256"] == current
                        and entry["status"] in ("passed", "failed")), None)
        if earlier:
            if reason := guard(files, state):
                return halt(state, reason)
            return {**{key: earlier[key] for key in ("status", "passed", "failed", "failures", "duration_ms")},
                    "cached": True, "run": earlier["run"], "note": SELF_TEST_CACHED_NOTE}
    budget = limits.get("self_test_runs", project.SELF_TEST_RUNS)
    used = state.get("self_test_count", 0)
    if used >= budget:
        return {"status": "self_test_budget_exhausted", "limit": budget,
                "note": "Call request_behavior when the change is ready."}
    if reason := guard(files, state):
        return halt(state, reason)
    settings = project.load(state["project"]["path"], files.root)
    argv, extra_env = self_test_command(_command(settings["command"]), settings["result"], selector,
                                        state["project"]["protected"])
    timeout = min(limits.get("self_test_timeout_seconds", project.SELF_TEST_SECONDS), settings["timeout_seconds"])
    outcome = _execute(argv, files.root, timeout, checkpoint, extra_env)
    if outcome["stopped"]:
        state["pause_reason"] = "stopped_by_request"
        return {"status": "stopped", "note": "The self-test was stopped; no result was recorded."}
    if reason := guard(files, state):
        return halt(state, {**reason, "during": "self_test"})
    if outcome["timed_out"]:
        # Not a failure (no test_failed signal) and not a used run; recorded for the operator.
        entry = {"run": None, "selector": selector, "sha256": behavior.snapshot(files, state["behavior"]),
                 "status": "timed_out", "timeout_seconds": timeout, "duration_ms": outcome["duration_ms"],
                 "at": time.time()}
        state["self_tests"] = (state.get("self_tests", []) + [entry])[-16:]
        return {"status": "timed_out", "timeout_seconds": timeout, "duration_ms": outcome["duration_ms"],
                "runs_left": budget - used, "note": SELF_TEST_TIMEOUT_NOTE.format(seconds=timeout)}
    passed, failed, failures = parse(settings["result"], outcome["output"], outcome["exit_code"],
                                     outcome["timed_out"])
    number = used + 1
    state["self_test_count"] = number
    log = Path(checkpoint).with_name(f"self-test-{number}.log")
    atomic_write(log, outcome["output"].encode("utf-8"))
    entry = {"run": number, "selector": selector, "sha256": behavior.snapshot(files, state["behavior"]),
             "status": "passed" if failed == 0 and outcome["exit_code"] == 0 else "failed",
             "passed": passed, "failed": failed, "failures": failures, "exit_code": outcome["exit_code"],
             "timed_out": outcome["timed_out"], "duration_ms": outcome["duration_ms"], "log_path": str(log),
             "at": time.time()}
    state["self_tests"] = (state.get("self_tests", []) + [entry])[-16:]
    return {**{key: entry[key] for key in ("status", "passed", "failed", "failures", "timed_out", "duration_ms")},
            "output_tail": outcome["output"][-1500:], "runs_left": budget - number, "note": SELF_TEST_NOTE}


# --- reviewer verdicts ---------------------------------------------------------------------

REVIEW_FIELDS = {"sha256", "verdict", "reasons", "scope_checked", "claude_tokens"}


def submit_review(files, state, review):
    if not is_auto(state):
        return {"status": "disabled_in_manual_mode"}
    if state.get("halted"):
        return {"status": "halted", **state["halted"]}
    if not isinstance(review, dict) or not {"sha256", "verdict", "reasons"} <= set(review) <= REVIEW_FIELDS:
        raise ValueError("Invalid review fields")
    verdict, reasons = review["verdict"], review["reasons"]
    scope = review.get("scope_checked", [])
    tokens = review.get("claude_tokens")
    if (verdict not in ("approve", "reject") or not isinstance(reasons, str) or not reasons.strip()
            or len(reasons) > 1200 or not isinstance(scope, list) or len(scope) > 32
            or not all(isinstance(item, str) and 0 < len(item) <= 200 for item in scope)
            or not (tokens is None or (type(tokens) is int and tokens >= 0))):
        raise ValueError("Invalid review values")
    if reason := guard(files, state):
        return halt(state, reason)
    if stage := stage_needed(files, state):
        return {"status": "review_required", "stage": stage}
    current = behavior.snapshot(files, state["behavior"])
    if review["sha256"] != current:
        return {"status": "stale_review", "current_sha256": current}
    tested = behavior.latest(files, state["behavior"])
    if not tested or tested.get("source") != "harness" or tested["status"] != "passed":
        return {"status": "gate_not_passed", "latest": tested}
    entry = {"id": str(uuid.uuid4()), "sha256": current, "request_id": tested["request_id"],
             "verdict": verdict, "reasons": reasons.strip(), "scope_checked": scope,
             "claude_tokens": tokens, "at": time.time()}
    if "flow" in state:
        entry.update(actor=state["flow"]["parent"], stage="result")
        state["flow"]["result"] = entry
        state["flow"]["events"].append(entry)
    state["reviews"] = (state.get("reviews", []) + [entry])[-16:]
    if verdict == "approve":
        state["pause_reason"] = "ready_to_finalize"
        return {"status": "approved", "review": entry, "next": "resume_workspace_task with finalize=true"}
    meta = state["project"]
    meta["rejects"] += 1
    if meta["rejects"] > meta["max_rejects"]:
        return {**halt(state, {"reason": "review_budget_exhausted", "rejects": meta["rejects"]}), "review": entry}
    state["reviewer_note"] = entry["reasons"]
    state["recent_calls"] = []
    state["final"] = None
    state["pause_reason"] = "review_rejected"
    return {"status": "rejected", "review": entry, "rejects": meta["rejects"],
            "max_rejects": meta["max_rejects"], "next": "resume_workspace_task to let Qwen revise"}
