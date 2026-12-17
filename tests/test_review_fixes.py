"""Fixes from the review of the autonomous gate: stopping process trees, verification of a halted
task, and the task time limit between steps. Nothing here uses a model."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from qwen_local_harness import agent, autogate, jobs, procs
import test_autogate
from test_progress import read
from test_replies import ReplyHarness

SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]


def wait_dead(owner, seconds=10):
    deadline = time.monotonic() + seconds
    while jobs.alive(owner) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not jobs.alive(owner)


def own_group_options():
    """How autogate starts the gate: its own process group (Windows) or session (POSIX)."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


class TreeTargetTests(unittest.TestCase):
    def test_descendants_and_the_groups_they_lead(self):
        # 10 runner (leads 10) -> 11 worker (group 10) -> 12 gate (own session, leads 12) -> 13 test (group 12)
        # 20 is unrelated; 30 is a child of an unrelated process.
        table = {10: (1, 10), 11: (10, 10), 12: (11, 12), 13: (12, 12), 20: (1, 20), 30: (20, 20)}
        tree, groups = jobs.tree_targets(10, table)
        self.assertEqual(sorted(tree), [10, 11, 12, 13])
        self.assertEqual(groups, [10, 12])

    def test_a_process_that_does_not_lead_its_group(self):
        # An adopted server: started from a shell, so its group is the shell's (5), not its own PID.
        table = {5: (1, 5), 40: (5, 5), 41: (40, 5)}
        tree, groups = jobs.tree_targets(40, table)
        self.assertEqual(sorted(tree), [40, 41])
        self.assertEqual(groups, [])  # the shell's group must not be killed


@unittest.skipIf(os.name == "nt", "POSIX process groups; checked in CI")
class PosixKillTreeTests(unittest.TestCase):
    def test_kills_a_process_that_does_not_lead_its_group(self):
        process = procs.popen(SLEEP)
        self.addCleanup(process.kill)
        self.assertNotEqual(os.getpgid(process.pid), process.pid)
        jobs.kill_tree(process.pid)
        self.assertIsNotNone(process.wait(10))
        self.assertEqual(os.getpgrp(), os.getpgid(os.getpid()))  # our own group was left alone

    def test_kills_a_child_that_started_its_own_session(self):
        with tempfile.TemporaryDirectory() as scratch:
            marker = Path(scratch) / "child.json"
            # This child script runs only on POSIX (the class is skipped on Windows), where no console
            # window can open, so it starts its own child without procs. Like the gate, the grandchild
            # gets its own session.
            script = ("import json, sys, time\n"
                      "from subprocess import Popen\n"
                      "child = Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
                      f"open({str(marker)!r}, 'w').write(json.dumps(child.pid))\n"
                      "time.sleep(60)\n")
            parent = procs.popen([sys.executable, "-c", script], start_new_session=True)
            self.addCleanup(parent.kill)
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            child = jobs.identity(json.loads(marker.read_text()))
            self.assertTrue(jobs.alive(child))
            jobs.kill_tree(parent.pid)
            parent.wait(10)
            self.assertTrue(wait_dead(child), "the child in its own session survived")


@unittest.skipUnless(os.name == "nt", "Windows behaviour")
class WindowsKillTreeTests(unittest.TestCase):
    def test_uses_taskkill_on_the_whole_tree(self):
        with patch.object(jobs.procs, "run") as run, patch.object(jobs, "process_table") as table:
            jobs.kill_tree(1234)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["taskkill", "/F", "/T", "/PID", "1234"])
        table.assert_not_called()


class StopNowTests(unittest.TestCase):
    def test_kills_the_runner_and_the_recorded_gate_then_clears_the_record(self):
        with tempfile.TemporaryDirectory() as scratch:
            run_dir = Path(scratch)
            runner = procs.popen(SLEEP, **own_group_options())
            gate = procs.popen(SLEEP, **own_group_options())
            self.addCleanup(runner.kill)
            self.addCleanup(gate.kill)
            holder = jobs.identity(runner.pid)
            gate_owner = jobs.identity(gate.pid)
            marker = jobs.gate_path(run_dir / "checkpoint.json")
            marker.write_text(json.dumps(gate_owner), encoding="utf-8")
            self.assertEqual(jobs.stop_now(run_dir, holder), [])
            self.assertFalse(jobs.alive(holder))
            self.assertFalse(jobs.alive(gate_owner))
            self.assertFalse(marker.exists())
            runner.wait(10)
            gate.wait(10)

    def test_a_stale_gate_record_is_ignored(self):
        with tempfile.TemporaryDirectory() as scratch:
            run_dir = Path(scratch)
            runner = procs.popen(SLEEP, **own_group_options())
            self.addCleanup(runner.kill)
            marker = jobs.gate_path(run_dir / "checkpoint.json")
            marker.write_text(json.dumps({"pid": 999999, "start": "gone"}), encoding="utf-8")
            self.assertEqual(jobs.stop_now(run_dir, jobs.identity(runner.pid)), [])
            runner.wait(10)

    def test_the_gate_record_exists_only_while_the_gate_runs(self):
        with tempfile.TemporaryDirectory() as scratch:
            checkpoint = Path(scratch) / "checkpoint.json"
            marker = jobs.gate_path(checkpoint)
            # The gate command itself reads its record while it runs. (On Windows a venv python.exe is a
            # launcher, so the recorded PID is the launcher's, an ancestor of the test process.)
            # The record is written right after the process starts, so a fast child may look first:
            # it waits up to 10 seconds for the record to appear.
            probe = (f"import json, os, sys, time; path = {str(marker)!r}; end = time.time() + 10\n"
                     "while not os.path.exists(path) and time.time() < end: time.sleep(0.02)\n"
                     "data = json.load(open(path))\n"
                     "sys.exit(0 if data['pid'] > 0 and data['start'] is not None else 3)")
            result = autogate._execute([sys.executable, "-c", probe], scratch, 30, checkpoint)
            self.assertEqual(result["exit_code"], 0, result["output"])
            self.assertFalse(marker.exists())


