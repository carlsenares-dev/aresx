"""Exercise claude-job with an offline Claude Code stand-in (fake-claude.py) and the shared job machinery."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
CLAUDE_JOB = [sys.executable, str(ROOT / "scripts/claude-job")]
CODEX_JOB = [sys.executable, str(ROOT / "scripts/codex-job")]
sys.path.insert(0, str(ROOT / "scripts"))
from aresx import claude, store  # noqa: E402


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class ClaudeJobs(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name).resolve()
        self.jobs = self.work / "state" / "jobs"
        self.home = self.work / "home"
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), ARESX_JOBS_DIR=str(self.jobs),
                        CLAUDE_BIN=str(ROOT / "tests/fake-claude.py"), FAKE_CLAUDE=str(self.work),
                        ARESX_LEAD="example", CLAUDE_CONFIG_DIR=str(self.home / ".claude"),
                        CLAUDE_CODE_SESSION_ID="session-1", CLAUDECODE="1", CLAUDE_EFFORT="max",
                        CODEX_BIN=str(ROOT / "tests/fake-codex.py"), FAKE_CODEX=str(self.work),
                        CODEX_HOME=str(self.home / ".codex"), CODEX_JOB_MODEL="luna")
        self.env.pop("CLAUDE_JOB_MODEL", None)
        self.env.pop("ANTHROPIC_API_KEY", None)
        self.addCleanup(self.finish)

    def finish(self):
        for path in self.jobs.glob("*/job.json"):
            job = json.loads(path.read_bytes())
            if job["state"] in ("running", "starting", "finishing"):
                tool = CLAUDE_JOB if job["agent"] == "claude" else CODEX_JOB
                subprocess.run(tool + ["stop", path.parent.name], env=self.env, capture_output=True, timeout=20)
        pid = self.work / "descendant"
        if pid.exists() and not gone(int(pid.read_text())):
            os.kill(int(pid.read_text()), 9)

    def cli(self, *args, code=0, tool=None):
        p = subprocess.run((tool or CLAUDE_JOB) + list(args), capture_output=True, text=True, env=self.env,
                           cwd=self.work, timeout=30)
        self.assertEqual(p.returncode, code, (args, p.stdout, p.stderr))
        return p.stdout if code == 0 else p.stdout + p.stderr

    def start(self, *args, label="sample", code=0):
        return self.cli("start", label, "-C", str(self.work), *args, code=code)

    def test_worker_launch_and_reopen_use_the_callers_umask(self):
        created = self.work / "agent-created"
        for family, cli in (("codex", CODEX_JOB), ("claude", CLAUDE_JOB)):
            with self.subTest(family=family):
                key = family.upper() + "_BIN"
                wrapper = self.work / family
                wrapper.write_text('#!/bin/sh\n/bin/sh -c ": > agent-created"\nexec "$AGENT_FIXTURE" "$@"\n')
                wrapper.chmod(0o755)
                env = dict(self.env, AGENT_FIXTURE=self.env[key], **{key: str(wrapper)})
                for mask, args in (
                    (0o027, ["start", family, "-C", str(self.work), "--prompt", "finish first"]),
                    (0o002, ["continue", family, "finish second"]),
                ):
                    result = subprocess.run(cli + args, env=env, cwd=self.work, umask=mask,
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                    self.cli("wait", family, tool=cli)
                    self.assertEqual(stat.S_IMODE(created.stat().st_mode), 0o666 & ~mask)
                    self.assertEqual(stat.S_IMODE((self.jobs / family / "job.json").stat().st_mode), 0o600)
                    created.unlink()

    def status(self, label="sample"):
        return json.loads(self.cli("status", label, "--json"))

    def calls(self):
        file = self.work / "claude-calls"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def until(self, check, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return
            time.sleep(.05)
        self.fail(f"Timed out at {check}")

    def reached(self, gate):
        """Wait until the stand-in stands at this gate; `open` lets it go on."""
        self.until((self.work / f"{gate}.reached").exists)

    def open(self, gate):
        (self.work / gate).touch()

    def arm(self, *names):
        for name in names:
            (self.work / name).touch()

    def states(self):
        return [m["state"] for m in self.status()["messages"]]

    def transcript(self):
        file = self.work / "claude-sessions" / f"{self.status()['thread_id']}.jsonl"
        return [json.loads(line)["text"] for line in file.read_text().splitlines()] if file.exists() else []

    def report(self, turn=None, label="sample"):
        return self.cli("report", label, *(["--turn", str(turn)] if turn else []))

    def test_start_wait_report_tokens_and_environment(self):
        self.start("--prompt", "first task", "--wait")
        job = self.status()
        self.assertEqual((job["agent"], job["state"], job["model"], job["sandbox"]),
                         ("claude", "completed", "opus", "workspace-write"))
        self.assertEqual(self.report().strip(), "done: first task (message 1 of this session)")
        [turn] = job["turns"]
        self.assertEqual(turn["tokens"], {"input": 10, "cached": 5, "output": 4, "reasoning": 1})
        self.assertTrue(turn["tokens_known"])
        self.assertEqual(turn["id"], job["messages"][0]["client_id"])
        [call] = self.calls()
        argv = call["argv"]
        for flag in ("-p", "--verbose"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--input-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--session-id") + 1], job["thread_id"])
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertNotIn("--effort", argv)
        self.assertEqual(call["cwd"], str(self.work))
        # The user's configuration folder passes through; the calling session's identity and no API key do not.
        self.assertEqual(call["env"], ["CLAUDE_CONFIG_DIR"])
        [row] = [json.loads(line) for line in (self.jobs / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual((row["agent"], row["turn_id"], row["input"]), ("claude", turn["id"], 10))
        usage = json.loads(self.cli("usage", "--json"))
        self.assertEqual(usage["groups"][job["id"]]["turns"], 1)
        self.assertEqual(usage["limits"]["source"], "unsupported")
        self.assertEqual(json.loads(self.cli("usage", "--json", tool=CODEX_JOB))["groups"], {})

    def test_message_to_a_running_turn_joins_it(self):
        self.start("--prompt", "hold the line")
        self.until(lambda: self.status()["state"] == "running")
        self.assertIn("Steer accepted", self.cli("send", "sample", "also this"))
        self.assertEqual(self.states(), ["accepted", "held"])
        self.open("release")
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual(self.states(), ["accepted", "accepted"])
        self.assertEqual(len(job["turns"]), 1)
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 1])
        self.assertEqual(self.report().strip(), "done: hold the line + also this (message 1 of this session)")

    def hold_follow_up(self, *more, prompt="slow answer"):
        """A turn writes its final text and the follow-ups sent meanwhile are held."""
        self.start("--prompt", prompt)
        self.reached("final")
        for text in ("follow-up", *more):
            self.assertIn("Steer accepted", self.cli("send", "sample", text))
        self.assertEqual(self.states(), ["accepted"] + ["held"] * (1 + len(more)))

    def test_message_during_the_final_answer_runs_as_its_own_turn(self):
        """Whether Claude starts on the held message before or after the worker has read the first turn's result."""
        for label in ("claude-first", "worker-first"):
            with self.subTest(label):
                if label == "worker-first":
                    self.arm("claude-next-gate")
                self.hold_follow_up()
                if label == "claude-first":
                    supervisor = self.status()["owner"]["pid"]
                    os.kill(supervisor, signal.SIGSTOP)
                    self.open("final")
                    self.until(lambda: self.calls() and len(self.transcript()) == 2)
                    os.kill(supervisor, signal.SIGCONT)
                else:
                    self.open("final")
                    self.until(lambda: self.status()["turns"][0]["outcome"])
                    job = self.status()
                    self.assertEqual((job["state"], len(job["turns"]), self.states()[1]), ("running", 1, "held"))
                    self.open("next")
                self.cli("wait", "sample")
                job = self.status()
                self.assertEqual([t["outcome"] for t in job["turns"]], ["completed", "completed"])
                self.assertEqual([m["turn"] for m in job["messages"]], [1, 2])
                self.assertEqual(job["turns"][1]["id"], job["messages"][1]["client_id"])
                self.assertEqual([t["tokens"]["input"] for t in job["turns"]], [10, 10])
                self.assertEqual(self.report(1).strip(), "done: slow answer (message 1 of this session)")
                self.assertEqual(self.report(2).strip(), "done: follow-up (message 2 of this session)")
                self.assertEqual(len(self.calls()), 1)
            self.tearDown_job()

    def tearDown_job(self):
        """Start over with the same label."""
        shutil.rmtree(self.jobs / "sample")
        for file in self.work.iterdir():
            if file.is_file():
                file.unlink()

    def test_several_held_messages_start_as_one_turn(self):
        self.hold_follow_up("another")
        self.open("final")
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 2, 2])
        self.assertEqual(self.report().strip(), "done: follow-up + another (message 2 of this session)")

    def test_continue_resumes_the_same_session(self):
        self.start("--prompt", "first", "--wait")
        session = self.status()["thread_id"]
        self.cli("continue", "sample", "second", "-m", "sonnet", "--effort", "high", "--wait")
        job = self.status()
        self.assertEqual(job["thread_id"], session)
        first, second = (call["argv"] for call in self.calls())
        self.assertEqual(second[second.index("--resume") + 1], session)
        self.assertNotIn("--session-id", second)
        self.assertEqual((second[second.index("--model") + 1], second[second.index("--effort") + 1]),
                         ("sonnet", "high"))
        self.assertEqual(self.report(2).strip(), "done: second (message 2 of this session)")
        self.assertEqual((job["turns"][1]["model"], job["turns"][1]["effort"]), ("sonnet", "high"))

    def sessions(self):
        return [next(f for f in ("--session-id", "--resume") if f in c["argv"]) for c in self.calls()]

    def test_continue_creates_the_session_when_claude_never_stored_it(self):
        # Claude acknowledged the first message, then exited before it started on it and stored the session.
        self.arm("claude-die-once")
        self.start("--prompt", "first", "--wait", code=1)
        job = self.status()
        self.assertEqual((job["turns"], job["messages"][0]["state"], job["messages"][0]["never_started"]),
                         ([], "failed", True))
        self.cli("continue", "sample", "again", "--wait")
        self.assertEqual(self.sessions(), ["--session-id", "--resume", "--session-id"])
        self.assertEqual({c["argv"][c["argv"].index(f) + 1] for c, f in zip(self.calls(), self.sessions())},
                         {job["thread_id"]})
        self.assertEqual(self.status()["turns"][-1]["outcome"], "completed")
        self.assertEqual(self.report().strip(), "done: again (message 1 of this session)")

    def refused(self):
        calls = len(self.calls())
        self.cli("continue", "sample", "again", "--wait", code=1)
        self.assertIn("no longer has this job's conversation", self.status()["error"])
        self.assertEqual(self.sessions()[calls:], ["--resume"])

    def test_a_conversation_that_may_have_started_is_never_created_anew(self):
        """Not proven: output that can't be read, a turn that began, a stop, a lost supervisor, an older record."""
        for case in ("unreadable", "started", "stopped", "supervisor", "record"):
            with self.subTest(case):
                if case == "unreadable":
                    (self.work / "claude-die-once").write_text("Warning: not an event")
                    self.start("--prompt", "first", "--wait", code=1)
                elif case == "started":
                    self.arm("claude-die-started")
                    self.start("--prompt", "first", "--wait", code=1)
                    self.assertEqual([t["outcome"] for t in self.status()["turns"]], ["failed"])
                elif case == "record":
                    self.arm("claude-die-once")
                    self.start("--prompt", "first", "--wait", code=1)
                    record = self.jobs / "sample/job.json"
                    job = json.loads(record.read_text())
                    del job["messages"][0]["never_started"]
                    record.write_text(json.dumps(job))
                else:
                    self.start("--prompt", "hold")
                    self.reached("release")
                    if case == "stopped":
                        self.cli("stop", "sample")
                    else:
                        os.kill(self.status()["owner"]["pid"], signal.SIGKILL)
                        self.cli("wait", "sample", code=1)
                    (self.work / "claude-sessions" / f"{self.status()['thread_id']}.jsonl").unlink()
                self.assertFalse(self.status()["messages"][0].get("never_started"))
                self.refused()
            self.tearDown_job()

    def test_continue_fails_when_the_conversation_is_gone(self):
        self.start("--prompt", "first", "--wait")
        session = self.status()["thread_id"]
        (self.work / "claude-sessions" / f"{session}.jsonl").unlink()  # for example, Claude's transcript cleanup
        self.cli("continue", "sample", "again", "--wait", code=1)
        self.assertIn("no longer has this job's conversation", self.status()["error"])
        self.assertEqual(["--session-id", "--resume"],
                         [next(f for f in ("--session-id", "--resume") if f in c["argv"]) for c in self.calls()])

    def test_continue_resumes_a_session_claude_reports_in_use(self):
        self.start("--prompt", "first", "--wait")
        record = self.jobs / "sample/job.json"
        job = json.loads(record.read_text())
        for message in job["messages"]:
            message.pop("dispatched_at")  # the job lost track of having sent it
        record.write_text(json.dumps(job))
        self.cli("continue", "sample", "again", "--wait")
        first, refused, retried = (call["argv"] for call in self.calls())
        self.assertIn("--session-id", refused)
        self.assertIn("--resume", retried)
        self.assertEqual(self.report().strip(), "done: again (message 2 of this session)")

    def test_other_startup_errors_are_not_retried(self):
        (self.work / "claude-stderr").write_text("Error: listen EADDRINUSE: address already in use 127.0.0.1:9")
        self.start("--prompt", "first", "--wait", code=1)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("address already in use", self.status()["error"])

    def test_interrupt_and_redirect(self):
        self.start("--prompt", "hold on")
        self.until(lambda: self.status()["state"] == "running")
        self.cli("interrupt", "sample")
        self.assertEqual(self.cli("wait", "sample", code=2).split(": ")[1].split(".")[0], "interrupted")
        self.cli("continue", "sample", "hold again")
        self.until(lambda: self.status()["state"] == "running")
        self.cli("redirect", "sample", "new direction")
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([t["outcome"] for t in job["turns"]], ["interrupted", "interrupted", "completed"])
        self.assertEqual(self.report().strip(), "done: new direction (message 3 of this session)")

    def test_follow_ups_keep_the_settings_of_the_latest_continue(self):
        self.start("-s", "danger-full-access", "--prompt", "first", "--wait")
        self.cli("continue", "sample", "hold this", "-s", "read-only", "-m", "sonnet")
        self.until(lambda: self.status()["state"] == "running")
        self.cli("send", "sample", "--after", "later")
        self.cli("redirect", "sample", "new direction")
        self.cli("wait", "sample")
        self.cli("continue", "sample", "again", "--wait")
        turns = self.status()["turns"]
        self.assertEqual([t["sandbox"] for t in turns], ["danger-full-access"] + ["read-only"] * 4)
        self.assertEqual([t["model"] for t in turns], ["opus"] + ["sonnet"] * 4)
        calls = [c["argv"] for c in self.calls()]
        self.assertIn("--dangerously-skip-permissions", calls[0])
        for argv in calls[1:]:
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")

    def test_wait_reports_the_last_turn_after_a_redirect_overtakes_a_follow_up(self):
        self.start("--prompt", "hold on")
        self.until(lambda: self.status()["state"] == "running")
        self.cli("send", "sample", "--after", "two")
        self.cli("redirect", "sample", "three")
        result = json.loads(self.cli("wait", "sample", "--json"))
        turns = self.status()["turns"]
        self.assertEqual([t["outcome"] for t in turns], ["interrupted", "completed", "completed"])
        self.assertEqual(result["report"], turns[-1]["report"])
        self.assertEqual(self.report().strip(), "done: two (message 3 of this session)")

    def test_a_turn_after_a_token_gap_counts_its_own_tokens(self):
        self.start("--prompt", "hold on")
        self.until(lambda: self.status()["state"] == "running")
        self.cli("stop", "sample")  # the stopped turn's use is unknown
        self.cli("continue", "sample", "next", "--wait")
        turn = self.status()["turns"][-1]
        self.assertEqual((turn["tokens"]["input"], turn["tokens"]["output"], turn["tokens_known"]), (10, 4, True))

    def test_interrupt_cancels_the_messages_held_behind_the_turn(self):
        self.hold_follow_up("another")
        self.cli("interrupt", "sample")
        self.cli("wait", "sample", code=2)
        job = self.status()
        self.assertEqual([m["state"] for m in job["messages"]], ["accepted", "cancelled", "cancelled"])
        self.assertEqual([m["turn"] for m in job["messages"]], [1, None, None])
        self.assertEqual([t["outcome"] for t in job["turns"]], ["interrupted"])
        self.assertIn("Cancelled", job["messages"][2]["reason"])
        self.assertEqual(len(self.transcript()), 1)

    def test_interrupt_keeps_a_steer_with_its_turn(self):
        self.start("--prompt", "hold slow")
        self.reached("release")
        self.cli("send", "sample", "taken")
        self.open("release")
        self.reached("final")
        self.assertEqual(self.states(), ["accepted", "accepted"])
        self.cli("interrupt", "sample")
        self.cli("wait", "sample", code=2)
        job = self.status()
        self.assertEqual([(m["state"], m["turn"]) for m in job["messages"]], [("accepted", 1)] * 2)

    def between_turns(self):
        """The first turn is over; Claude holds the follow-up and has not started on it."""
        self.arm("claude-next-gate")
        self.hold_follow_up()
        self.open("final")
        self.reached("next")
        self.until(lambda: self.status()["turns"][0]["outcome"])

    def test_interrupt_when_only_a_held_message_is_left(self):
        self.between_turns()
        self.cli("interrupt", "sample")
        self.cli("wait", "sample", code=2)
        job = self.status()
        self.assertEqual([(m["state"], m["turn"]) for m in job["messages"]], [("accepted", 1), ("cancelled", None)])
        self.assertEqual([t["outcome"] for t in job["turns"]], ["completed"])
        self.assertEqual(self.transcript(), ["slow answer"])

    def test_redirect_when_only_a_held_message_is_left(self):
        self.between_turns()
        self.cli("redirect", "sample", "new direction")
        self.open("next")
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([(m["state"], m["turn"]) for m in job["messages"]],
                         [("accepted", 1), ("cancelled", None), ("accepted", 2)])
        self.assertEqual(self.transcript(), ["slow answer", "new direction"])

    def test_messages_when_only_a_held_message_is_left(self):
        self.between_turns()
        self.assertIn("Follow-up queued", self.cli("send", "sample", "--after", "later"))
        self.assertIn("Steer accepted", self.cli("send", "sample", "with it"))
        self.assertIn("A turn is running", self.cli("continue", "sample", "no", code=1))
        self.assertEqual(self.states(), ["accepted", "held", "queued", "held", "failed"])
        self.open("next")
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 2, 3, 2, None])
        self.assertEqual(self.transcript(), ["slow answer", "follow-up + with it", "later"])

    def test_an_interrupt_that_meets_the_held_message_starting_ends_its_turn(self):
        self.hold_follow_up(prompt="slow answer")
        self.cli("send", "sample", "hold then")
        supervisor = self.status()["owner"]["pid"]
        os.kill(supervisor, signal.SIGSTOP)  # the worker still believes the first turn runs
        self.open("final")
        self.reached("release")
        interrupt = subprocess.Popen(CLAUDE_JOB + ["interrupt", "sample"], env=self.env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        self.until(lambda: json.loads((self.jobs / "sample/job.json").read_text())["requests"][-1]["action"] == "interrupt")
        os.kill(supervisor, signal.SIGCONT)
        self.assertEqual(interrupt.wait(20), 0)
        self.cli("wait", "sample", code=2)
        job = self.status()
        self.assertEqual([t["outcome"] for t in job["turns"]], ["completed", "interrupted"])
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 2, 2])

    def test_interrupt_before_claude_starts_creates_no_turn(self):
        self.arm("claude-start-gate")
        with subprocess.Popen(CLAUDE_JOB + ["start", "sample", "-C", str(self.work), "--prompt", "first", "--wait"],
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as start:
            self.reached("start")
            self.until(lambda: self.states() == ["held"])
            self.cli("interrupt", "sample")
            start.communicate(timeout=20)
            self.assertEqual(start.returncode, 2)
        job = self.status()
        self.assertEqual((job["state"], job["turns"], job["messages"][0]["state"], job["requests"][0]["state"]),
                         ("interrupted", [], "cancelled", "failed"))
        (self.work / "claude-start-gate").unlink()
        self.cli("continue", "sample", "again", "--wait")  # Claude never stored the conversation, and said so
        self.assertEqual(self.sessions(), ["--session-id", "--resume", "--session-id"])

    def test_messages_held_behind_a_failed_turn_run_as_their_own_turn(self):
        self.hold_follow_up(prompt="slow fail")
        self.open("final")
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([t["outcome"] for t in job["turns"]], ["failed", "completed"])
        self.assertEqual(job["turns"][0]["error"], "API Error: overloaded")
        self.assertEqual([(m["state"], m["turn"]) for m in job["messages"]], [("accepted", 1), ("accepted", 2)])
        self.assertEqual(self.report(2).strip(), "done: follow-up (message 2 of this session)")

    def test_claudes_own_turn_is_counted_but_credited_to_no_message(self):
        self.start("--prompt", "slow background")
        self.reached("final")
        self.cli("send", "sample", "--after", "later")
        self.open("final")
        self.reached("own")
        self.until(lambda: self.states() == ["accepted", "held"])
        # The held message joins Claude's own turn at its tool result, which makes it the message's turn.
        self.open("own")
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 2])
        self.assertEqual(self.report(2).strip(), "task noticed, done: later")
        self.tearDown_job()

        self.start("--prompt", "slow background")
        self.reached("final")
        self.cli("send", "sample", "--after", "later")
        self.open("final")
        self.reached("own")
        self.until(lambda: self.states() == ["accepted", "held"])
        self.cli("redirect", "sample", "instead")  # ends Claude's own turn and cancels the held message
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([(m["state"], m["turn"]) for m in job["messages"]],
                         [("accepted", 1), ("cancelled", None), ("accepted", 2)])
        self.assertEqual([t["tokens"]["input"] for t in job["turns"]], [10, 10])
        self.assertEqual(job["token_total"]["input"], 30)
        log = [json.loads(line) for line in self.cli("logs", "sample", "--json").splitlines()]
        self.assertEqual([(e["outcome"], e["tokens"]["input"]) for e in log if e["type"] == "own_turn"],
                         [("interrupted", 10)])

    def log(self, kind):
        return [e for e in map(json.loads, self.cli("logs", "sample", "--json").splitlines()) if e["type"] == kind]

    def leave_running(self, prompt="bg:one", *args):
        """Start a job whose first turn is over while its background tasks run."""
        self.start("--prompt", prompt, *args)
        self.until(lambda: self.status()["turns"] and self.status()["turns"][0]["outcome"])

    def waiting(self):
        return self.status()["runs"][-1].get("waiting")

    def test_a_run_goes_on_until_claude_has_taken_in_its_background_task(self):
        self.leave_running()
        self.until(self.waiting)
        self.assertEqual(self.waiting(), "Still running in the background: background one")
        self.assertIn("timed out", self.cli("wait", "sample", "--timeout", "1", code=3))
        self.assertEqual(self.status()["state"], "running")
        answer = "done: bg:one (message 1 of this session)"
        self.assertEqual(self.report().strip(), answer)  # what there is so far
        self.open("one")
        result = json.loads(self.cli("wait", "sample", "--json"))
        self.assertEqual((result["state"], result["unfinished"]), ("completed", []))
        self.assertEqual(Path(result["report"]).read_text(), f"{answer}\n\none noticed\n")
        job = self.status()
        self.assertNotIn("waiting", job["runs"][-1])
        self.assertNotIn("unfinished", job["runs"][-1])
        self.assertEqual([(t["outcome"], t["tokens"]["input"]) for t in job["turns"]], [("completed", 10)])
        self.assertEqual(job["token_total"]["input"], 20)
        self.assertEqual(self.sessions(), ["--session-id"])

    def test_every_background_task_is_waited_for(self):
        self.leave_running("bg:one>three bg:two")
        for number, name in enumerate(("one", "three", "two"), 1):
            self.assertEqual(self.status()["state"], "running")
            self.open(name)
            self.until(lambda: len(self.log("own_turn")) == number)
        self.cli("wait", "sample")
        self.assertEqual(self.report().split("\n\n")[1:], ["one noticed", "three noticed", "two noticed\n"])

    def test_tasks_that_end_together_are_both_taken_in(self):
        self.start("--prompt", "slow bg:one bg:two")
        self.reached("final")
        for name in ("one", "two"):
            self.open(name)
            self.until((self.work / f"{name}.noticed").exists)
        self.open("final")
        self.cli("wait", "sample")
        self.assertEqual(self.report().split("\n\n")[1:], ["two noticed\n"])
        self.assertEqual(len(self.log("own_turn")), 1)  # Claude answers both in one

    def test_a_task_that_a_running_turn_takes_in_holds_nothing_up(self):
        self.start("--prompt", "bg:one hold")
        self.reached("release")
        self.open("one")
        self.until((self.work / "one.noticed").exists)
        self.open("release")
        begun = time.monotonic()
        self.cli("wait", "sample")
        self.assertLess(time.monotonic() - begun, claude.NOTICE_TIMEOUT / 2)
        self.assertEqual(self.report().strip(), "done: bg:one hold (message 1 of this session)")

    def test_messages_while_only_background_work_runs_start_a_new_turn(self):
        for action in (["send", "sample"], ["send", "sample", "--after"], ["redirect", "sample"]):
            with self.subTest(action):
                self.leave_running()
                self.assertIn("No turn is running", self.cli("interrupt", "sample", code=1))
                self.assertIn("Started turn 2", self.cli(*action, "and this"))
                self.until(lambda: self.status()["turns"][1]["outcome"])
                self.assertEqual(self.status()["state"], "running")  # the task still runs
                self.open("one")
                self.cli("wait", "sample")
                job = self.status()
                self.assertEqual((len(job["runs"]), [t["outcome"] for t in job["turns"]]), (1, ["completed"] * 2))
                self.assertEqual(self.report(1).strip(), "done: bg:one (message 1 of this session)")
                self.assertEqual(self.report(2).strip(), "done: and this (message 2 of this session)\n\none noticed")
            self.tearDown_job()

    def test_controls_during_a_turn_of_claudes_own(self):
        for case in ("interrupt", "send", "redirect", "stop"):
            with self.subTest(case):
                self.leave_running("bg:one+")
                self.open("one")
                self.reached("own")
                self.until(lambda: self.waiting() == "Claude is on a turn of its own")
                if case == "stop":
                    self.cli("stop", "sample")
                    self.assertEqual(self.status()["state"], "stopped")
                    self.assertTrue(gone(self.calls()[-1]["pid"]))
                    self.tearDown_job()
                    continue
                if case == "interrupt":
                    self.assertIn("No turn is running", self.cli("interrupt", "sample", code=1))
                    self.open("own")
                    self.cli("wait", "sample")
                    self.assertTrue(self.report().endswith("\n\none noticed\n"))
                else:
                    # As when Claude works on a message it holds: a send joins, a redirect waits for the turn to end.
                    with subprocess.Popen(CLAUDE_JOB + [case, "sample", "and this"], env=self.env,
                                          stdout=subprocess.PIPE, text=True) as message:
                        self.until(lambda: self.states() == ["accepted", "held"])
                        self.open("own")
                        self.assertIn("Started turn 2", message.communicate(timeout=20)[0])
                    self.cli("wait", "sample")
                    self.assertEqual(self.report(1).strip(), "done: bg:one+ (message 1 of this session)")
                    self.assertEqual(self.report(2).strip(), "one noticed, done: and this")
            self.tearDown_job()

    def test_an_own_turn_before_a_later_message_is_not_in_its_report(self):
        self.leave_running("bg:one bg:two")
        self.open("one")
        self.until(lambda: self.log("own_turn"))
        self.cli("send", "sample", "and this")
        self.open("two")
        self.cli("wait", "sample")
        self.assertEqual(self.report(1).strip(), "done: bg:one bg:two (message 1 of this session)")
        self.assertEqual(self.report(2).strip(), "done: and this (message 2 of this session)\n\ntwo noticed")
        self.assertEqual([e["text"] for e in self.log("own_turn")], ["one noticed", "two noticed"])

    def test_an_own_turn_that_fails_without_a_word_fails_the_run(self):
        self.leave_running("bg:one!")
        self.open("one")
        self.assertIn("api_error", self.cli("wait", "sample", code=1))
        job = self.status()
        self.assertEqual((job["state"], job["error"]), ("failed", "api_error"))
        self.assertEqual([(t["outcome"], t["error"], t["tokens"]["input"]) for t in job["turns"]],
                         [("completed", None, 10)])
        self.assertEqual(self.report().strip(), "done: bg:one! (message 1 of this session)")

    def test_a_failed_turn_stays_the_outcome_whatever_claude_does_by_itself(self):
        self.leave_running("fail bg:one")
        self.assertEqual(self.status()["state"], "running")
        self.open("one")
        self.assertIn("API Error: overloaded", self.cli("wait", "sample", code=1))
        self.assertEqual(self.report().strip(), "one noticed")

    def test_claude_exits_while_a_background_task_runs(self):
        self.leave_running()
        self.arm("claude-exit")
        self.assertIn("Claude exited (status 1)", self.cli("wait", "sample", code=1))
        job = self.status()
        self.assertEqual((job["state"], job["runs"][-1]["unfinished"]), ("failed", ["background one"]))
        self.assertNotIn("waiting", job["runs"][-1])
        self.assertIn("\n- background one\n", self.report())

    def test_stop_and_the_time_limit_end_a_run_that_waits(self):
        for case, error in (("stop", None), ("limit", "Stopped at its time limit")):
            with self.subTest(case):
                self.leave_running("bg:one", *(["--time-limit", "4"] if case == "limit" else []))
                if case == "stop":
                    self.until(self.waiting)
                    self.cli("stop", "sample")
                self.cli("wait", "sample", code=2)
                job = self.status()
                self.assertEqual((job["state"], job["error"]), ("stopped", error))
                self.assertNotIn("waiting", job["runs"][-1])
                self.assertTrue(gone(self.calls()[-1]["pid"]))
            self.tearDown_job()

    def test_the_background_wait_ends_and_names_what_still_ran(self):
        for limit in ("1", "0"):
            with self.subTest(limit):
                self.start("--prompt", "bg:one bg:two", "--background-wait", limit)
                line = self.cli("wait", "sample")
                self.assertIn("sample: completed, but background work was still running or not reported on yet (what "
                              "ran ended with the job): background one; background two. Report: ", line)
                result = json.loads(self.cli("wait", "sample", "--json"))
                self.assertEqual((result["state"], result["unfinished"]),
                                 ("completed", ["background one", "background two"]))
                job = self.status()
                self.assertEqual(job["runs"][-1]["unfinished"], result["unfinished"])
                self.assertTrue(job["runs"][-1]["cleanup_verified"])
                self.assertEqual([e["tasks"] for e in self.log("background_unfinished")], [result["unfinished"]])
                self.assertEqual(self.report(), "done: bg:one bg:two (message 1 of this session)\n\n"
                                 "Not in this report: background work that was still running when the run ended, or "
                                 "that had ended but was not reported on yet:\n- background one\n- background two\n")
                self.assertTrue(gone(self.calls()[-1]["pid"]))
            self.tearDown_job()

    def test_a_cut_off_names_a_task_that_ended_but_was_not_reported_on(self):
        # Claude is just about to begin its turn for the task, or on it. It gets no further than the gate `own`.
        self.start("--prompt", "slow bg:one+", "--background-wait", "0")
        self.reached("final")
        self.open("one")
        self.until((self.work / "one.noticed").exists)
        self.open("final")
        result = json.loads(self.cli("wait", "sample", "--json"))
        self.assertEqual((result["state"], result["unfinished"]), ("completed", ["background one"]))
        self.assertTrue(self.report().endswith("not reported on yet:\n- background one\n"))
        self.assertIn("still running or not reported on yet", self.cli("wait", "sample"))

    def test_claude_dies_on_its_turn_for_a_task_that_ended(self):
        self.leave_running("bg:one+")
        self.open("one")
        self.reached("own")
        os.kill(self.calls()[-1]["pid"], signal.SIGKILL)
        result = json.loads(self.cli("wait", "sample", "--json", code=1))
        self.assertEqual((result["state"], result["unfinished"]), ("failed", ["background one"]))

    def test_claudes_own_turns_count_in_every_sum_of_tokens(self):
        def sums():
            [row] = json.loads(self.cli("list", "--json"))
            [shown] = json.loads(self.cli("overview", "--json"))["jobs"]
            [used] = json.loads(self.cli("usage", "--json"))["groups"].values()
            self.assertEqual(shown["tokens"], row["tokens"])
            return row["tokens"]["input"], shown["run_tokens"]["input"], used["input"], used["turns"]

        self.leave_running("bg:one bg:two")
        for number, name in enumerate(("one", "two"), 1):
            self.open(name)
            self.until(lambda: len(self.log("own_turn")) == number)
            self.assertEqual(sums(), (10 + 10 * number, 10 + 10 * number, 10 + 10 * number, 1))  # each turn takes 10
        self.cli("wait", "sample")
        self.assertEqual(sums(), (30, 30, 30, 1))
        self.cli("continue", "sample", "and this", "--wait")
        self.assertEqual(sums(), (40, 10, 40, 2))
        job = self.status()
        self.assertEqual([t["tokens"]["input"] for t in job["turns"]], [10, 10])
        self.assertEqual(job["token_total"]["input"], 40)

    def test_a_continue_sets_its_own_background_wait(self):
        self.start("--prompt", "first", "--wait")
        self.cli("continue", "sample", "bg:one", "--background-wait", "0")
        self.assertIn("still running", self.cli("wait", "sample"))
        self.assertEqual([r.get("background_wait") for r in self.status()["runs"]], [600, 0])
        for value in ("-1", "nan", "inf"):
            self.assertIn("The background wait must be zero or a positive number of seconds",
                          self.cli("continue", "sample", "no", f"--background-wait={value}", code=1))
        self.cli("start", "other", "-C", str(self.work), "--prompt", "no", "--background-wait", "1", code=2,
                 tool=CODEX_JOB)

    def test_an_interrupt_ends_a_run_whose_background_task_goes_on(self):
        self.start("--prompt", "bg:one hold")
        self.reached("release")
        self.cli("interrupt", "sample")
        self.assertIn("interrupted, but background work was still running", self.cli("wait", "sample", code=2))
        self.assertEqual(self.status()["runs"][-1]["unfinished"], ["background one"])

    def test_an_interrupt_ends_a_run_whose_last_turn_had_failed(self):
        self.leave_running("fail bg:one+ bg:two")
        self.open("one")
        self.reached("own")
        self.until(lambda: self.waiting() == "Claude is on a turn of its own")
        with subprocess.Popen(CLAUDE_JOB + ["send", "sample", "--after", "later"], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as message:
            self.until(lambda: self.states() == ["accepted", "held"])
            self.assertIn("Interrupt accepted", self.cli("interrupt", "sample"))
            self.assertIn("Cancelled by an interrupt", message.communicate(timeout=20)[1])
        result = json.loads(self.cli("wait", "sample", "--timeout", "10", "--json", code=1))
        self.assertEqual((result["state"], result["error"]), ("failed", "API Error: overloaded"))
        self.assertIn("background two", result["unfinished"])

    def test_no_wait_without_background_tasks_or_word_of_them(self):
        for prompt in ("first", "bg:one"):
            with self.subTest(prompt):
                if prompt == "bg:one":
                    self.arm("claude-no-snapshots")
                self.start("--prompt", prompt, "--wait")
                run = self.status()["runs"][-1]
                self.assertNotIn("unfinished", run)
                [ended], [idle] = self.log("turn_ended"), self.log("idle")
                # Claude's exit and the cleanup are in between; one that has a task left takes three seconds to end.
                self.assertLess(store.epoch(idle["time"]) - store.epoch(ended["time"]), 3 if prompt == "first" else 8)
            self.tearDown_job()

    def test_stop_and_crash_settle_a_held_message(self):
        for case in ("stop", "crash"):
            with self.subTest(case):
                self.between_turns()
                if case == "stop":
                    self.cli("stop", "sample")
                else:
                    os.kill(self.calls()[-1]["pid"], signal.SIGKILL)
                    self.cli("wait", "sample", code=1)
                message = self.status()["messages"][1]
                self.assertIn(message["state"], ("cancelled", "failed") if case == "stop" else ("failed",))
                self.assertIsNone(message["turn"])
                self.assertEqual(self.transcript(), ["slow answer"])
                self.until(lambda: gone(self.calls()[-1]["pid"]))
            self.tearDown_job()

    def test_a_lost_acknowledgement_keeps_the_narrower_mode(self):
        self.start("-s", "danger-full-access", "--prompt", "first", "--wait")
        self.arm("claude-die-started")
        self.cli("continue", "sample", "second", "-s", "read-only", "-m", "sonnet", "--wait", code=1)
        self.cli("send", "sample", "third")
        self.cli("wait", "sample")
        turn = self.status()["turns"][-1]
        self.assertEqual((turn["sandbox"], turn["model"], turn["outcome"]), ("read-only", "sonnet", "completed"))
        self.assertNotIn("--dangerously-skip-permissions", self.calls()[-1]["argv"])

    def test_a_silent_claude_that_holds_a_message_is_killed(self):
        self.arm("claude-next-gate", "final")

        async def run():
            session = claude.Session()
            job = {"token_total": store.tokens(), "thread_id": None, "messages": [], "worktree": str(self.work),
                   "add_dirs": [], "label": "sample"}
            opts = {"model": "haiku", "effort": None, "sandbox": "read-only"}
            events = []
            async with session.connect(job):
                await session.open(job, opts)
                await session.start(job, "slow", opts, "A", lambda: None)
                while not any(e["type"] == "completed" for e in events):
                    events += session.translate(await asyncio.wait_for(session.events.get(), 20))
                await session.start(job, "never run", opts, "B", lambda: None)
                while not any(e["type"] == "closed" for e in events):
                    events += session.translate(await asyncio.wait_for(session.events.get(), 20))
            return events, session
        with unittest.mock.patch.dict(os.environ, self.env), unittest.mock.patch.object(claude, "IDLE_TIMEOUT", .5):
            events, session = asyncio.run(run())
        dropped, closed = events[-2:]
        self.assertEqual((dropped["clients"], dropped["state"], dropped["never_started"]), (["B"], "failed", False))
        self.assertIn("went silent", closed["error"])
        self.until(lambda: gone(self.calls()[-1]["pid"]))
        stored = (self.work / "claude-sessions" / f"{session.thread}.jsonl").read_text()
        self.assertEqual(len(stored.splitlines()), 1)

    def test_exit_does_not_wait_for_a_descendant_holding_claudes_output(self):
        self.start("--prompt", "spawn and hold")  # the descendant inherits Claude's stdout and stderr
        self.until((self.work / "descendant").exists)
        pid = int((self.work / "descendant").read_text())
        (self.work / "release").touch()
        began = time.monotonic()
        self.cli("wait", "sample")
        self.assertLess(time.monotonic() - began, 15)
        self.until(lambda: gone(pid), 5)
        self.assertEqual(self.status()["state"], "completed")

    def test_sandboxed_modes_drop_credentials_but_keep_claudes_login(self):
        self.env.update(GITHUB_TOKEN="x", AWS_SECRET_ACCESS_KEY="x", ANTHROPIC_API_KEY="x",
                        CLAUDE_CODE_OAUTH_TOKEN="x")
        self.start("--prompt", "first", "-s", "read-only", "--wait")
        self.cli("continue", "sample", "again", "-s", "danger-full-access", "--wait")
        names = {"GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}
        sandboxed, full = ([k for k in call["credentials"] if k in names] for call in self.calls())
        self.assertEqual(sandboxed, ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"])
        self.assertEqual(self.calls()[0]["git_config_global"], os.devnull)
        self.assertEqual(full, sorted(names))

    def test_stop_ends_descendants_in_new_sessions(self):
        self.start("--prompt", "spawn and hold")
        self.until((self.work / "descendant").exists)
        pid = int((self.work / "descendant").read_text())
        claude_pid = self.calls()[0]["pid"]
        self.assertFalse(gone(pid))
        self.cli("stop", "sample")
        self.until(lambda: gone(pid) and gone(claude_pid), 5)
        self.assertEqual(self.status()["state"], "stopped")

    def test_wrong_permission_mode_fails_the_job(self):
        (self.work / "claude-wrong-mode").touch()
        self.start("--prompt", "first", "-s", "read-only", "--wait", code=1)
        self.assertIn("permission mode default, not dontAsk", self.status()["error"])

    def test_invalid_options_are_refused_before_starting(self):
        self.assertIn("effort must be one of", self.start("--prompt", "x", "--effort", "huge", code=1))
        self.assertIn("Invalid Claude model", self.start("--prompt", "x", "-m", "bad model", code=1))
        self.assertFalse((self.jobs / "sample").exists())

    def test_list_shows_both_kinds(self):
        self.start("--prompt", "first", "--wait", label="claude-one")
        self.cli("start", "codex-one", "-C", str(self.work), "--prompt", "finish", "--wait", tool=CODEX_JOB)
        for tool in (CLAUDE_JOB, CODEX_JOB):
            rows = json.loads(self.cli("list", "--all", "--json", tool=tool))
            self.assertEqual({(r["label"], r["agent"]) for r in rows}, {("claude-one", "claude"), ("codex-one", "codex")})
        lines = self.cli("list", "--all").splitlines()
        self.assertEqual(lines[0].split()[:2], ["LABEL", "AGENT"])
        self.assertEqual({tuple(line.split()[:2]) for line in lines[1:]},
                         {("claude-one", "claude"), ("codex-one", "codex")})

    def test_doctor(self):
        output = self.cli("doctor")
        self.assertIn("Flags: all required flags present", output)
        self.assertIn("Jobs folder: private and writable", output)


class Permissions(unittest.TestCase):
    """The command line and settings each sandbox mode gives Claude Code."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo, self.extra = self.base / "repo", self.base / "extra"
        self.repo.mkdir()
        self.extra.mkdir()
        (self.repo / ".git").mkdir()

    def build(self, mode, add_dirs=None):
        job = {"label": "sample", "worktree": str(self.repo), "add_dirs": add_dirs or [str(self.extra)]}
        opts = {"model": "opus", "effort": "high", "sandbox": mode}
        argv = claude.command("/bin/claude", job, opts, "session-1", False)
        settings = json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv else None
        return argv, settings

    def common(self, argv, settings):
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--add-dir") + 1], str(self.extra))
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertNotIn("--dangerously-skip-permissions", argv)
        permissions, sandbox = settings["permissions"], settings["sandbox"]
        self.assertEqual(permissions["defaultMode"], "dontAsk")
        self.assertTrue(permissions["blockReadsOutsideWorkingDirectories"])
        self.assertTrue(permissions["blockWritesOutsideWorkingDirectories"])
        for tool in ("WebFetch", "WebSearch", f"Edit(/{self.repo}/.git)", f"Edit(/{self.repo}/.git/**)"):
            self.assertIn(tool, permissions["deny"])
        self.assertFalse({"Read", "Edit", "Write", "Bash"} & set(permissions.get("allow", [])))
        self.assertEqual((sandbox["enabled"], sandbox["failIfUnavailable"], sandbox["allowUnsandboxedCommands"],
                          sandbox["autoAllowBashIfSandboxed"]), (True, True, False, True))
        self.assertEqual(sandbox["network"]["allowedDomains"], [])
        self.assertIn(str(self.repo / ".git"), sandbox["filesystem"]["denyWrite"])
        for folder in (self.repo, self.extra):  # nested repositories' .git folders too
            self.assertIn(f"{folder}/**/.git", sandbox["filesystem"]["denyWrite"])
            self.assertIn(f"Edit(/{folder}/**/.git/**)", permissions["deny"])
        self.assertEqual(sandbox["filesystem"]["denyRead"], claude.git_config_files())
        return permissions, sandbox

    def test_read_only(self):
        argv, settings = self.build("read-only")
        permissions, sandbox = self.common(argv, settings)
        for tool in ("Edit", "Write", "NotebookEdit"):
            self.assertIn(tool, permissions["deny"])
        self.assertNotIn("allow", permissions)
        for folder in (self.repo, self.extra):
            self.assertIn(str(folder), sandbox["filesystem"]["denyWrite"])

    def test_workspace_write(self):
        argv, settings = self.build("workspace-write")
        permissions, sandbox = self.common(argv, settings)
        self.assertEqual(permissions["allow"], [f"Edit(/{self.repo}/**)", f"Edit(/{self.extra}/**)"])
        self.assertNotIn("Edit", permissions["deny"])
        self.assertNotIn(str(self.repo), sandbox["filesystem"]["denyWrite"])

    def test_danger_full_access(self):
        argv, settings = self.build("danger-full-access")
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertIsNone(settings)
        for flag in ("--permission-mode", "--setting-sources", "--strict-mcp-config"):
            self.assertNotIn(flag, argv)

    def test_linked_worktree_git_folders_stay_unwritable(self):
        common = self.base / "main/.git"
        gitdir = common / "worktrees/repo"
        gitdir.mkdir(parents=True)
        (gitdir / "commondir").write_text("../..\n")
        (self.repo / ".git").rmdir()
        (self.repo / ".git").write_text(f"gitdir: {gitdir}\n")
        _, settings = self.build("workspace-write")
        for path in (self.repo / ".git", gitdir, common):
            self.assertIn(str(path), settings["sandbox"]["filesystem"]["denyWrite"])
            self.assertIn(f"Edit(/{path}/**)", settings["permissions"]["deny"])

    def test_git_folders_named_by_nested_git_files_stay_unwritable(self):
        meta = self.repo / "meta/lib"  # made with git init --separate-git-dir, two levels below the job folder
        meta.mkdir(parents=True)
        (self.repo / "deep/lib").mkdir(parents=True)
        (self.repo / "deep/lib/.git").write_text("gitdir: ../../meta/lib\n")
        module = self.repo / ".git/modules/sub (old)"  # a submodule's: inside .git, which the .git rules cover
        module.mkdir(parents=True)
        (self.repo / "sub (old)").mkdir()
        (self.repo / "sub (old)/.git").write_text("gitdir: ../.git/modules/sub (old)\n")
        _, settings = self.build("workspace-write")
        deny, write = settings["permissions"]["deny"], settings["sandbox"]["filesystem"]["denyWrite"]
        self.assertIn(str(meta), write)
        self.assertIn(f"Edit(/{meta}/**)", deny)
        self.assertFalse(any("sub (old)" in rule for rule in deny + write))
        # The search stops after GIT_SCAN_LIMIT folders, shallowest first: here the job folder and deep/.
        with unittest.mock.patch.object(claude, "GIT_SCAN_LIMIT", 2):
            _, settings = self.build("workspace-write")
        self.assertNotIn(str(meta), settings["sandbox"]["filesystem"]["denyWrite"])
        (self.repo / "odd").mkdir()
        (self.repo / "odd/.git").write_text("gitdir: ../meta[1]\n")
        with self.assertRaisesRegex(claude.JobError, r"git folder paths without .*meta\[1\]"):
            self.build("workspace-write")

    def test_a_worktree_of_a_repository_with_pattern_characters_is_refused(self):
        common = self.base / "main (1)/.git"  # the job folder's main repository, in a copied folder
        gitdir = common / "worktrees/repo"
        gitdir.mkdir(parents=True)
        (gitdir / "commondir").write_text("../..\n")
        (self.repo / ".git").rmdir()
        (self.repo / ".git").write_text(f"gitdir: {gitdir}\n")
        for mode in ("read-only", "workspace-write"):
            with self.assertRaisesRegex(claude.JobError, r"git folder paths without .*main \(1\)"):
                self.build(mode)

    def test_git_files_are_read_as_git_reads_them(self):
        # Only the line end is cut, so a name may end in a space. The same for commondir.
        gitdir, common = self.base / "wt ", self.base / "main "
        gitdir.mkdir()
        common.mkdir()
        (gitdir / "commondir").write_text(f"{common}\r\n")
        (self.repo / ".git").rmdir()
        (self.repo / ".git").write_text("gitdir: ../wt \r\n")
        self.assertEqual(claude.git_paths(self.repo), [str(self.repo / ".git"), str(gitdir), str(common)])
        _, settings = self.build("workspace-write")
        for path in (gitdir, common):
            self.assertIn(str(path), settings["sandbox"]["filesystem"]["denyWrite"])
            self.assertIn(f"Edit(/{path}/**)", settings["permissions"]["deny"])
        for text in ("gitdir:../wt \n", "gitdir: \n"):  # git reads neither as naming a folder
            (self.repo / ".git").write_text(text)
            self.assertEqual(claude.git_paths(self.repo), [str(self.repo / ".git")])

    def test_a_nested_git_file_is_found_in_any_case(self):
        meta = self.repo / "meta/lib"
        meta.mkdir(parents=True)
        (self.repo / "deep/lib").mkdir(parents=True)
        (self.repo / "deep/lib/.GIT").write_text("gitdir: ../../meta/lib\n")
        self.assertEqual(claude.nested_repositories(str(self.repo)), [self.repo / "deep/lib"])
        if (self.repo / "deep/lib/.git").exists():  # a case-insensitive volume, as macOS's are: git reads the .GIT
            _, settings = self.build("workspace-write")
            self.assertIn(str(meta), settings["sandbox"]["filesystem"]["denyWrite"])
            self.assertIn(f"Edit(/{meta}/**)", settings["permissions"]["deny"])

    def test_sandboxed_modes_keep_only_claudes_login_credentials(self):
        env = {"GITHUB_TOKEN": "x", "OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "x", "AWS_SECRET_ACCESS_KEY": "x",
               "CLAUDE_CODE_OAUTH_TOKEN": "x", "SSH_AUTH_SOCK": "x", "PATH": "/bin", "CLAUDE_BIN": "/bin/claude"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            sandboxed = claude.process_environment("workspace-write")
            full = claude.process_environment("danger-full-access")
            os.environ["CLAUDE_CODE_USE_BEDROCK"] = "1"
            bedrock = claude.process_environment("read-only")
        self.assertEqual(sorted(sandboxed), ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GIT_CONFIG_GLOBAL", "PATH"])
        self.assertEqual(sorted(full), sorted(set(env) - {"CLAUDE_BIN"}))
        self.assertIn("AWS_SECRET_ACCESS_KEY", bedrock)  # Bedrock's own login
        for value, on in (("0", False), ("false", False), ("off", False), ("no", False), ("", False), ("2", False),
                          ("TRUE", True), ("yes", True), ("on", True), (" 1 ", True)):
            flags = {"CLAUDE_CODE_USE_BEDROCK": value, "CLAUDE_CODE_USE_VERTEX": value}
            self.assertEqual(claude.login_names(dict(flags, AWS_PROFILE="x", GOOGLE_CLOUD_PROJECT="x")) >= {
                "AWS_PROFILE", "GOOGLE_CLOUD_PROJECT"}, on, value)

    def test_pattern_characters_in_folders_are_refused(self):
        with self.assertRaisesRegex(claude.JobError, "without"):
            self.build("workspace-write", [str(self.base / "a[1]")])

    def test_a_git_configuration_path_with_pattern_characters_is_refused(self):
        # denyRead names it, and a pattern there would not match the real file.
        with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.base / "config (1)")}):
            for mode in ("read-only", "workspace-write"):
                with self.subTest(mode), self.assertRaisesRegex(claude.JobError, r"git configuration path .*config \(1\)"):
                    self.build(mode)
            _, settings = self.build("danger-full-access")  # no rules, so nothing to refuse
            self.assertIsNone(settings)


if __name__ == "__main__":
    unittest.main()
