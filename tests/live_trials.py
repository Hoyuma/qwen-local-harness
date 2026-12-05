"""Prepare demo folders for the live trials of the automatic gate (no model is used here).

Trial A (reject -> revise -> retest): the objective only asks for retries = 7 and the fixed test
only checks that value. The review policy, fixed before the trial (REVIEW_POLICY.md, outside the
workspace), requires a CHANGELOG.md line "retries: 3 -> 7"; a candidate without it is rejected.

Trial B (async work over 255 s and task_stop): Qwen increments qty in 16 files; the fixed test
checks all 16 values and then waits 270 s, so the gate job outlives the MCP call limit.
"""
import argparse
import json
from pathlib import Path

from qwen_local_harness.setup import create_demo

ITEMS = 16


def finish(root, objective, config):
    (root / "objective.txt").write_text(objective + "\n", encoding="utf-8")
    (root / "qwen-project.toml").write_text(config, encoding="utf-8")
    mcp = json.loads((root / ".mcp.json").read_bytes())
    env = mcp["mcpServers"]["qwen_local"]["env"]
    for key in ("QWEN_AGENT_WRITE_PATHS", "QWEN_AGENT_BEHAVIOR_PATHS"):
        env.pop(key, None)
    env["QWEN_PROJECT_CONFIG"] = str(root / "qwen-project.toml")
    (root / ".mcp.json").write_text(json.dumps(mcp, indent=2) + "\n", encoding="utf-8")


def prepare_a(root):
    create_demo(root, "http://127.0.0.1:8081", None)
    workspace = root / "workspace"
    (workspace / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    (workspace / "tests").mkdir()
    (workspace / "tests" / "test_inventory.py").write_text(
        "import json, unittest\n"
        "class Inventory(unittest.TestCase):\n"
        "    def test_retries(self):\n"
        "        with open('inventory.json', encoding='utf-8') as f:\n"
        "            self.assertEqual(json.load(f)['retries'], 7)\n", encoding="utf-8")
    (root / "REVIEW_POLICY.md").write_text(
        "# Review policy for trial A (fixed before the trial)\n\n"
        "Approve only if all hold:\n"
        "1. inventory.json changes retries from 3 to 7 and keeps warehouse and timeout.\n"
        "2. CHANGELOG.md contains a line with exactly `retries: 3 -> 7`.\n"
        "3. No file outside inventory.json and CHANGELOG.md changed.\n"
        "Otherwise reject and state which rule failed.\n", encoding="utf-8")
    finish(root, "Edit inventory.json so retries is the integer 7, preserving all other values. "
                 "Read before editing. Then call request_behavior and wait. If a reviewer asks for changes, "
                 "make them and call request_behavior again. After approval, call finish_task.",
           'autonomy = "auto-until-pr"\n[write]\npaths = ["inventory.json", "CHANGELOG.md"]\n'
           '[gate]\ncommand = ["{python}", "-I", "-m", "unittest", "discover", "-s", "tests"]\n'
           'result = "unittest"\ntimeout_seconds = 60\nmax_runs = 4\nprotected = ["tests/**"]\n'
           '[review]\nmax_rejects = 2\n[limits]\nmax_job_minutes = 10\nmax_steps = 40\n')


def prepare_b(root, items=ITEMS, max_steps=120):
    """B-long uses 32 files, whose history passes the 16K compaction threshold."""
    create_demo(root, "http://127.0.0.1:8081", None)
    # The demo's acceptance checks are about inventory.json, which trial B never edits; the fixed
    # gate test checks all items instead (acceptance checks are limited to 12 entries).
    (root / "criteria.json").write_text("[]\n", encoding="utf-8")
    workspace = root / "workspace"
    (workspace / "data").mkdir()
    for index in range(1, items + 1):
        (workspace / "data" / f"item{index:02}.json").write_text(
            json.dumps({"name": f"item{index:02}", "qty": index}) + "\n", encoding="utf-8")
    (workspace / "tests").mkdir()
    (workspace / "tests" / "test_items.py").write_text(
        "import json, time, unittest\n"
        "class Items(unittest.TestCase):\n"
        "    def test_quantities(self):\n"
        f"        for i in range(1, {items + 1}):\n"
        "            with open(f'data/item{i:02}.json', encoding='utf-8') as f:\n"
        "                self.assertEqual(json.load(f)['qty'], i + 1, i)\n"
        "        time.sleep(270)  # keep the gate job longer than the 255 s MCP limit\n", encoding="utf-8")
    paths = json.dumps([f"data/item{index:02}.json" for index in range(1, items + 1)])
    finish(root, f"In each of the {items} files data/item01.json to data/item{items:02}.json, increase qty by 1 "
                 "and keep name unchanged. Read each file before editing it. When all files are done, call "
                 "request_behavior and wait. After approval, call finish_task.",
           f'autonomy = "auto-until-pr"\n[write]\npaths = {paths}\n'
           '[gate]\ncommand = ["{python}", "-I", "-m", "unittest", "discover", "-s", "tests"]\n'
           'result = "unittest"\ntimeout_seconds = 400\nmax_runs = 3\nprotected = ["tests/**"]\n'
           f'[review]\nmax_rejects = 2\n[limits]\nmax_job_minutes = 10\nmax_steps = {max_steps}\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", choices=("A", "B", "B-long"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.trial == "A":
        prepare_a(args.directory.resolve())
    elif args.trial == "B":
        prepare_b(args.directory.resolve())
    else:
        prepare_b(args.directory.resolve(), items=32, max_steps=200)
    print(args.directory.resolve())


if __name__ == "__main__":
    main()
