"""Generate isolated Claude Code and Codex configs and a reproducible demo."""
import argparse
import json
import sys
import uuid
from pathlib import Path

from .behavior import snapshot
from .workspace import Files

SERVER = "qwen_local"
MODULE = "qwen_local_harness.mcp_workspace"
DEMO_FILE = "inventory.json"


def create_demo(root, base_url, browser_channel):
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    workspace = root / "workspace"
    sessions = root / "sessions"
    criteria = root / "criteria.json"
    generated = [workspace, sessions, criteria, root / ".mcp.json", root / ".codex", root / "objective.txt"]
    if any(path.exists() or path.is_symlink() for path in generated):
        raise ValueError("Choose a fresh demo directory to preserve prior checkpoints and configs")
    workspace.mkdir()
    sessions.mkdir()
    (workspace / DEMO_FILE).write_text('{"warehouse":"North","retries":3,"timeout":12}\n', encoding="utf-8")
    (root / "objective.txt").write_text(
        "Edit inventory.json so retries is the integer 7, preserving all other values. "
        "Read before editing. Then immediately call request_behavior and wait for the operator result. "
        "After a passing result, call finish_task.\n", encoding="utf-8")
    checks = [
        {"check": "assert_json_value",
         "arguments": {"path": DEMO_FILE, "key": key, "expected_json": json.dumps(value)}}
        for key, value in {"warehouse": "North", "retries": 7, "timeout": 12}.items()
    ]
    criteria.write_text(json.dumps(checks, indent=2) + "\n", encoding="utf-8")
    env = {
        "QWEN_BASE_URL": base_url,
        "QWEN_AGENT_WORKSPACE": str(workspace),
        "QWEN_AGENT_SESSIONS": str(sessions),
        "QWEN_AGENT_CRITERIA": str(criteria),
        "QWEN_AGENT_WRITE_PATHS": json.dumps([DEMO_FILE]),
        "QWEN_AGENT_BEHAVIOR_PATHS": json.dumps([DEMO_FILE]),
        "QWEN_AGENT_INCLUDE_DIFF": "1",
    }
    if browser_channel:
        env["QWEN_BROWSER_CHANNEL"] = browser_channel
    # Keep the venv's interpreter path, including its symlink on POSIX.
    python = str(Path(sys.executable).absolute())
    args = ["-X", "utf8", "-m", MODULE]
    claude = {"mcpServers": {SERVER: {"type": "stdio", "command": python, "args": args, "env": env,
                                      "timeout": 255000}}}
    (root / ".mcp.json").write_text(json.dumps(claude, indent=2) + "\n", encoding="utf-8")
    codex = root / ".codex"
    codex.mkdir()
    lines = [f"[mcp_servers.{SERVER}]", f"command = {json.dumps(python, ensure_ascii=False)}",
             f"args = {json.dumps(args)}", "tool_timeout_sec = 255", "startup_timeout_sec = 20",
             "", f"[mcp_servers.{SERVER}.env]"]
    lines.extend(f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in env.items())
    (codex / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


def test_demo(root, task_id):
    if str(uuid.UUID(task_id)) != task_id:
        raise ValueError("Expected a task UUID")
    run_dir = root / "sessions" / task_id
    checkpoint = run_dir / "checkpoint.json"
    state = json.loads(checkpoint.read_bytes())
    files = Files(root / "workspace")
    if state["workspace"] != str(files.root):
        raise ValueError("Task does not belong to this demo")
    gate = state["behavior"]
    pending = gate["pending"]
    if not pending or snapshot(files, gate) != pending["sha256"]:
        raise ValueError("The demo requires a current pending test request")
    source = json.loads(files.read_bytes(files.path(DEMO_FILE)))
    expected = {"warehouse": "North", "retries": 7, "timeout": 12}
    if not isinstance(source, dict):
        raise ValueError("Inventory must be a JSON object")
    failures = [f"{key}: expected {value!r}" for key, value in expected.items()
                if type(source.get(key)) is not type(value) or source[key] != value]
    if set(source) != set(expected):
        failures.append("Unexpected or missing inventory keys")
    checks = len(expected) + 1
    verdict = {"request_id": pending["request_id"], "sha256": pending["sha256"],
               "passed": checks - len(failures), "failed": len(failures), "failures": failures}
    receipt = run_dir / f"demo-verdict-{pending['request_id']}.json"
    with receipt.open("x", encoding="utf-8") as handle:
        json.dump(verdict, handle, indent=2)
    return {"receipt": str(receipt), **verdict}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("demo")
    init.add_argument("directory", type=Path)
    init.add_argument("--base-url", default="http://127.0.0.1:8081")
    init.add_argument("--browser-channel")
    check = commands.add_parser("test-demo")
    check.add_argument("directory", type=Path)
    check.add_argument("task_id")
    args = parser.parse_args()
    if args.command == "demo":
        print(create_demo(args.directory, args.base_url, args.browser_channel))
    else:
        print(json.dumps(test_demo(args.directory.resolve(), args.task_id), ensure_ascii=False))


if __name__ == "__main__":
    main()
