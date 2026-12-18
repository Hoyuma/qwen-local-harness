"""Export an exact-byte patch for one isolated task without changing its workspace."""
import base64
import json
import os
import subprocess
import tempfile
from pathlib import Path

from . import autogate, behavior, procs, scope
from .workspace import Files, atomic_write, digest

MAX_BYTES = 16_000_000


def export(workspace, checkpoint):
    checkpoint = Path(checkpoint)
    state = json.loads(checkpoint.read_bytes())
    files = Files(Path(workspace))
    if state.get("workspace") != str(files.root) or not state.get("project") or not state.get("behavior"):
        return {"status": "unsupported_task"}
    baseline_file = checkpoint.with_name("baseline-bytes.json")
    if not baseline_file.is_file():
        return {"status": "baseline_unavailable", "note": "Start a new task to capture exact baseline bytes."}
    baseline = json.loads(baseline_file.read_bytes())
    paths, patterns, protected = autogate.write_scope(state)
    current_manifest = autogate.manifest(files.root)
    try:
        original = autogate.baseline_entries(state["project"])
    except (ValueError, OSError, KeyError):
        return {"status": "baseline_unavailable"}
    report = autogate.scope_report(current_manifest, original, paths, patterns, protected)
    if report["out_of_scope"]:
        return {"status": "out_of_scope", "paths": report["out_of_scope"][:20]}
    candidates = sorted(set(baseline) | set(paths) | set(scope.pattern_files(files.root, patterns, protected)))
    before, after, total = {}, {}, 0
    for path in candidates:
        target = files.path(path)
        encoded = baseline.get(path)
        if encoded is None and path in original:
            return {"status": "baseline_unavailable", "path": path}
        if encoded is not None:
            before[path] = base64.b64decode(encoded, validate=True)
        if target.exists():
            after[path] = files.read_bytes(target)
        total += len(before.get(path, b"")) + len(after.get(path, b""))
        if total > MAX_BYTES:
            return {"status": "patch_too_large", "limit_bytes": MAX_BYTES}
    tested_sha = behavior.snapshot(files, state["behavior"])
    with tempfile.TemporaryDirectory(prefix="qwen-patch-") as temp:
        root = Path(temp)
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

        def git(*args):
            result = procs.run(["git", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", *args],
                               cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
            if result.returncode:
                raise ValueError("git patch export failed: " + result.stderr.decode(errors="replace")[:300])
            return result.stdout

        git("init", "-q")
        for path, content in before.items():
            target = root.joinpath(*path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        git("add", "-A", "--")
        tree = git("write-tree").decode("ascii").strip()
        for path in before:
            root.joinpath(*path.split("/")).unlink()
        for path, content in after.items():
            target = root.joinpath(*path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        git("add", "-A", "--")
        patch = git("diff", "--cached", "--binary", "--full-index", "--no-ext-diff", tree, "--")
    if autogate.manifest(files.root) != current_manifest or behavior.snapshot(files, state["behavior"]) != tested_sha:
        return {"status": "source_changed_during_export"}
    if not patch:
        return {"status": "no_changes", "source_sha256": tested_sha}
    sha = digest(patch)
    destination = checkpoint.with_name(f"proposal-{sha}.patch")
    atomic_write(destination, patch)
    return {"status": "exported", "path": str(destination), "sha256": sha, "bytes": len(patch),
            "source_sha256": tested_sha, "files_changed": report["changed"],
            "note": "Check the patch against the original task baseline before applying."}
