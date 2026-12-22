#!/usr/bin/env python3
"""Exercise Claude background work through the command line and report files."""
from contextlib import suppress
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLAUDE_JOB = [sys.executable, str(ROOT / "scripts/claude-job")]
CODEX_JOB = [sys.executable, str(ROOT / "scripts/codex-job")]
FAKE_CLAUDE = ROOT / "tests/fake-claude.py"
REPORT_TAIL = ("Not in this report: background work that was still running when the run ended, or that had ended but "
               "was not reported on yet:")
RUNNING = "Still running in the background: "
OWN_TURN = "Claude is on a turn of its own"
TAKE_IN = "Claude has yet to take in finished background work"


def until(check, timeout):
    deadline = time.monotonic() + timeout
    while True:
        result = check()
        if result:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Condition did not become true before the deadline")
        time.sleep(min(.05, remaining))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def child_task(gate, code):
    until(Path(gate).exists, 60)
    return int(code)


class FixtureOutput:
    """Add cases the stand-in cannot express by extending its stream of events."""

    def __init__(self):
        self.work = Path(os.environ["FAKE_CLAUDE"])
        self.config = json.loads((self.work / "fixture.json").read_text())
        self.children = {}
        self.live = []
        self.before_own = False
        self.resume = "--resume" in sys.argv and self.config.get("resume")
        self.permission_mode = "bypassPermissions"
        if "--permission-mode" in sys.argv:
            self.permission_mode = sys.argv[sys.argv.index("--permission-mode") + 1]
        traces = Path(os.environ["OUTSIDE_CLAUDE_FIXTURE"]).with_name("claude-traces.json")
        self.traces = json.loads(traces.read_text())["scenarios"]

    def gate(self, name):
        (self.work / f"{name}.reached").touch()
        until((self.work / name).exists, 30)

    def replay(self, events, session, task=None):
        for entry in events:
            event = dict(entry["out"], session_id=session)
            if task and "task_id" in event:
                event["task_id"] = task
            if event.get("subtype") == "init":
                event["permissionMode"] = self.permission_mode
            print(json.dumps(event), flush=True)

    def __call__(self, value, *, file=None, flush=False):
        if file is not None or not flush:
            print(value, file=file, flush=flush)
            return
        event = json.loads(value)
        subtype = event.get("subtype")
        session = event["session_id"]
        task = event.get("task_id")
        if subtype == "init" and self.before_own:
            self.before_own = False
            self.gate("takein")
        if subtype == "background_tasks_changed":
            self.live = event["tasks"]
            for item in self.live:
                if item["task_id"] == "agent":
                    item["task_type"] = "local_agent"
        if subtype == "task_started" and task in self.config.get("processes", []):
            code = 7 if task == self.config.get("failed") else 0
            child = subprocess.Popen([sys.executable, __file__, "--child", str(self.work / task), str(code)],
                                     start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
            pid_file = self.work / f"{task}.pid.tmp"
            pid_file.write_text(str(child.pid))
            pid_file.rename(self.work / f"{task}.pid")
            self.children[task] = child
        if subtype == "task_notification":
            if task in self.children and self.children.pop(task).wait(timeout=5):
                event["status"] = "failed"
            self.before_own = task == self.config.get("delay")
        if event["type"] == "assistant":
            for block in event["message"]["content"]:
                if block.get("id") == "toolu_agent":
                    block.update(name="Agent", input={"description": "background agent", "prompt": "Look",
                                                      "subagent_type": "general-purpose", "run_in_background": True})
                if block.get("id") == "toolu_watch":
                    block.update(name="Monitor", input={"command": "echo ready", "description": "background watch",
                                                        "timeout_ms": 60000})
        failed = self.config.get("failed")
        if failed:
            if event.get("result") == f"{failed} noticed":
                event["result"] = f"{failed} exited with status 7"
            if event["type"] == "assistant" and event["message"]["content"][0].get("text") == f"{failed} noticed":
                event["message"]["content"][0]["text"] = f"{failed} exited with status 7"
        if self.resume and event.get("state") == "queued":
            # Claude reports the old task stopped before it takes the new message.
            trace = self.traces["background_unfinished_at_resume"]
            start = next(i for i, entry in enumerate(trace) if entry.get("in") == "resume") + 2
            self.replay(trace[start:start + 1], session, self.resume)
            print(json.dumps(event), flush=True)
            self.replay(trace[start + 2:start + 4], session)
            self.resume = None
            return
        print(json.dumps(event), flush=True)
        if event["type"] == "command_lifecycle" and event["state"] == "completed":
            if self.config.pop("watch_line", False):
                trace = self.traces["background_watch"]
                end = next(i for i, entry in enumerate(trace) if entry.get("out", {}).get("result") == "line noticed")
                self.replay(trace[end - 2:end + 1], session)
            if self.config.pop("late_start", False):
                self.gate("start-late")
                late = {"task_id": "late", "run_id": "run-late", "description": "background late"}
                self.replay([
                    {"out": {"type": "system", "subtype": "background_tasks_changed",
                             "tasks": self.live + [dict(late, task_type="local_bash")]}},
                    {"out": dict(late, type="system", subtype="task_started")},
                ], session)


class OutsideBackground(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        home = self.work / "home"
        home.mkdir()
        self.env = dict(os.environ, HOME=str(home), ARESX_JOBS_DIR=str(self.work / "state" / "jobs"),
                        ARESX_LEAD="example", CLAUDE_CONFIG_DIR=str(home / ".claude"),
                        CLAUDE_BIN=str(FAKE_CLAUDE), FAKE_CLAUDE=str(self.work),
                        CODEX_BIN=str(ROOT / "tests/fake-codex.py"), FAKE_CODEX=str(self.work),
                        CODEX_HOME=str(home / ".codex"))
        self.env.pop("CLAUDE_JOB_MODEL", None)
        self.env.pop("ANTHROPIC_API_KEY", None)
        self.jobs = set()
        self.addCleanup(self.finish)

    def finish(self):
        for tool, label in self.jobs:
            with suppress(subprocess.TimeoutExpired):
                self.command(list(tool), "stop", label, timeout=8)
        pids = []
        for path in self.work.glob("*.pid"):
            self.open_gate(path.stem)
            pids.append(int(path.read_text()))
        if pids:
            self.assert_gone(*pids)

    def extend_fixture(self, **config):
        fixture = self.work / "claude-fixture"
        shutil.copyfile(__file__, fixture)
        fixture.chmod(0o700)
        (self.work / "fixture.json").write_text(json.dumps(config))
        self.env.update(CLAUDE_BIN=str(fixture), OUTSIDE_CLAUDE_FIXTURE=str(FAKE_CLAUDE))

    def command(self, tool, *args, timeout=15):
        return subprocess.run(tool + list(args), capture_output=True, text=True, env=self.env,
                              cwd=self.work, timeout=timeout)

    def cli(self, *args, code=0, tool=CLAUDE_JOB):
        if args[0] == "start":
            self.jobs.add((tuple(tool), args[1]))
        result = self.command(tool, *args)
        self.assertEqual(result.returncode, code, (args, result.stdout, result.stderr))
        return result.stdout if code == 0 else result.stdout + result.stderr

    def start(self, prompt, *args, label="sample", code=0):
        return self.cli("start", label, "-C", str(self.work), "--prompt", prompt, *args, code=code)

    def status(self, label="sample"):
        return json.loads(self.cli("status", label, "--json"))

    def waiting(self, text, label="sample"):
        latest = {}

        def matches():
            status = self.status(label)
            state = status["state"]
            waiting = status["runs"][-1].get("waiting")
            latest.update(state=state, waiting=waiting, error=status.get("error"))
            if state == "running" and waiting == text:
                return status
            if state in ("completed", "failed", "stopped", "interrupted"):
                self.fail(f"Run ended while expecting {text!r}: {latest}")

        try:
            return until(matches, 6)
        except TimeoutError:
            self.fail(f"Expected waiting text {text!r}: {latest}")

    def open_gate(self, name):
        (self.work / name).touch()

    def reached(self, marker):
        try:
            until((self.work / marker).exists, 6)
        except TimeoutError:
            self.fail(f"Claude never reached {marker!r}")

    def wait(self, state="completed", *, label="sample", code=0, tasks=(), timeout=10):
        result = json.loads(self.cli("wait", label, "--timeout", str(timeout), "--json", code=code))
        self.assertEqual(result["state"], state, result)
        self.assertIsInstance(result["unfinished"], list, result)
        if tasks is not None:
            self.assertEqual(result["unfinished"], list(tasks), result)
        run = self.status(label)["runs"][-1]
        self.assertIsNone(run.get("waiting"), run)
        if result["unfinished"]:
            self.assertEqual(run.get("unfinished"), result["unfinished"], run)
        else:
            self.assertNotIn("unfinished", run)
        return result

    def assert_report(self, report, *texts):
        last = -1
        for text in texts:
            self.assertEqual(report.count(text), 1, report)
            index = report.index(text)
            self.assertGreater(index, last, report)
            last = index

    def assert_stable(self, result, *, label="sample", code=0, gates=()):
        report = Path(result["report"])
        before = report.read_bytes()
        run = self.status(label)["runs"][-1]
        for gate in gates:
            self.open_gate(gate)
        again = self.wait(result["state"], label=label, code=code, tasks=result["unfinished"])
        self.assertEqual(again, result)
        self.assertEqual(self.status(label)["runs"][-1], run)
        self.assertEqual(report.read_bytes(), before)

    def assert_wait_line(self, result, *, label="sample", code=0):
        summary = f"{label}: {result['state']}"
        if result["unfinished"]:
            summary += ", but background work was still running or not reported on yet (what ran ended with the job): "
            summary += "; ".join(result["unfinished"])
        lines = self.cli("wait", label, code=code).strip().splitlines()
        self.assertTrue(lines)
        self.assertEqual(lines[0], f"{summary}. Report: {result['report']}")
        if result.get("error"):
            self.assertIn(result["error"], lines[1:])

    def task_pid(self, task):
        self.reached(f"{task}.pid")
        pid = int((self.work / f"{task}.pid").read_text())
        self.assertTrue(alive(pid), f"The {task} process exited before its gate opened")
        return pid

    def assert_gone(self, *pids):
        try:
            until(lambda: all(not alive(pid) for pid in pids), 2)
        except TimeoutError:
            self.fail(f"Processes still alive after the run ended: {[pid for pid in pids if alive(pid)]}")

    def test_no_background_work_finishes_promptly(self):
        self.start("plain answer")
        result = self.wait(timeout=4)
        self.assertEqual(self.status()["runs"][-1]["background_wait"], 600)
        self.assert_wait_line(result)
        self.assert_report(Path(result["report"]).read_text(), "done: plain answer")
        self.assert_stable(result)

    def test_claude_without_task_snapshots_finishes_promptly(self):
        self.open_gate("claude-no-snapshots")
        self.start("bg:amber")
        result = self.wait(timeout=4)
        self.assertNotIn("amber noticed", Path(result["report"]).read_text())
        self.assert_stable(result, gates=("amber",))

    def check_two_tasks(self, first, last):
        prompts = " ".join(f"bg:{name}" + ("+" if name == last else "") for name in ("amber", "birch"))
        self.start(prompts)
        progress = self.waiting(RUNNING + "background amber; background birch")
        self.assertEqual(progress["turns"][-1]["outcome"], "completed")
        provisional = self.cli("report", "sample")
        self.assertIn(f"done: {prompts}", provisional)
        self.assertNotIn("noticed", provisional)
        self.open_gate(first)
        self.waiting(RUNNING + f"background {last}")
        self.assertNotIn(f"{first} noticed", self.cli("report", "sample"))
        self.open_gate(last)
        self.reached("own.reached")
        self.waiting(OWN_TURN)
        self.cli("wait", "sample", "--timeout", "1", code=3)
        self.assertNotIn("noticed", self.cli("report", "sample"))
        self.open_gate("own")
        result = self.wait()
        self.assert_report(Path(result["report"]).read_text(), f"done: {prompts}",
                           f"{first} noticed", f"{last} noticed")
        self.assert_wait_line(result)
        self.assert_stable(result)

    def test_two_tasks_finish_in_start_order(self):
        self.check_two_tasks("amber", "birch")

    def test_two_tasks_finish_in_reverse_order(self):
        self.check_two_tasks("birch", "amber")

    def test_two_notifications_waiting_for_one_answer(self):
        self.start("bg:amber bg:birch slow")
        self.reached("final.reached")
        self.open_gate("amber")
        self.reached("amber.noticed")
        self.open_gate("birch")
        self.reached("birch.noticed")
        self.open_gate("final")
        result = self.wait()
        self.assert_report(Path(result["report"]).read_text(), "done: bg:amber bg:birch slow", "birch noticed")
        self.assert_stable(result)

    def test_finished_task_still_needs_to_be_taken_in(self):
        self.extend_fixture(delay="amber")
        self.start("bg:amber")
        self.waiting(RUNNING + "background amber")
        self.open_gate("amber")
        self.reached("takein.reached")
        self.waiting(TAKE_IN)
        with self.subTest("timed out wait reports unfinished as a list"):
            output = self.cli("wait", "sample", "--timeout", "1", "--json", code=3)
            self.assertIsInstance(json.loads(output).get("unfinished"), list, output)
        self.open_gate("takein")
        result = self.wait()
        self.assert_report(Path(result["report"]).read_text(), "done: bg:amber", "amber noticed")
        self.assert_stable(result)

    def test_background_limit_names_a_finished_task_that_claude_has_not_taken_in(self):
        self.extend_fixture(delay="amber")
        self.start("bg:amber", "--background-wait", "1")
        self.open_gate("amber")
        self.reached("takein.reached")
        result = self.wait(tasks=("background amber",))
        report = Path(result["report"]).read_text()
        self.assert_report(report, "done: bg:amber", REPORT_TAIL, "- background amber")
        self.assert_wait_line(result)
        self.assert_stable(result, gates=("takein",))

    def test_own_turn_starts_another_task(self):
        self.start("bg:amber>birch+")
        self.waiting(RUNNING + "background amber")
        self.open_gate("amber")
        self.waiting(RUNNING + "background birch")
        self.open_gate("birch")
        self.reached("own.reached")
        self.waiting(OWN_TURN)
        self.open_gate("own")
        result = self.wait()
        self.assert_report(Path(result["report"]).read_text(), "done: bg:amber>birch+",
                           "amber noticed", "birch noticed")

    def test_running_own_turn_can_outlast_the_background_wait(self):
        self.start("bg:amber+", "--background-wait", "1.5")
        self.waiting(RUNNING + "background amber")
        self.open_gate("amber")
        self.reached("own.reached")
        self.waiting(OWN_TURN)
        self.cli("wait", "sample", "--timeout", "2", code=3)
        self.waiting(OWN_TURN)
        self.open_gate("own")
        result = self.wait()
        self.assert_report(Path(result["report"]).read_text(), "done: bg:amber+", "amber noticed")

    def test_subagent_and_watch_are_background_work(self):
        self.extend_fixture(watch_line=True)
        self.start("bg:agent bg:watch")
        self.waiting(RUNNING + "background agent; background watch")
        self.open_gate("agent")
        self.waiting(RUNNING + "background watch")
        self.open_gate("watch")
        result = self.wait()
        self.assert_report(Path(result["report"]).read_text(), "done: bg:agent bg:watch", "line noticed",
                           "agent noticed", "watch noticed")

    def test_failed_background_command_reported_by_claude_leaves_run_completed(self):
        self.extend_fixture(processes=["amber"], failed="amber")
        self.start("bg:amber")
        self.waiting(RUNNING + "background amber")
        pid = self.task_pid("amber")
        self.open_gate("amber")
        result = self.wait()
        self.assert_gone(pid)
        self.assert_report(Path(result["report"]).read_text(), "done: bg:amber", "amber exited with status 7")

    def test_last_own_turn_failure_fails_run_but_keeps_user_turn_completed(self):
        self.start("bg:amber bg:birch!")
        self.waiting(RUNNING + "background amber; background birch")
        self.open_gate("amber")
        self.waiting(RUNNING + "background birch")
        self.open_gate("birch")
        result = self.wait("failed", code=1)
        self.assertRegex(result["error"], r"(?i)api[ _-]+error")
        self.assertEqual(self.status()["turns"][-1]["outcome"], "completed")
        self.assert_report(Path(result["report"]).read_text(), "done: bg:amber bg:birch!", "amber noticed")
        self.assert_stable(result, code=1)
        self.assert_wait_line(result, code=1)

    def test_earlier_own_turn_failure_followed_by_success(self):
        self.start("bg:amber! bg:birch")
        self.waiting(RUNNING + "background amber; background birch")
        self.open_gate("amber")
        self.waiting(RUNNING + "background birch")
        self.open_gate("birch")
        result = self.wait()
        self.assert_report(Path(result["report"]).read_text(), "done: bg:amber! bg:birch",
                           "The agent then began a turn by itself, which failed: api_error", "birch noticed")

    def test_steering_starts_a_turn_and_supersedes_earlier_own_text(self):
        for command, options in (("send", ()), ("send", ("--after",)), ("redirect", ())):
            with self.subTest(command=command, options=options):
                label = "after" if options else command
                first, last = f"{label}first", f"{label}last"
                self.start(f"bg:{first} bg:{last}", label=label)
                self.waiting(RUNNING + f"background {first}; background {last}", label)
                self.open_gate(first)
                self.waiting(RUNNING + f"background {last}", label)
                self.assertIn("Started turn 2", self.cli(command, label, *options, "follow-up"))
                self.waiting(RUNNING + f"background {last}", label)
                self.open_gate(last)
                result = self.wait(label=label)
                report = Path(result["report"]).read_text()
                self.assert_report(report, "done: follow-up (message 2 of this session)", f"{last} noticed")
                self.assertNotIn(f"{first} noticed", report)
                previous = self.cli("report", label, "--turn", "1")
                self.assertIn(f"done: bg:{first} bg:{last}", previous)
                self.assertNotIn(f"{first} noticed", previous)
                self.assert_stable(result, label=label)

    def test_zero_wait_names_leftovers_in_every_output_and_ends_the_processes(self):
        self.extend_fixture(processes=["amber", "birch"])
        self.start("bg:amber bg:birch hold", "--background-wait", "0")
        self.reached("release.reached")
        pids = [self.task_pid(task) for task in ("amber", "birch")]
        self.open_gate("release")
        names = ["background amber", "background birch"]
        result = self.wait(tasks=names, timeout=4)
        self.assert_gone(*pids)
        self.assert_wait_line(result)
        report = Path(result["report"]).read_text()
        self.assertTrue(report.rstrip().endswith("\n".join([REPORT_TAIL] + [f"- {name}" for name in names])), report)
        self.assert_report(report, "done: bg:amber bg:birch hold", REPORT_TAIL)
        events = [json.loads(line) for line in self.cli("logs", "sample", "--tail", "100", "--json").splitlines()]
        self.assertEqual([event["tasks"] for event in events if event.get("type") == "background_unfinished"],
                         [names], events)
        self.assert_stable(result, gates=("amber", "birch"))

    def test_fractional_background_limit_keeps_failed_outcome(self):
        self.start("bg:amber fail", "--background-wait", "1.5")
        self.waiting(RUNNING + "background amber")
        result = self.wait("failed", code=1, tasks=("background amber",), timeout=5)
        self.assertEqual(self.status()["runs"][-1]["background_wait"], 1.5)
        self.assertIn("overloaded", result["error"])
        self.assert_stable(result, code=1, gates=("amber",))

    def test_background_limit_restarts_when_a_task_starts(self):
        self.extend_fixture(late_start=True)
        self.start("bg:amber", "--background-wait", "3")
        self.reached("start-late.reached")
        self.waiting(RUNNING + "background amber")
        first = time.monotonic()
        until(lambda: time.monotonic() >= first + 1.4, 2)
        self.open_gate("start-late")
        self.waiting(RUNNING + "background amber; background late")
        until(lambda: time.monotonic() >= first + 3.2, 3)
        self.waiting(RUNNING + "background amber; background late")
        self.wait(tasks=("background amber", "background late"))

    def test_background_limit_restarts_when_a_task_ends(self):
        self.extend_fixture(delay="amber")
        self.start("bg:amber bg:birch", "--background-wait", "3")
        self.waiting(RUNNING + "background amber; background birch")
        first = time.monotonic()
        until(lambda: time.monotonic() >= first + 1.4, 2)
        self.open_gate("amber")
        self.reached("takein.reached")
        self.waiting(RUNNING + "background birch")
        until(lambda: time.monotonic() >= first + 3.2, 3)
        self.waiting(RUNNING + "background birch")
        self.wait(tasks=("background birch", "background amber"))  # Claude has not reported on amber yet either

    def test_background_limit_restarts_when_a_turn_ends(self):
        self.start("bg:amber", "--background-wait", "3")
        self.waiting(RUNNING + "background amber")
        first = time.monotonic()
        until(lambda: time.monotonic() >= first + 1.4, 2)
        self.assertIn("Started turn 2", self.cli("send", "sample", "hold"))
        self.reached("release.reached")
        self.open_gate("release")
        self.waiting(RUNNING + "background amber")
        until(lambda: time.monotonic() >= first + 3.2, 3)
        self.waiting(RUNNING + "background amber")
        self.wait(tasks=("background amber",))

    def test_interrupt_when_only_background_work_runs(self):
        self.start("bg:amber")
        self.waiting(RUNNING + "background amber")
        self.assertIn("No turn is running", self.cli("interrupt", "sample", code=1))
        self.waiting(RUNNING + "background amber")
        self.open_gate("amber")
        self.wait()

    def test_interrupted_turn_ends_run_without_waiting(self):
        self.extend_fixture(processes=["amber"])
        self.start("bg:amber hold")
        self.reached("release.reached")
        pid = self.task_pid("amber")
        self.cli("interrupt", "sample")
        result = self.wait("interrupted", code=2, tasks=("background amber",), timeout=4)
        self.assert_gone(pid)
        self.assert_stable(result, code=2, gates=("amber", "release"))

    def test_stop_during_wait_ends_the_running_process(self):
        self.extend_fixture(processes=["amber"])
        self.start("bg:amber")
        self.waiting(RUNNING + "background amber")
        pid = self.task_pid("amber")
        self.cli("stop", "sample")
        result = self.wait("stopped", code=2, tasks=None, timeout=4)
        self.assert_gone(pid)
        self.assert_stable(result, code=2, gates=("amber",))
        self.assertEqual(result["unfinished"], [], result)  # a run that was stopped says so instead

    def test_time_limit_during_wait_ends_the_running_process(self):
        self.extend_fixture(processes=["amber"])
        self.start("bg:amber", "--time-limit", "4")
        self.waiting(RUNNING + "background amber")
        pid = self.task_pid("amber")
        result = self.wait("stopped", code=2, tasks=None)
        self.assertIn("Stopped at its time limit", result["error"])
        self.assert_gone(pid)
        self.assert_stable(result, code=2, gates=("amber",))
        self.assertEqual(result["unfinished"], [], result)  # a run that was stopped says so instead

    def test_claude_exit_with_live_tasks_fails_the_run(self):
        self.extend_fixture(processes=["amber"])
        self.start("bg:amber")
        self.waiting(RUNNING + "background amber")
        pid = self.task_pid("amber")
        self.open_gate("claude-exit")
        result = self.wait("failed", code=1, tasks=("background amber",), timeout=4)
        self.assertEqual(result["error"], "Claude exited (status 1)")
        self.assert_gone(pid)
        self.assert_stable(result, code=1, gates=("amber",))
        self.assert_wait_line(result, code=1)

    def test_continue_after_cutoff_waits_for_new_tasks_and_preserves_old_report(self):
        self.extend_fixture(resume="amber")
        self.start("bg:amber", "--background-wait", "0")
        before = self.wait(tasks=("background amber",), timeout=4)
        old_report = Path(before["report"])
        original = old_report.read_bytes()
        self.cli("continue", "sample", "bg:birch", "--background-wait", "8.5")
        progress = self.waiting(RUNNING + "background birch")
        self.assertEqual(progress["runs"][-1]["background_wait"], 8.5)
        self.assertEqual(progress["runs"][-2]["unfinished"], ["background amber"])
        self.open_gate("birch")
        result = self.wait()
        report = Path(result["report"]).read_text()
        self.assert_report(report, "done: bg:birch (message 2 of this session)", "birch noticed")
        self.assertNotIn("amber", report)
        self.assertEqual(old_report.read_bytes(), original)
        self.assert_stable(result, gates=("amber",))
        self.extend_fixture()
        self.cli("continue", "sample", "plain answer")
        self.wait(timeout=4)
        self.assertEqual(self.status()["runs"][-1]["background_wait"], 600)
        self.assertEqual(old_report.read_bytes(), original)

    def test_background_wait_argument_validation(self):
        self.start("plain answer")
        self.wait()
        for verb in ("start", "continue"):
            args = ("new", "-C", str(self.work), "--prompt", "plain answer") if verb == "start" else ("sample", "again")
            for value in ("-1", "nan", "inf", "-inf"):
                with self.subTest(verb=verb, value=value):
                    self.assertIn("The background wait must be zero or a positive number of seconds",
                                  self.cli(verb, *args, f"--background-wait={value}", code=1))
            with self.subTest(verb=verb, tool="codex-job"):
                error = self.cli(verb, *args, "--background-wait", "1", code=2, tool=CODEX_JOB)
                self.assertIn("--background-wait", error)
        self.assertEqual(len(self.status()["runs"]), 1)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        sys.exit(child_task(*sys.argv[2:]))
    if "OUTSIDE_CLAUDE_FIXTURE" in os.environ:
        fixture = os.environ["OUTSIDE_CLAUDE_FIXTURE"]
        runpy.run_path(fixture, init_globals={"print": FixtureOutput()}, run_name="__main__")
    else:
        unittest.main()
