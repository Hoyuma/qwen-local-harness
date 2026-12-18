"""Prepare a project for delegation (stage 4): clone, a dedicated branch, a settings draft, and the
checks that make a parent folder ready.

    python -m qwen_local_harness.project_prepare --parent P --source S --base B --name N
    python -m qwen_local_harness.project_prepare --parent P --remove --reason R     (people only)

Layout of the parent folder (outside any repository):
    qwen-project.toml          written by a person; the only settings that count
    qwen-project.draft.toml    written here on the first call; never loaded (draft = true)
    repo/                      the clone, on the branch qwen/<name>-<yyyymmdd>; the delegated workspace
    sessions/                  checkpoints, audit logs and jobs
    prepare.json               what the first call did (source, base, branch, fork point, detection)
    prepared.json              written when every check passed; run_workspace_task compares against it

First call, no qwen-project.toml: clone (local sources only; the source is never written), create the
branch, look at the repository without running anything, write the draft, return needs_operator_config.
Second call, qwen-project.toml present: check the settings, the clone, the paths and the fixed tests
(the baseline must pass), then write prepared.json and return ready. Every result is JSON.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from . import autogate, procs, project, scope
from .workspace import Files, atomic_write, digest

SCHEMA = 1
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
BRANCH_PREFIX = "qwen/"
RESERVED = ("main", "master")
PROTECTED = ["tests/**", "test/**", "**/test_*.py", "**/*_test.py", "**/*.spec.*",
             "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py", "**/conftest.py",
             "package.json", "package-lock.json", ".github/**", "noxfile.py", "Makefile"]
SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", "dist", "build"}
LISTED = 40               # test and config files listed in the draft
GIT_SECONDS = 600


def git_env():
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return env


def git(*args, cwd=None, check=True):
    result = procs.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=GIT_SECONDS,
                       stdin=subprocess.DEVNULL, env=git_env())
    if check and result.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {(result.stderr or result.stdout).strip()[:400]}")
    return result


def inside_repository(path):
    """The nearest folder at or above path that holds .git, or None."""
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return folder
    return None


def files_of(repo):
    for current, folders, names in os.walk(repo):
        folders[:] = sorted(name for name in folders if name not in SKIP)
        for name in sorted(names):
            yield (Path(current) / name).relative_to(repo).as_posix()


def detect(repo):
    """Guess the test framework from files only (nothing is run). Returns the draft's gate values,
    the evidence and the test and config files found."""
    listing = list(files_of(repo))
    present = set(listing)
    evidence = []
    tests = [path for path in listing if re.search(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|[^/]*\.spec\.)", path)]
    configs = [path for path in listing if path.rsplit("/", 1)[-1] in
               ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py", "package.json", "noxfile.py",
                "Makefile")]
    pyproject = ""
    if "pyproject.toml" in present:
        pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
    folder = "tests" if any(path.startswith("tests/") for path in listing) else \
        "test" if any(path.startswith("test/") for path in listing) else None
    if "pytest.ini" in present or "[tool.pytest" in pyproject or any(path.endswith("conftest.py") for path in listing):
        evidence += [reason for reason, hit in (("pytest.ini", "pytest.ini" in present),
                                                ("pyproject.toml [tool.pytest]", "[tool.pytest" in pyproject),
                                                ("conftest.py", any(p.endswith("conftest.py") for p in listing))) if hit]
        command = ["{python}", "-I", "-m", "pytest", "-q", *([folder] if folder else [])]
        return {"framework": "pytest", "command": command, "result": "pytest", "evidence": evidence,
                "tests": tests[:LISTED], "configs": configs[:LISTED]}
    if folder and any(re.search(r"(^|/)test_[^/]*\.py$", path) for path in listing if path.startswith(folder + "/")):
        evidence.append(f"{folder}/test_*.py")
        return {"framework": "unittest", "result": "unittest", "evidence": evidence,
                "command": ["{python}", "-I", "-m", "unittest", "discover", "-s", folder],
                "tests": tests[:LISTED], "configs": configs[:LISTED]}
    if "package.json" in present:
        try:
            scripts = json.loads((repo / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
        except ValueError:
            scripts = {}
        if isinstance(scripts, dict) and scripts.get("test"):
            evidence.append("package.json scripts.test")
            return {"framework": "npm", "command": ["npm", "test", "--silent"], "result": "exit_code",
                    "evidence": evidence, "tests": tests[:LISTED], "configs": configs[:LISTED]}
    return {"framework": "unknown", "command": None, "result": "exit_code", "evidence": [],
            "tests": tests[:LISTED], "configs": configs[:LISTED]}


def toml_string(value):
    return json.dumps(value, ensure_ascii=False)


def draft_text(record, detected):
    command = detected["command"]
    lines = [
        "# Draft written by project_prepare. Read it, correct it, save it as qwen-project.toml next to",
        "# this file and delete the draft line. The harness refuses a file that still says draft = true.",
        "draft = true",
        f"schema = {SCHEMA}",
        'autonomy = "manual"            # manual | auto-until-pr | full-auto',
        "",
        "[project]",
        f"name = {toml_string(record['name'])}",
        f"source = {toml_string(record['source'])}",
        f"base = {toml_string(record['base'])}",
        f"branch_prefix = {toml_string(BRANCH_PREFIX)}",
        "",
        "[write]",
        "# Files Qwen may write, relative to repo/ (1 to 64). Fill these in.",
        "paths = []",
        "",
        "[gate]",
        f"# Test framework guessed from files (nothing was run): {detected['framework']}"
        + (f" ({', '.join(detected['evidence'])})" if detected["evidence"] else ""),
        "# Run the command once in repo/ and keep it only if it passes; leave out slow or networked tests.",
        (f"command = {toml_string(command)}" if command else '# command = ["{python}", "-I", "-m", "pytest", "-q"]'),
        f"result = {toml_string(detected['result'])}",
        "timeout_seconds = 600",
        "max_runs = 3",
        "# Protected files: Qwen may not change them. pyproject.toml and package.json are protected by",
        "# default; remove them here if Qwen should change them.",
        f"protected = {toml_string(PROTECTED)}",
        "",
        "[review]",
        "max_rejects = 2",
        "",
        "[limits]",
        "max_job_minutes = 10",
        "max_task_minutes = 120",
        "max_steps = 80",
        "",
        "# Test files found: " + (", ".join(detected["tests"]) or "none"),
        "# Settings files found: " + (", ".join(detected["configs"]) or "none"),
    ]
    return "\n".join(lines) + "\n"


def layout(parent):
    return {"config": parent / "qwen-project.toml", "draft": parent / "qwen-project.draft.toml",
            "repo": parent / "repo", "sessions": parent / "sessions", "record": parent / "prepare.json",
            "prepared": parent / "prepared.json"}


def write_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=1).encode("utf-8"))


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def resolve_base(source, base):
    for ref in (base, f"refs/tags/{base}", f"refs/heads/{base}", f"refs/remotes/origin/{base}"):
        result = git("rev-parse", "--verify", "--quiet", ref + "^{commit}", cwd=source, check=False)
        if result.returncode == 0:
            return result.stdout.strip()
    return None


def working_patch(source, commit):
    """Capture tracked staged and unstaged changes against the current HEAD, without modifying it."""
    if git("rev-parse", "HEAD", cwd=source).stdout.strip() != commit:
        raise ValueError("Working changes require base to be the source's current HEAD")
    result = procs.run(["git", "-c", "core.quotepath=false", "diff", "--binary", "--no-ext-diff",
                        "--no-textconv", "HEAD", "--"], cwd=source, capture_output=True,
                       timeout=GIT_SECONDS, stdin=subprocess.DEVNULL, check=False,
                       env=git_env())
    if result.returncode:
        raise RuntimeError("Could not capture source working changes")
    if len(result.stdout) > 8_000_000:
        raise ValueError("Working changes exceed the 8 MB patch limit")
    return result.stdout


def first_call(parent, source, base, name, today=None, include_working_changes=False, untracked_paths=None):
    """Clone, branch and draft. Refuses anything that could touch a repository the person did not name."""
    if not NAME.fullmatch(name or ""):
        return {"status": "invalid_request", "error": "name must be 1 to 40 of a-z, 0-9 and -, starting with a letter or digit"}
    if not REF.fullmatch(base or "") or ".." in base or base.endswith((".", "/", ".lock")):
        return {"status": "invalid_request", "error": "base must be a branch or tag name"}
    if re.match(r"^[a-z][a-z0-9+.-]*://", source or "") or re.match(r"^[^/\\]+@[^:]+:", source or ""):
        return {"status": "invalid_request", "error": "source must be a local path (URLs are not accepted)"}
    source = Path(source)
    if not source.is_absolute() or not source.is_dir():
        return {"status": "invalid_request", "error": "source must be an absolute path to a local repository"}
    source = source.resolve()
    if git("rev-parse", "--git-dir", cwd=source, check=False).returncode:
        return {"status": "invalid_request", "error": "source is not a git repository"}
    paths = layout(parent)
    if parent.exists() and any(parent.iterdir()):
        return {"status": "parent_not_empty", "parent": str(parent)}
    if holder := inside_repository(parent.parent if not parent.exists() else parent):
        return {"status": "parent_inside_repository", "repository": str(holder)}
    commit = resolve_base(source, base)
    if not commit:
        return {"status": "unknown_base", "base": base}
    patch = working_patch(source, commit) if include_working_changes else b""
    untracked_paths = untracked_paths or []
    if untracked_paths and (not include_working_changes or len(untracked_paths) > 64 or
                            len(set(untracked_paths)) != len(untracked_paths)):
        raise ValueError("Specify at most 64 distinct untracked files with include_working_changes")
    extra = {}
    if untracked_paths:
        listing = procs.run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=source,
                            capture_output=True, timeout=GIT_SECONDS, check=True, env=git_env()).stdout.decode("utf-8").split("\0")
        source_files = Files(source)
        for relative in untracked_paths:
            if not isinstance(relative, str) or relative not in listing:
                raise ValueError("Only explicitly named, non-ignored untracked files can be included")
            extra[relative] = source_files.read_bytes(source_files.path(relative))
        if sum(map(len, extra.values())) + len(patch) > 8_000_000:
            raise ValueError("Working changes exceed the 8 MB snapshot limit")
    branch = f"{BRANCH_PREFIX}{name}-{(today or time.strftime('%Y%m%d'))}"
    if branch in (*RESERVED, base) or git("rev-parse", "--verify", "--quiet", "refs/heads/" + branch,
                                          cwd=source, check=False).returncode == 0:
        return {"status": "branch_exists", "branch": branch}
    parent.mkdir(parents=True, exist_ok=True)
    git("clone", "--quiet", "--no-hardlinks", "--no-checkout", str(source), str(paths["repo"]))
    git("switch", "--quiet", "-c", branch, commit, cwd=paths["repo"])
    snapshot = None
    if include_working_changes:
        if working_patch(source, commit) != patch:
            raise ValueError("Source working changes changed during capture; discard this new parent and retry")
        for relative, data in extra.items():
            if source_files.read_bytes(source_files.path(relative)) != data:
                raise ValueError("An untracked file changed during capture; discard this new parent and retry")
            target = Files(paths["repo"]).path(relative)
            if target.exists():
                raise ValueError("Untracked path already exists in the clone")
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, data)
        if patch:
            for operation in (("--check",), ()):
                result = procs.run(["git", "apply", *operation, "--binary", "-"], cwd=paths["repo"], input=patch,
                                   capture_output=True, timeout=GIT_SECONDS, check=False, env=git_env())
                if result.returncode:
                    raise RuntimeError("Could not apply captured changes to the new clone: " +
                                       result.stderr.decode(errors="replace")[:400])
        if patch or extra:
            git("add", "-A", cwd=paths["repo"])
            if extra:
                git("add", "-f", "--", *extra, cwd=paths["repo"])
            git("-c", "user.name=Qwen Local", "-c", "user.email=qwen-local@localhost", "-c", "commit.gpgsign=false",
                "-c", f"core.hooksPath={os.devnull}", "commit", "--quiet", "--no-verify", "-m",
                "Snapshot source working changes", cwd=paths["repo"])
        snapshot = {"tracked_changes_sha256": digest(patch), "commit": git("rev-parse", "HEAD", cwd=paths["repo"]).stdout.strip(),
                    "untracked_included": bool(extra), "untracked_paths": sorted(extra)}
    paths["sessions"].mkdir()
    detected = detect(paths["repo"])
    record = {"schema": SCHEMA, "name": name, "source": str(source), "base": base, "branch": branch,
              "fork_point": commit, "detected": detected, "created_at": time.time()}
    if snapshot is not None:
        record["source_snapshot"] = snapshot
    write_json(paths["record"], record)
    atomic_write(paths["draft"], draft_text(record, detected).encode("utf-8"))
    return {"status": "needs_operator_config", "parent": str(parent), "repo": str(paths["repo"]), "branch": branch,
            "source_snapshot": snapshot,
            "fork_point": commit, "draft": str(paths["draft"]), "detected": detected,
            "next": ["Read and correct the draft (write.paths, gate.command, protected).",
                     "Run gate.command once in repo/ and keep it only if it passes.",
                     "Save it as qwen-project.toml next to the draft and delete the draft line (a person does this).",
                     "Call project_prepare again with the same parent."]}


def bad_write_path(repo, path):
    """Why a write path is unusable, or None: relative, inside repo/, no '..', no links, parent exists."""
    pure = Path(path)
    if pure.is_absolute() or pure.drive or path.startswith(("/", "\\")) or ".." in pure.parts or "\\" in path:
        return "must be a relative path inside repo/ without '..'"
    current = repo
    for part in pure.parts:
        current = current / part
        if current.is_symlink():
            return "must not pass through a link"
    if not (repo / pure).parent.is_dir():
        return "its folder does not exist"
    return None


def gate_command(config):
    """gate.command as written (also in manual mode, where the gate itself does not run)."""
    document = tomllib.loads(Path(config).read_text(encoding="utf-8-sig"))
    command = (document.get("gate") or {}).get("command")
    return project._strings(command, "gate.command", 1, 32) if command is not None else None


def repo_state(repo):
    head = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    branch = git("symbolic-ref", "--short", "-q", "HEAD", cwd=repo, check=False).stdout.strip() or None
    # Caches that test runs leave (__pycache__, .pytest_cache) are not changes; the gate ignores them too.
    dirty = [line[3:] for line in git("status", "--porcelain", "--untracked-files=all", cwd=repo).stdout.splitlines()
             if not set(line[3:].strip('"').split("/")) & autogate.SKIP_DIRS]
    return head, branch, dirty


def second_call(parent, runtime_config=None, actor="operator"):
    """Check everything a delegated task relies on; write prepared.json and return ready."""
    paths = layout(parent)
    record = read_json(paths["record"])
    if not record or not paths["repo"].is_dir():
        return {"status": "not_prepared", "parent": str(parent),
                "note": "Run project_prepare with source, base and name first."}
    try:
        settings = project.load(paths["config"], paths["repo"])
        command = gate_command(paths["config"])
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        return {"status": "needs_operator_config", "error": str(error)}
    declared = settings.get("project") or {}
    clash = {key: {"config": declared[key], "prepared": record[key]} for key in ("name", "source", "base")
             if key in declared and str(declared[key]) != str(record[key])}
    if declared.get("source") and Path(declared["source"]).resolve() == Path(record["source"]):
        clash.pop("source", None)
    if clash:
        return {"status": "needs_operator_config", "error": "[project] differs from the prepared clone", "differences": clash}
    head, branch, dirty = repo_state(paths["repo"])
    if branch != record["branch"]:
        return {"status": "wrong_branch", "branch": branch, "expected": record["branch"]}
    if dirty:
        return {"status": "uncommitted_changes", "paths": dirty[:20]}
    if git("merge-base", "--is-ancestor", record["fork_point"], "HEAD", cwd=paths["repo"], check=False).returncode:
        return {"status": "fork_point_mismatch", "fork_point": record["fork_point"], "head": head}
    bad = {path: why for path in settings["write_paths"] if (why := bad_write_path(paths["repo"], path))}
    if bad:
        return {"status": "needs_operator_config", "error": "unusable write.paths", "paths": bad}
    matched = scope.pattern_files(paths["repo"], settings["write_patterns"], settings["protected"])
    if len(matched) > settings["pattern_limit"]:
        return {"status": "needs_operator_config", "error": "more files match write.patterns than max_pattern_files",
                "files": len(matched), "limit": settings["pattern_limit"], "examples": matched[:20]}
    entries = autogate.manifest(paths["repo"])
    protected = autogate.protected_manifest(entries, settings["protected"])
    if not protected:
        return {"status": "needs_operator_config", "error": "gate.protected matches no file; check the patterns",
                "patterns": settings["protected"]}
    if not command:
        return {"status": "needs_operator_config", "error": "gate.command is required to test the baseline"}
    try:
        argv = autogate._command(command)
    except ValueError as error:
        return {"status": "needs_operator_config", "error": str(error)}
    runtime_record = None
    if runtime_config:
        from . import runtime
        try:
            cfg = runtime.load(runtime_config)
        except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
            return {"status": "needs_operator_config", "error": "qwen-runtime.toml: " + str(error)}
        unknown = sorted(set(settings["runtime"]["allowed_profiles"]) - set(cfg["profiles"]))
        if unknown:
            return {"status": "needs_operator_config", "error": "runtime.allowed_profiles names unknown profiles",
                    "profiles": unknown}
        runtime_record = {"path": cfg["path"], "sha256": cfg["sha256"]}
    previous = read_json(paths["prepared"])
    fingerprint = {"project_sha256": settings["sha256"], "head": head, "protected": protected,
                   "runtime": runtime_record}
    if previous and previous.get("fingerprint") == fingerprint:
        return {**previous, "status": "ready", "reused": True}
    outcome = autogate._execute(argv, paths["repo"], settings["timeout_seconds"])
    passed, failed, failures = autogate.parse(settings["result"], outcome["output"], outcome["exit_code"],
                                              outcome["timed_out"])
    log = paths["sessions"] / f"baseline-{time.strftime('%Y%m%d-%H%M%S')}.log"
    atomic_write(log, outcome["output"].encode("utf-8"))
    baseline = {"passed": passed, "failed": failed, "failures": failures, "exit_code": outcome["exit_code"],
                "timed_out": outcome["timed_out"], "duration_ms": outcome["duration_ms"], "log": str(log)}
    if failed:
        return {"status": "baseline_failed", "baseline": baseline,
                "note": "Fix the tests or choose other tests in gate.command; failures are never allowed."}
    after = autogate.protected_manifest(autogate.manifest(paths["repo"]), settings["protected"])
    if after != protected:
        return {"status": "baseline_changed_protected_files",
                "paths": sorted(p for p in set(after) | set(protected) if after.get(p) != protected.get(p))[:20]}
    prepared = {"schema": SCHEMA, "fingerprint": fingerprint,
                "project": {"path": settings["path"], "sha256": settings["sha256"]},
                "repo": {"path": str(paths["repo"]), "branch": branch, "base": record["base"],
                         "fork_point": record["fork_point"], "head": head},
                "sessions": str(paths["sessions"]), "protected": protected, "baseline": baseline,
                "detected": record["detected"], "runtime": runtime_record, "created_at": time.time(), "actor": actor}
    write_json(paths["prepared"], prepared)
    result = {**prepared, "status": "ready"}
    if previous:
        result["replaced"] = "config_changed" if previous.get("fingerprint", {}).get("project_sha256") != settings["sha256"] \
            else "repository_changed"
    return result


def check_prepared(config, workspace):
    """Before a new task: when prepared.json sits next to the settings, the settings, the branch and the
    protected files must still match it. Returns None (fine, or not a prepared layout) or a refusal."""
    parent = Path(config).resolve().parent
    prepared = read_json(parent / "prepared.json")
    if prepared is None:
        return None
    workspace = Path(workspace).resolve()
    if Path(prepared["repo"]["path"]).resolve() != workspace:
        return {"status": "prepared_mismatch", "reason": "workspace", "expected": prepared["repo"]["path"]}
    if project.current_sha256(config) != prepared["project"]["sha256"]:
        return {"status": "prepared_mismatch", "reason": "config_changed",
                "note": "Call project_prepare again with the same parent."}
    branch = git("symbolic-ref", "--short", "-q", "HEAD", cwd=workspace, check=False).stdout.strip() or None
    if branch != prepared["repo"]["branch"]:
        return {"status": "prepared_mismatch", "reason": "branch", "branch": branch,
                "expected": prepared["repo"]["branch"]}
    settings = project.load(config, workspace)
    now = autogate.protected_manifest(autogate.manifest(workspace), settings["protected"])
    if now != prepared["protected"]:
        return {"status": "prepared_mismatch", "reason": "protected_changed",
                "paths": sorted(p for p in set(now) | set(prepared["protected"])
                                if now.get(p) != prepared["protected"].get(p))[:20]}
    return None


def remove(parent, reason, actor):
    """People only (CLI): delete a prepared parent folder. Only folders this module made are removed."""
    if actor != "operator":
        return {"status": "needs_operator_approval"}
    if not reason or not reason.strip():
        raise ValueError("A reason is required")
    if not (parent / "prepare.json").is_file():
        return {"status": "not_prepared", "parent": str(parent)}

    def writable(function, path, _):
        os.chmod(path, 0o700)
        function(path)
    # onexc is Python 3.12+; requires-python is 3.11, where onerror passes the same first two arguments.
    if sys.version_info >= (3, 12):
        shutil.rmtree(parent, onexc=writable)
    else:
        shutil.rmtree(parent, onerror=writable)
    return {"status": "removed", "parent": str(parent), "reason": reason.strip()}


def prepare(parent, source=None, base=None, name=None, runtime_config=None, actor="operator", today=None,
            include_working_changes=False, untracked_paths=None):
    parent = Path(parent)
    if not parent.is_absolute():
        return {"status": "invalid_request", "error": "parent must be an absolute path"}
    parent = Path(os.path.abspath(parent))
    if (parent / "prepare.json").is_file():
        if include_working_changes or untracked_paths:
            return {"status": "invalid_request", "error": "Working changes require a new, empty project parent"}
        if not (parent / "qwen-project.toml").is_file():
            record = read_json(parent / "prepare.json") or {}
            return {"status": "needs_operator_config", "parent": str(parent), "draft": str(parent / "qwen-project.draft.toml"),
                    "branch": record.get("branch"), "note": "qwen-project.toml is not there yet; a person writes it."}
        return second_call(parent, runtime_config, actor)
    if source is None or base is None or name is None:
        return {"status": "invalid_request", "error": "source, base and name are required for a new parent"}
    return first_call(parent, source, base, name, today, include_working_changes, untracked_paths)


def build_parser():
    parser = argparse.ArgumentParser(prog="qwen_local_harness.project_prepare", description=__doc__.split("\n")[0])
    parser.add_argument("--parent", required=True)
    parser.add_argument("--source")
    parser.add_argument("--base")
    parser.add_argument("--name")
    parser.add_argument("--include-working-changes", action="store_true")
    parser.add_argument("--untracked-path", action="append")
    parser.add_argument("--runtime-config", default=os.environ.get("QWEN_RUNTIME_CONFIG"))
    parser.add_argument("--actor", choices=("operator", "claude", "console"), default="operator")
    parser.add_argument("--remove", action="store_true", help="People only: delete the prepared parent folder")
    parser.add_argument("--reason")
    return parser


def cli(argv):
    args = build_parser().parse_args(argv)
    if args.remove:
        return remove(Path(os.path.abspath(args.parent)), args.reason, args.actor)
    return prepare(args.parent, args.source, args.base, args.name, args.runtime_config, args.actor,
                   include_working_changes=args.include_working_changes, untracked_paths=args.untracked_path)


if __name__ == "__main__":
    try:
        print(json.dumps(cli(sys.argv[1:]), ensure_ascii=False, indent=2))
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"status": "error", "error": str(error)}, ensure_ascii=False))
        raise SystemExit(2)