class HaltedVerifyTests(test_autogate.AutoGateTests):
    """Reuses the trial-A setup; only the test below runs here."""

    def test_protected_change_after_approval_fails_verification(self):
        self.edit(7)
        self.gate()
        self.assertEqual(self.review("approve")["status"], "approved")
        self.assertTrue(agent.run(self.args(verify=True))["passed"])
        (self.workspace / "tests" / "test_inventory.py").write_text("import unittest\n", encoding="utf-8")
        verify = agent.run(self.args(verify=True))
        self.assertEqual(verify["halted"]["reason"], "protected_changed")
        self.assertFalse(verify["passed"])
        self.assertFalse(verify["auto_gate_passed"])
        self.assertFalse(verify["operator_accepted"])


# Run only the new test from the reused class, not every inherited one.
for _name in [name for name in dir(test_autogate.AutoGateTests) if name.startswith("test_")]:
    if _name != "test_protected_change_after_approval_fails_verification":
        setattr(HaltedVerifyTests, _name, None)


class TaskTimeLimitTests(ReplyHarness):
    def run_with_clock(self, turns, expire_after):
        """Drive the agent while the task limit expires after the given number of model replies."""
        clock = {"left": 600.0, "replies": 0}

        def remaining(state):
            return clock["left"]
        original = self.request

        def counting(path, payload, timeout):
            reply = script(path, payload, timeout)
            clock["replies"] += 1
            if clock["replies"] >= expire_after:
                clock["left"] = -1.0
            return reply
        from test_replies import Replies
        script = Replies(turns)
        with patch.object(agent, "request", side_effect=original), \
                patch.object(agent, "count_tokens", side_effect=lambda c, t=None: 1000), \
                patch.object(agent, "open_request", side_effect=counting), \
                patch.object(autogate, "task_remaining", side_effect=remaining):
            result = agent.cli(self.base() + ["--task", str(self.root / "task.txt"), *self.project(),
                                              "--steps", "10"])
        self.script = script
        return result

    def test_a_reply_that_arrives_after_the_limit_is_not_run(self):
        result = self.run_with_clock([read(1), read(2), read(3)], expire_after=2)
        self.assertEqual(result["halted"]["reason"], "time_limit")
        state = self.saved()
        self.assertEqual(state["steps"], 1)
        executed = [row for row in self.events("read_file")]
        self.assertEqual([row["arguments"]["path"] for row in executed], ["data/item01.json"])
        self.assertEqual(len(self.events("halt")), 1)

    def test_a_first_reply_after_the_limit_is_not_run(self):
        result = self.run_with_clock([read(1), read(2)], expire_after=1)
        self.assertEqual(result["halted"]["reason"], "time_limit")
        self.assertEqual(self.saved()["steps"], 0)
        self.assertEqual(len(self.script.payloads), 1)

    def test_the_limit_is_checked_before_each_step(self):
        # The limit passes while a tool runs: the next step must not even ask the model.
        clock = {"left": 600.0}
        dispatch = agent.dispatch

        def slow_tool(*args):
            result = dispatch(*args)
            clock["left"] = -1.0
            return result
        from test_replies import Replies
        script = Replies([read(1), read(2)])
        with patch.object(agent, "request", side_effect=self.request),                 patch.object(agent, "count_tokens", side_effect=lambda c, t=None: 1000),                 patch.object(agent, "open_request", side_effect=script),                 patch.object(agent, "dispatch", side_effect=slow_tool),                 patch.object(autogate, "task_remaining", side_effect=lambda state: clock["left"]):
            result = agent.cli(self.base() + ["--task", str(self.root / "task.txt"), *self.project(),
                                              "--steps", "5"])
        self.assertEqual(result["halted"]["reason"], "time_limit")
        self.assertEqual(self.saved()["steps"], 1)
        self.assertEqual(len(script.payloads), 1)

    def test_inference_timeout_is_bounded_by_the_time_left(self):
        timeouts = []
        from test_replies import Replies
        script = Replies([read(1)])

        def capture(path, payload, timeout):
            timeouts.append(timeout)
            return script(path, payload, timeout)
        with patch.object(agent, "request", side_effect=self.request), \
                patch.object(agent, "count_tokens", side_effect=lambda c, t=None: 1000), \
                patch.object(agent, "open_request", side_effect=capture), \
                patch.object(autogate, "task_remaining", return_value=7.5):
            agent.cli(self.base() + ["--task", str(self.root / "task.txt"), *self.project(), "--steps", "1"])
        self.assertEqual(timeouts, [7.5])

    def test_inference_timeout_at_the_limit_halts_instead_of_pausing(self):
        clock = {"left": 600.0}

        def slow(path, payload, timeout):
            clock["left"] = -1.0
            raise TimeoutError()
        with patch.object(agent, "request", side_effect=self.request), \
                patch.object(agent, "count_tokens", side_effect=lambda c, t=None: 1000), \
                patch.object(agent, "open_request", side_effect=slow), \
                patch.object(autogate, "task_remaining", side_effect=lambda state: clock["left"]):
            result = agent.cli(self.base() + ["--task", str(self.root / "task.txt"), *self.project(),
                                              "--steps", "3"])
        self.assertEqual(result["halted"]["reason"], "time_limit")
        self.assertEqual(self.saved()["pause_reason"], "halted")


if __name__ == "__main__":
    unittest.main()
