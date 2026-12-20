"""Exercise the installed CLI shape and detached workers without a Codex account."""
import concurrent.futures
import ctypes
import datetime as dt
import hashlib
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, str(ROOT / "scripts/codex-job")]
sys.path.insert(0, str(ROOT / "scripts"))
from aresx import processes


class Jobs(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.jobs = self.work / ("long-state-path-" * 6) / "jobs"
        self.job = self.jobs / "sample"
        self.home = self.work / "home"
        self.home.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"),
                        ARESX_JOBS_DIR=str(self.jobs), ARESX_LEAD="example", CODEX_JOB_MODEL="luna",
                        FAKE_CODEX=str(self.work),
                        CODEX_BIN=str(ROOT / "tests/fake-codex.py"), CLAUDE_CODE_SESSION_ID="session-1",
                        CLAUDE_CONFIG_DIR=str(self.home / ".claude"), CLAUDE_CODE_BRIDGE_SESSION_ID="bridge_123",
                        CLAUDE_PID="123", CLAUDECODE="1", CLAUDE_AGENT_SDK_SESSION_ID="another")
        self.addCleanup(self.finish)

    def cli(self, *args, code=0, stdin=None):
        p = subprocess.run(CLI + list(args), capture_output=True, text=True, input=stdin,
                           env=self.env, cwd=self.work, timeout=20)
        self.assertEqual(p.returncode, code, (args, p.stdout, p.stderr))
        return p.stdout if code == 0 else p.stdout + p.stderr

    def start(self, *args, label="sample", **kwargs):
        return self.cli("start", label, "-C", str(self.work), "-m", "luna", *args, **kwargs)

    def status(self):
        return json.loads(self.cli("status", "sample", "--json"))

    def calls(self):
        file = self.work / "calls"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def finish(self):
        for path in self.jobs.glob("*/job.json"):
            if json.loads(path.read_bytes())["state"] in ("running", "starting", "finishing"):
                self.cli("stop", path.parent.name)
        # Positive allowlist over the actual wire, including usage, fallback and doctor.
        permitted = {"initialize", "initialized", "config/read", "model/list", "thread/start",
                     "thread/resume", "turn/start", "turn/steer", "turn/interrupt", "account/rateLimits/read"}
        for file in (self.work / "calls", self.work / "inner/calls"):
            if file.exists():
                self.assertFalse({json.loads(line)["method"] for line in file.read_text().splitlines()} - permitted)

    def test_start_and_continue_accept_after_five_seconds(self):
        (self.work / "thread-open-delay").write_text("5.25")
        self.assertIn("Started turn 1", self.start("--prompt", "finish initial"))
        self.cli("wait", "sample")
        thread = self.status()["thread_id"]
        self.assertIn("Started turn 2", self.cli("continue", "sample", "finish resumed"))
        self.cli("wait", "sample")
        self.assertEqual(self.status()["thread_id"], thread)

    def test_start_reports_pending_when_ack_budget_expires(self):
        (self.work / "thread-open-delay").write_text("withhold")
        args = ["start", "sample", "-C", str(self.work), "-m", "luna", "--prompt", "finish"]
        with self.instrument("cli.STARTUP_ACK_TIMEOUT = .25", args) as proc:
            _, err = proc.communicate(timeout=8)
            self.assertEqual(proc.returncode, 1, err)
            self.assertIn(b"sample: request 1 is still pending. Check status.", err)
        job = self.status()
        self.assertEqual(job["state"], "starting")
        self.assertEqual(job["requests"][0]["state"], "queued")

    def test_logs_escape_controls_and_shorten_only_plain_output(self):
        self.start("--prompt", "finish", "--wait")
        controls = "café\x1b[2J\r\n\x07\x9b31m\u202e"
        rows = [dict(time="now", type="command", command="echo " + controls, output=output, exit_code=0)
                for output in (controls, "head" + "x" * 5000, ["head" + "x" * 5000, "tail" * 1000])]
        with (self.job / "events.jsonl").open("a") as log:
            for row in rows:
                print(json.dumps(row), file=log)
        plain = self.cli("logs", "sample", "--tail", "3", "--follow")
        self.assertEqual(len(plain.splitlines()), 3)
        self.assertTrue(all(c.isprintable() or c == "\n" for c in plain))
        self.assertIn("café", plain)
        for line in plain.splitlines()[1:]:
            self.assertIn("head", line)
            self.assertIn("truncated", line)
            self.assertLess(len(line), 500)
        raw = self.cli("logs", "sample", "--tail", "3", "--json")
        self.assertTrue(all(c.isprintable() or c == "\n" for c in raw))
        self.assertEqual([json.loads(line) for line in raw.splitlines()], rows)

    def test_report_and_status_escape_controls_without_losing_json_values(self):
        message = "finish café\n\tanswer\x1b[2J\x07\x9b31m\x7f\rnext"
        self.start("--prompt", message, "--wait")
        with self.subTest(view="plain report"):
            self.assertEqual(self.cli("report", "sample"),
                             "finish café\n\tanswer" + r"\x1b[2J\x07\x9b31m\x7f\rnext" + "\n")
        for args in (("status", "sample"), ("status", "sample", "--json"), ("report", "sample", "--json")):
            with self.subTest(view=args):
                raw = self.cli(*args)
                self.assertTrue(all(c.isprintable() or c == "\n" for c in raw))
                data = json.loads(raw)
                if args[0] == "report":
                    self.assertEqual(data["text"], message + "\n")
                else:
                    self.assertEqual(data["messages"][0]["text"], message)

    def test_readme_explains_review_log_retention_and_pruning(self):
        readme = " ".join((ROOT / "README.md").read_text().split())
        for phrase in ("job store", "review folder", "84 days", "codex-job prune --dry-run", "`codex-job prune`"):
            self.assertIn(phrase, readme.partition("## Settings and limits")[2].partition("## Known limits")[0])

    def test_job_launchers_explain_windows_support(self):
        for name in ("codex-job", "claude-job"):
            with self.subTest(name=name):
                result = subprocess.run([sys.executable, "-c",
                                         "import runpy, sys; sys.platform = 'win32'; runpy.run_path(sys.argv[1])",
                                         str(ROOT / "scripts" / name)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                expected = f"{name} supports macOS and Linux. On Windows, run it inside WSL2."
                self.assertEqual(result.stderr.strip(), expected)
                help_text = subprocess.check_output([sys.executable, str(ROOT / "scripts" / name), "--help"],
                                                    text=True, env=self.env)
                self.assertIn("On Windows, run it inside WSL2.", " ".join(help_text.split()))

    def test_start_brief_steer_queue_wait_and_accounting(self):
        file = self.work / "brief"
        raw = "Review the café.\r\n".encode()
        file.write_bytes(raw)
        self.start("--brief", str(file), "--add-dir", str(self.home), "-c", "features.foo=false")
        self.assertEqual((self.job / "brief.md").read_bytes(), raw)
        job = self.status()
        self.assertEqual(job["brief"]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(job["brief"]["original"], str(file.resolve()))
        self.assertEqual(job["worktree"], str(self.work.resolve()))
        self.assertEqual(job["lead"], "example")
        self.assertFalse(any(k.startswith("CLAUDE") for k in json.loads((self.work / "env").read_text())))
        start = next(row for row in self.calls() if row["method"] == "turn/start")
        self.assertEqual(start["params"]["sandboxPolicy"]["writableRoots"], [str(self.home.resolve())])
        self.assertIn("features.foo=false", start["argv"])
        self.assertEqual(self.status()["turns"][0]["effort"], "low")
        self.assertEqual(json.loads(self.cli("wait", "sample", "--timeout", "0", "--json", code=3))["exit_code"], 3)
        from aresx import store
        with store.edit(self.job) as record:
            record["last_activity"] = "2020-01-01T00:00:00Z"
        self.assertTrue(json.loads(self.cli("list", "--running", "--json"))[0]["quiet"])
        self.cli("prune")
        self.assertTrue(self.job.exists())
        self.assertEqual(json.loads(self.cli("list", "--lead", "other", "--json")), [])
        self.cli("send", "sample", "additional detail")
        file.write_text("finish queued")
        self.cli("send", "sample", "--after", "--file", str(file))
        self.assertEqual(self.status()["messages"][-1]["state"], "queued")
        self.cli("send", "sample", "finish steered")
        result = json.loads(self.cli("wait", "sample", "--json"))
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(Path(result["report"]).read_text(), "finish queued\n")
        self.assertEqual(self.cli("report", "sample", "--turn", "1"), "finish steered\n")
        self.assertEqual(json.loads(self.cli("report", "sample", "--json"))["turn"], 2)
        job = self.status()
        self.assertIsNone(job["owner"])
        self.assertTrue(all(m["state"] == "accepted" for m in job["messages"]))
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 1, 2, 1])
        self.assertTrue(all(t["ended"] and t["tokens"]["input"] == 15 for t in job["turns"]))
        self.assertIsNotNone(job["session_file"])
        logs = self.cli("logs", "sample", "--follow", "--json")
        events = [json.loads(l) for l in logs.splitlines()]
        self.assertNotIn("SECRET_DELTA", logs)
        self.assertEqual([e["exit_code"] for e in events if e["type"] == "command"], [0, 0])
        self.assertTrue(any(e.get("paths") == ["sample.txt"] for e in events))
        self.assertEqual(len(self.cli("logs", "sample", "--tail", "2").splitlines()), 2)
        for by, key in (("job", job["id"]), ("lead", "example"), ("model", "luna")):
            data = json.loads(self.cli("usage", "--since", "7d", "--by", by, "--json"))
            expected = dict(input=30, output=14, cached=8, reasoning=4, turns=2)
            if by == "job":
                expected["label"] = "sample"
            self.assertEqual(data["groups"][key], expected)
            self.assertEqual(data["limits"]["weekly"]["used_percent"], 43)
        for path in [self.jobs, *self.jobs.rglob("*")]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)

    def test_redirect_interrupt_continue_and_failed_wait(self):
        self.start("-", stdin="first")
        thread = self.status()["thread_id"]
        (self.work / "startup-race").touch()
        self.cli("redirect", "sample", "hold for interrupt")
        for _ in range(40):
            if len(self.status()["turns"]) == 2:
                break
            time.sleep(.05)
        self.assertEqual(self.status()["turns"][0]["outcome"], "interrupted")
        self.cli("interrupt", "sample")
        self.cli("wait", "sample", code=2)
        self.cli("continue", "sample", "fail", "-m", "gpt-6-luna", "-s", "read-only", "--effort",
                 "high", "--wait", code=1)
        self.assertEqual(self.status()["thread_id"], thread)
        turn = self.status()["turns"][-1]
        self.assertEqual((turn["error"], turn["model"], turn["sandbox"], turn["effort"]),
                         ("fixture failure", "gpt-6-luna", "read-only", "high"))
        self.cli("wait", "sample", code=1)
        self.cli("send", "sample", "finish after idle")
        self.cli("wait", "sample")
        self.assertEqual(self.status()["thread_id"], thread)
        turn = self.status()["turns"][-1]  # the latest continue's settings, not the job's defaults
        self.assertEqual((turn["model"], turn["sandbox"], turn["effort"]), ("gpt-6-luna", "read-only", "high"))

    def test_stop_tree_and_reopen(self):
        unrelated = subprocess.Popen(["/bin/sleep", "120"], cwd=self.work, start_new_session=True)
        self.addCleanup(unrelated.wait, 3)
        self.addCleanup(unrelated.kill)
        self.start("--prompt", "sleepers")
        ids = [int((self.work / name).read_text()) for name in ("setsid.pid", "orphan.pid")]
        owner = self.status()["owner"]
        self.assertTrue(all(processes.info(pid) for pid in ids))
        self.cli("send", "sample", "--after", "must be dropped")
        self.cli("stop", "sample")
        self.cli("wait", "sample", code=2)
        self.assertTrue(all(processes.info(pid) is None for pid in ids))
        self.assertIsNone(unrelated.poll())
        for _ in range(40):
            if not processes.alive(owner):
                break
            time.sleep(.05)
        self.assertFalse(processes.alive(owner))
        message = self.status()["messages"][-1]
        self.assertEqual(message["state"], "failed")
        self.assertIn("Stopped", message["reason"])
        self.cli("send", "sample", "no", code=1)
        self.cli("continue", "sample", "finish reopened", "--wait")

    def test_stop_unresponsive_supervisor(self):
        self.start("--prompt", "sleepers")
        owner = self.status()["owner"]
        # Freeze it between mailbox operations and check the lead can take over.
        from aresx import store
        with store.lock(self.job):
            os.kill(owner["pid"], signal.SIGSTOP)
        self.cli("stop", "sample")
        self.cli("wait", "sample", code=2)
        self.assertFalse(processes.alive(owner))
        for file in ("orphan.pid", "setsid.pid"):
            self.assertIsNone(processes.info(int((self.work / file).read_text())))

    def test_crashed_supervisor(self):
        self.start("--prompt", "sleepers")
        children = [int((self.work / name).read_text()) for name in ("setsid.pid", "orphan.pid")]
        self.cli("send", "sample", "--after", "next")
        os.kill(self.status()["owner"]["pid"], signal.SIGKILL)
        self.cli("wait", "sample", "--timeout", "4", code=1)
        job = self.status()
        self.assertEqual(job["state"], "failed")
        self.assertIn("Supervisor", job["error"])
        self.assertTrue(all(processes.info(pid) is None for pid in children))
        self.assertEqual(job["turns"][-1]["outcome"], "failed")
        self.assertEqual(job["messages"][-1]["state"], "failed")
        self.assertEqual(len((self.jobs / "ledger.jsonl").read_text().splitlines()), 1)

    def test_arguments_profile_and_duplicate(self):
        for label in ("-bad", "../job", "a" * 61, "Upper"):
            self.assertNotEqual(subprocess.run(CLI + ["status", label], env=self.env,
                                                capture_output=True).returncode, 0)
        for flags in (["--approval-policy", "on-request"], ["-c", 'approval_policy="on-request"']):
            self.assertIn("only approval policy never", self.start("--prompt", "x", *flags, code=1))
        self.assertIn("Available models: gpt-6-luna, gpt-6.2-sol, luna", self.cli("start", "invalid", "-C", ".",
                            "-m", "unknown", "--prompt", "x", code=1))
        self.assertIn("Lead names", self.start("--lead", "../bad", "--prompt", "finish", code=1))
        home = Path(self.env["CODEX_HOME"])
        home.mkdir(exist_ok=True)
        (home / "review.config.toml").write_text('model_reasoning_effort="high"\n')
        self.start("--lead", "explicit", "--prompt", "finish first", "-p", "review", "--wait")
        self.assertEqual(self.status()["turns"][0]["effort"], "high")
        self.assertIn("continue", self.start("--lead", "explicit", "--prompt", "finish", code=1))
        self.assertEqual(len(json.loads(self.cli("list", "--all", "--json"))), 2)

    def turn_starts(self):
        return [row["params"] for row in self.calls() if row["method"] == "turn/start"]

    def test_follow_ups_keep_the_settings_of_the_latest_continue(self):
        self.start("-s", "danger-full-access", "--prompt", "finish one", "--wait")
        self.cli("continue", "sample", "hold", "-s", "read-only", "-m", "gpt-6.2-sol")
        self.until(lambda: self.status()["state"] == "running")
        self.cli("send", "sample", "--after", "finish two")
        self.cli("redirect", "sample", "finish three")
        self.cli("wait", "sample")
        self.cli("continue", "sample", "finish four", "--wait")
        starts = self.turn_starts()
        self.assertEqual([p["sandboxPolicy"]["type"] for p in starts], ["dangerFullAccess"] + ["readOnly"] * 4)
        self.assertEqual([p["model"] for p in starts], ["luna"] + ["gpt-6.2-sol"] * 4)
        self.assertEqual([p["input"][0]["text"] for p in starts],
                         ["finish one", "hold", "finish three", "finish two", "finish four"])

    def test_a_permission_profile_replaces_the_sandbox_modes(self):
        profile = ["-c", 'default_permissions="review"', "-c", 'permissions.review.filesystem={":minimal"="read"}']
        self.assertIn("Use either -s or -c default_permissions",
                      self.start("-s", "read-only", *profile, "--prompt", "finish", code=1))
        self.assertIn("valid profile name", self.start("-c", 'default_permissions="a b"', "--prompt", "x", code=1))
        self.start(*profile, "--prompt", "finish", "--wait")
        self.cli("continue", "sample", "finish again", "--wait")
        opens = [row["params"] for row in self.calls() if row["method"] in ("thread/start", "thread/resume")]
        self.assertEqual(len(opens), 2)
        self.assertFalse(any("sandbox" in p for p in opens))  # either would turn the profile off
        self.assertFalse(any("sandboxPolicy" in p for p in self.turn_starts()))
        self.assertEqual([t["sandbox"] for t in self.status()["turns"]], ["profile:review"] * 2)
        self.cli("continue", "sample", "finish", "-s", "read-only", "--wait")  # the mode takes over from the profile
        turns = len(self.turn_starts())
        for active, label in (("", "sample"), ("other", "another")):  # on resume and on start
            (self.work / "active-profile").write_text(active)
            if label == "sample":
                record = self.job / "job.json"
                job = json.loads(record.read_text())
                job["current"]["sandbox"] = "profile:review"
                record.write_text(json.dumps(job))
                error = self.cli("continue", "sample", "finish", "--wait", code=1)
            else:
                error = self.start(*profile, "--prompt", "finish", "--wait", label=label, code=1)
            self.assertIn(f"did not activate the permission profile review (active: {active or 'none'})", error)
        self.assertEqual(len(self.turn_starts()), turns)  # no turn ran without the profile

    def test_a_refused_mode_change_reopens_the_thread_under_the_profile(self):
        profile = ["-c", 'default_permissions="review"', "-c", 'permissions.review.filesystem={":minimal"="read"}']
        self.start(*profile, "--prompt", "finish first", "--wait")
        # The resume waits, so the follow-up is queued before Codex refuses the continue's turn.
        (self.work / "thread-open-delay").write_text("2")
        continuing = subprocess.Popen(CLI + ["continue", "sample", "reject start", "-s", "danger-full-access"],
                                      env=self.env, cwd=self.work, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(continuing.kill)
        self.until(lambda: len(self.status()["requests"]) == 2)
        self.cli("send", "sample", "--after", "finish follow-up")
        _, err = continuing.communicate(timeout=20)
        self.assertEqual(continuing.returncode, 1, err)
        self.assertIn("fixture refused the turn", err)
        self.cli("wait", "sample")
        calls = [row for row in self.calls() if row["method"] in ("thread/resume", "turn/start")]
        self.assertEqual([(row["method"], "sandbox" in row["params"], (row["params"].get("input") or [{}])[0].get("text"))
                          for row in calls],
                         [("turn/start", False, "finish first"),
                          ("thread/resume", True, None), ("turn/start", False, "reject start"),
                          ("thread/resume", False, None), ("turn/start", False, "finish follow-up")])
        refused, reopened, follow_up = calls[2], calls[3], calls[4]
        self.assertEqual(refused["params"]["sandboxPolicy"]["type"], "dangerFullAccess")
        # The follow-up runs on a fresh app-server whose resume kept the profile, not on the refused thread state.
        self.assertNotEqual(reopened["pid"], refused["pid"])
        self.assertEqual(follow_up["pid"], reopened["pid"])
        self.assertNotIn("sandboxPolicy", follow_up["params"])
        job = self.status()
        self.assertEqual([t["sandbox"] for t in job["turns"]], ["profile:review"] * 2)
        self.assertEqual(job["current"]["sandbox"], "profile:review")
        self.assertEqual([m["state"] for m in job["messages"]], ["accepted", "failed", "accepted"])

    def test_another_mode_keeps_the_configured_workspace_write_settings(self):
        (self.work / "effective-sandbox").write_text(json.dumps({"type": "readOnly"}))
        (self.work / "merged-config").write_text(json.dumps({"sandbox_workspace_write": {
            "writable_roots": ["/configured"], "network_access": True, "exclude_slash_tmp": True}}))
        self.start("-s", "read-only", "--add-dir", str(self.home), "--prompt", "finish", "--wait")
        # The thread reports another mode than the turn asks for, as when it keeps the mode it was opened with.
        self.cli("continue", "sample", "finish write", "-s", "workspace-write", "--wait")
        policy = self.turn_starts()[-1]["sandboxPolicy"]
        self.assertEqual(policy, {"type": "workspaceWrite", "writableRoots": ["/configured", str(self.home.resolve())],
                                  "networkAccess": True, "excludeTmpdirEnvVar": False, "excludeSlashTmp": True})

    def test_a_run_stops_itself_at_its_time_limit(self):
        self.assertIn("positive number", self.start("--time-limit", "0", "--prompt", "hold", code=1))
        self.start("--time-limit", "1", "--prompt", "hold")
        began = time.monotonic()
        result = json.loads(self.cli("wait", "sample", "--json", code=2))
        self.assertLess(time.monotonic() - began, 8)
        self.assertEqual((result["state"], result["error"]), ("stopped", "Stopped at its time limit"))
        self.cli("continue", "sample", "finish", "--wait")  # the next run has no limit
        self.assertEqual(self.status()["state"], "completed")

    def test_start_and_list_without_session_names_or_model_flags(self):
        self.cli("start", "configured", "-C", ".", "--prompt", "finish", "--wait")
        [configured] = json.loads(self.cli("list", "--json"))
        self.assertEqual((configured["lead"], configured["model"]), ("example", "luna"))
        for key in ("ARESX_LEAD", "CODEX_JOB_MODEL", "CLAUDE_CODE_SESSION_ID"):
            self.env.pop(key)
        self.cli("start", "default", "-C", ".", "--prompt", "finish", "--wait")
        [default] = json.loads(self.cli("list", "--json"))
        self.assertEqual((default["lead"], default["model"]), ("local", "gpt-6.2-sol"))

    def test_prune_and_limits_fallback(self):
        self.start("--prompt", "finish", "--wait")
        file = self.job / "job.json"
        job = self.status()
        # Simulate a crash on either side of the append/checkpoint boundary.
        job["turns"][0]["posted"] = False
        file.write_text(json.dumps(job))
        ledger = self.jobs / "ledger.jsonl"
        self.assertEqual(len(self.status()["turns"]), 1)
        self.assertEqual(len(ledger.read_text().splitlines()), 1)
        file.write_text(json.dumps(job))
        ledger.write_text("")
        self.assertEqual(json.loads(self.cli("usage", "--json"))["groups"][job["id"]]["turns"], 1)
        job = self.status()
        job["last_activity"] = "2020-01-01T00:00:00Z"
        file.write_text(json.dumps(job))
        file = self.jobs / "ledger.jsonl"
        row = json.loads(file.read_text())
        with file.open("a") as log:
            print(json.dumps(dict(row, time="2020-01-01T00:00:00Z")), file=log)
        sessions = self.home / ".codex/sessions"
        sessions.mkdir(parents=True)
        rollout = sessions / "rollout.jsonl"
        when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=4)
        rollout.write_text(json.dumps({"timestamp": when.isoformat(), "payload": {"rate_limits": {
            "primary": {"used_percent": 87, "window_minutes": 300, "resets_at": 123}}}}) + "\n")
        (self.work / "no-limits").touch()
        limits = json.loads(self.cli("usage", "--json"))["limits"]
        self.assertEqual(limits["source"], "session")
        self.assertGreaterEqual(limits["age_seconds"], 4 * 3600)
        self.assertEqual(limits["five_hour"], dict(used_percent=87, resets_at=123))
        self.assertIn("sample", self.cli("prune", "--dry-run"))
        self.assertTrue(self.job.exists())
        self.assertEqual(len(file.read_text().splitlines()), 2)
        self.cli("prune")
        self.assertFalse(self.job.exists())
        self.assertEqual(len(file.read_text().splitlines()), 1)
        self.assertTrue(rollout.exists())
        self.start("--prompt", "finish", "--wait")

    def test_concurrent_mail_and_duplicate_starts(self):
        def start():
            return subprocess.run(CLI + ["start", "sample", "-C", str(self.work), "-m", "luna",
                                         "--prompt", "first"], capture_output=True, env=self.env).returncode
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            self.assertEqual(sorted(pool.map(lambda _: start(), range(2))), [0, 1])
            list(pool.map(lambda n: self.cli("send", "sample", "--after", "finish " + str(n)), range(6)))
        self.cli("send", "sample", "finish initial")
        self.cli("wait", "sample", "--timeout", "10")
        self.assertEqual(len(self.status()["turns"]), 7)
        self.assertEqual(len((self.jobs / "ledger.jsonl").read_text().splitlines()), 7)

    def test_wait_stays_with_its_run_and_reused_pid_is_ignored(self):
        self.start("--prompt", "finish first", "--wait")
        self.cli("continue", "sample", "hold open")
        from aresx.cli import wait_for
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(wait_for(self.job, 0, True, run=1), 0)
        self.assertEqual(json.loads(output.getvalue())["state"], "completed")
        child = subprocess.Popen(["/bin/sleep", "30"])
        try:
            processes.checked_kill(child.pid, processes.info(child.pid)[1] - 1)
            self.assertIsNone(child.poll())
        finally:
            child.kill()
            child.wait()

    @unittest.skipUnless(processes.MAC, "Darwin process identity")
    def test_owner_requires_matching_coalition(self):
        pid = os.getpid()
        owner = dict(pid=pid, start=processes.info(pid)[1], boot=processes.boot(),
                     coalition=processes.coalition(pid) + 1)
        self.assertFalse(processes.alive(owner))
        with mock.patch.object(processes.LIB, "proc_signal_with_audittoken") as send:
            processes.checked_kill(pid, owner["start"], owner["coalition"])
            send.assert_not_called()

    def test_crash_sweeps_without_readers(self):
        self.start("--prompt", "sleepers")
        owner = self.status()["owner"]
        pids = [int((self.work / n).read_text()) for n in ("orphan.pid", "setsid.pid")]
        os.kill(owner["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 4
        while any(processes.info(p) for p in pids) and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(any(processes.info(p) for p in pids))

    @unittest.skipUnless(processes.MAC, "Darwin coalition sweep")
    def test_empty_enumeration_does_not_certify_cleanup(self):
        child = subprocess.Popen(["/bin/sleep", "6"])
        try:
            owner = dict(pid=os.getpid(), start=processes.info(os.getpid())[1],
                         boot=processes.boot(), coalition=processes.coalition(os.getpid()))
            found = {str(child.pid): processes.info(child.pid)[1]}
            with mock.patch.object(processes, "members", side_effect=[{}, found, {}]), \
                 mock.patch.object(processes, "coalition_count", side_effect=[1, 1, 0]):
                self.assertTrue(processes.sweep_coalition(owner, time.monotonic() + 1))
            child.wait(timeout=1)
            self.assertEqual(child.returncode, -signal.SIGKILL)
        finally:
            child.kill()
            child.wait()

    def test_exit_with_inherited_output_pipe(self):
        self.start("--prompt", "hold")
        self.cli("send", "sample", "exit retaining stdout")
        p = subprocess.run(CLI + ["wait", "sample", "--json"], env=self.env, capture_output=True, timeout=5)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(json.loads(p.stdout)["state"], "failed")
        self.assertIsNone(processes.info(int((self.work / "pipe.pid").read_text())))

    def test_stop_with_another_lock_holder(self):
        import fcntl
        self.start("--prompt", "hold")
        self.start("--prompt", "hold", label="other")
        # Hold another job lock and the shared ledger lock throughout.
        other = os.open(self.jobs / "other", os.O_RDONLY)
        ledger = os.open(self.jobs, os.O_RDONLY)
        try:
            fcntl.flock(other, fcntl.LOCK_EX)
            fcntl.flock(ledger, fcntl.LOCK_EX)
            self.cli("stop", "sample")
            self.cli("wait", "sample", code=2)
        finally:
            os.close(ledger)
            os.close(other)
        self.cli("wait", "sample", code=2)
        self.assertEqual(self.status()["turns"][-1]["outcome"], "stopped")

    def test_stop_with_completion_before_interrupt_reply(self):
        (self.work / "interrupt-before-reply").touch()
        self.start("--prompt", "hold")
        self.cli("stop", "sample")
        job = self.status()
        self.assertEqual((job["state"], job["turns"][-1]["outcome"]), ("stopped", "stopped"))
        events = [json.loads(line)["type"] for line in self.cli("logs", "sample", "--json").splitlines()]
        # The second update follows the completion on the wire and reaches the worker before finalization.
        self.assertEqual([kind for kind in events if kind in ("rate_limits", "turn_ended")],
                         ["rate_limits", "rate_limits", "turn_ended"])

    def test_symlinked_label_and_metadata(self):
        self.start("--prompt", "hold")
        alias = self.jobs / "alias"
        alias.symlink_to(self.job, target_is_directory=True)
        try:
            for args in (["status", "alias"], ["send", "alias", "bad"], ["stop", "alias"]):
                self.cli(*args, code=1)
            self.assertEqual(self.status()["state"], "running")
        finally:
            alias.unlink()
        self.cli("send", "sample", "finish")
        self.cli("wait", "sample")
        for name, command in (("job.json", "status"), ("report-1.md", "report"), ("events.jsonl", "logs")):
            file = self.job / name
            other = self.work / name
            file.rename(other)
            file.symlink_to(other)
            try:
                self.cli(command, "sample", code=1)
            finally:
                file.unlink()
                other.rename(file)
        ledger = self.jobs / "ledger.jsonl"
        ledger.unlink()
        target = self.work / "outside"
        target.touch()
        ledger.symlink_to(target)
        record = self.status()
        record["turns"][0]["posted"] = False
        (self.job / "job.json").write_text(json.dumps(record))
        self.cli("status", "sample", code=1)
        self.assertEqual(target.read_bytes(), b"")

    def test_send_across_completion(self):
        self.start("--prompt", "hold")
        self.cli("send", "sample", "finish across boundary")
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 2])
        self.assertEqual([r["method"] for r in self.calls()].count("turn/steer"), 1)

    def test_late_interrupt_preserves_outcome(self):
        self.start("--prompt", "hold")
        (self.work / "late-interrupt").touch()
        self.cli("interrupt", "sample", code=1)
        self.cli("wait", "sample")
        self.assertEqual(self.status()["turns"][0]["outcome"], "completed")

    def test_unknown_delivery(self):
        for mode in ("start", "steer", "timeout"):
            label = "lost-" + mode
            if mode == "start":
                self.start("--prompt", "lost start ack", label=label, code=1)
            else:
                self.start("--prompt", "hold", label=label)
                self.cli("send", label, "timed out steer" if mode == "timeout" else "lost steer ack", code=1)
            job = json.loads(self.cli("status", label, "--json"))
            message = job["messages"][-1]
            self.assertIn("delivery unknown", message["reason"].lower())
            self.assertTrue(message["dispatched_at"])
            self.cli("continue", label, "finish explicit follow-up", "--wait")
            job = json.loads(self.cli("status", label, "--json"))
            confirmed = job["messages"][message["number"] - 1]
            if mode == "timeout":
                self.assertIn("delivery unknown", confirmed["reason"].lower())
            else:
                self.assertEqual(confirmed["state"], "accepted")
                self.assertTrue(confirmed["turn_id"])
            dispatched = [r for r in self.calls() if r["params"] and
                          r["params"].get("clientUserMessageId") == message["client_id"]]
            self.assertEqual(len(dispatched), 1)

    def test_all_claude_keys_scrubbed(self):
        self.env.update(CLAUDE="lead", CLAUDESESSION_ID="private")
        self.cli("doctor")
        self.start("--prompt", "finish", "--wait")
        environments = (self.work / "doctor-env").read_text().splitlines() + [(self.work / "env").read_text()]
        self.assertEqual(len(environments), 3)
        for raw in environments:
            self.assertFalse([key for key in json.loads(raw) if key.startswith("CLAUDE")])

    def test_failed_resume_has_no_report(self):
        self.start("--prompt", "finish", "--wait")
        result = self.cli("continue", "sample", "-m", "missing", "--wait", code=1)
        self.assertNotIn("report-1.md", result)
        self.assertIsNone(json.loads(self.cli("wait", "sample", "--json", code=1))["report"])

    def test_limits_only_leaves_the_job_store_alone(self):
        self.start("--prompt", "finish", "--wait")
        from aresx import store
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}), store.lock(store.root()):
            # The store's lock is held: a full usage read waits for it, a limits-only read does not.
            data = json.loads(self.cli("usage", "--json", "--limits-only"))
            self.assertIn("Limits from app-server", self.cli("usage", "--limits-only"))
        self.assertEqual(set(data), {"version", "limits"})
        self.assertEqual(data["limits"]["five_hour"], dict(used_percent=21, resets_at=23456))
        self.assertEqual(data["limits"]["weekly"], dict(used_percent=43, resets_at=34567))
        self.assertEqual(data["limits"]["source"], "app-server")
        self.assertIn("groups", json.loads(self.cli("usage", "--json")))

    def test_overview_for_displays(self):
        self.start("--prompt", "finish", "--wait")
        self.start("--prompt", "keep going", label="busy")
        data = json.loads(self.cli("overview", "--json"))
        self.assertEqual(data["errors"], [])
        rows = {row["label"]: row for row in data["jobs"]}
        done, busy = rows["sample"], rows["busy"]
        self.assertEqual((done["state"], done["agent"], done["lead"]), ("completed", "codex", "example"))
        self.assertIsNotNone(done["ended"])
        self.assertEqual(done["caller"], {"claude_session": "session-1"})
        self.assertEqual(done["worktree"], str(self.work.resolve()))
        self.assertTrue(Path(done["report"]).read_text().strip())
        self.assertGreater(done["tokens"]["input"], 0)
        self.assertEqual(done["resume"]["argv"][1:], ["resume", self.status()["thread_id"]])
        self.assertEqual(done["resume"]["cwd"], str(self.work.resolve()))
        self.assertEqual(done["resume"]["env"], {"CODEX_HOME": str((self.home / ".codex").resolve())})
        self.assertIn(busy["state"], ("starting", "running"))
        self.assertEqual((busy["ended"], busy["resume"], busy["report"], busy["review"]), (None, None, None, None))
        # Within no time at all: only what still runs.
        later = json.loads(self.cli("overview", "--json", "--within", "0"))
        self.assertEqual([row["label"] for row in later["jobs"]], ["busy"])
        self.assertIn("job busy codex", self.cli("overview"))
        self.assertIn("--within", self.cli("overview", "--within", "-1", code=1))
        # A broken record is named, and the other jobs still show.
        (self.jobs / "broken").mkdir(mode=0o700)
        (self.jobs / "broken/job.json").write_text("{")
        data = json.loads(self.cli("overview", "--json"))
        self.assertEqual(sorted(row["label"] for row in data["jobs"]), ["busy", "sample"])
        self.assertEqual(len(data["errors"]), 1)
        self.assertIn("broken", data["errors"][0])
        (self.jobs / "broken/job.json").unlink()
        (self.jobs / "broken").rmdir()

    def test_overview_reviews_and_their_jobs(self):
        from aresx import reviews, store
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}):
            folder = reviews.folder()
            me = processes.identity()

            def record(review_id, **changes):
                data = dict(version=1, id=review_id, name="toy", repo="/r", what="main..HEAD", folder="/f",
                            lead="example", caller={}, process=me, started=store.stamp(), ended=None,
                            state="running", phase="checking", finders={"total": 2, "done": 2},
                            checks={"total": 6, "done": 3}, report=None, recent=["v3: CONFIRMED"])
                data.update(changes)
                (folder / f"{review_id}.json").write_text(json.dumps(data))
            record("rv-toy-1")
            record("rv-toy-2", process=dict(me, start=me["start"] + 1))  # its process is gone
            record("rv-toy-3", state="complete", ended="2020-01-01T00:00:00Z")  # ended long ago
            (folder / "rv-toy-4.json").write_text("not json")
        self.start("--prompt", "finish", "--wait", label="rv-toy-1-f1")
        data = json.loads(self.cli("overview", "--json"))
        shown = {r["id"]: r for r in data["reviews"]}
        self.assertEqual(sorted(shown), ["rv-toy-1", "rv-toy-2"])
        self.assertEqual((shown["rv-toy-1"]["state"], shown["rv-toy-1"]["checks"]), ("running", {"total": 6, "done": 3}))
        self.assertEqual(shown["rv-toy-2"]["state"], "stopped")
        self.assertIsNotNone(shown["rv-toy-2"]["ended"])
        self.assertEqual(data["jobs"][0]["review"], "rv-toy-1")
        self.assertEqual(len(data["errors"]), 1)
        self.assertIn("rv-toy-4", data["errors"][0])

    def test_review_record_needs_its_process(self):
        from aresx import reviews
        plan = dict(label_prefix="rv-toy-9", repo_name="toy", repo="/r", what="main..HEAD", folder="/f")
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}), \
                mock.patch.object(processes, "identity", side_effect=processes.JobError("no such process")):
            progress = reviews.Progress(plan, "example", 2)
            progress.update(line="started", done="finders")
        self.assertIn("no such process", progress.error)
        self.assertFalse((self.jobs / ".reviews/rv-toy-9.json").exists())

    def test_review_record_never_breaks_the_review(self):
        from aresx import reviews
        plan = dict(label_prefix="rv-toy-8", repo_name="toy", repo="/r", what="main..HEAD", folder="/f")
        record = self.jobs / ".reviews/rv-toy-8.json"
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}):
            # Identifying the process can fail in ways other than OSError: a failing sysctl, no process information.
            for fault in (subprocess.CalledProcessError(1, ["sysctl"]), TypeError("'NoneType' is not subscriptable")):
                with self.subTest(fault=fault), mock.patch.object(processes, "identity", side_effect=fault):
                    progress = reviews.Progress(plan, "example", 2)
                    progress.update(line="started", done="finders")
                    self.assertIn(type(fault).__name__, progress.error)
                    self.assertFalse(record.exists())
            # Writing it can fail in any way too: the error is kept, the record left alone from then on.
            progress = reviews.Progress(plan, "example", 2)
            with mock.patch.object(reviews.private, "atomic", side_effect=RuntimeError("odd disk")):
                progress.update(line="started")
            self.assertEqual(progress.error, "odd disk")
            progress.update(line="later", done="finders")
            self.assertFalse(record.exists())

    def test_review_stop_checks_whose_record_it_is(self):
        from aresx import reviews, store
        me = processes.identity()
        record = dict(version=1, id="rv-toy-b", name="toy", repo="/r", what="main..HEAD", folder="/f",
                      lead="example", caller={}, process=me, started=store.stamp(), ended=None, state="running",
                      phase="finders", finders={"total": 2, "done": 0}, checks={"total": 0, "done": 0}, report=None,
                      recent=[])
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}), \
                mock.patch.object(reviews.os, "kill") as bare, \
                mock.patch.object(processes, "checked_kill", return_value=True) as checked:
            folder = reviews.folder()
            # Review B's record, restored under review A's name: asking to stop A stops nothing.
            (folder / "rv-toy-a.json").write_text(json.dumps(record))
            with self.assertRaisesRegex(processes.JobError, "names another review"):
                reviews.stop("rv-toy-a")
            checked.assert_not_called()
            # Its own record: SIGTERM through the identity-checked kill, never to a bare pid.
            (folder / "rv-toy-b.json").write_text(json.dumps(record))
            reviews.stop("rv-toy-b")
            checked.assert_called_once_with(me["pid"], me["start"], None, signal.SIGTERM)
            # The pid is no longer that process by the time of the signal: not running, nothing sent.
            checked.return_value = False
            with self.assertRaisesRegex(processes.JobError, "is not running"):
                reviews.stop("rv-toy-b")
        bare.assert_not_called()

    def test_a_review_record_under_another_name_is_not_listed(self):
        from aresx import reviews
        me = processes.identity()
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}), \
                mock.patch.object(processes, "checked_kill", return_value=True) as checked:
            folder = reviews.folder()
            # A damaged record under A's name claims B's id; B's own record names another process.
            (folder / "rv-toy-a.json").write_text(json.dumps(self.review_record("rv-toy-b", me)))
            other = dict(me, pid=me["pid"] + 1)
            (folder / "rv-toy-b.json").write_text(json.dumps(self.review_record("rv-toy-b", other)))
            with mock.patch.object(reviews, "running", return_value=True):
                errors = []
                listed = reviews.read_all(errors)
                # Only B's own record shows, so its row and its Stop name the same process.
                self.assertEqual([(r["id"], r["process"]["pid"]) for r in listed], [("rv-toy-b", other["pid"])])
                self.assertEqual(errors, [".reviews/rv-toy-a.json: names another review (rv-toy-b)"])
                with self.assertRaisesRegex(processes.JobError, "names another review"):
                    reviews.stop("rv-toy-a")
                checked.assert_not_called()
                reviews.stop("rv-toy-b")
            checked.assert_called_once_with(other["pid"], other["start"], None, signal.SIGTERM)

    def review_record(self, review_id, process, **over):
        from aresx import store
        return dict(dict(version=1, id=review_id, name="toy", repo="/r", what="main..HEAD", folder="/f",
                         lead="example", caller={}, process=process, started=store.stamp(), ended=None,
                         state="running", phase="finders", finders={"total": 2, "done": 0},
                         checks={"total": 0, "done": 0}, report=None, recent=[]), **over)

    def test_a_review_is_known_by_boot_pid_and_start_alone(self):
        from aresx import reviews
        child = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        # Its coalition could not be read when the record was made (or is not read now): still running, and stoppable.
        process = dict(pid=child.pid, start=processes.info(child.pid)[1], boot=processes.boot(), coalition=None)
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}):
            (reviews.folder() / "rv-toy-c.json").write_text(json.dumps(self.review_record("rv-toy-c", process)))
            errors = []
            self.assertEqual([r["state"] for r in reviews.read_all(errors)], ["running"])
            self.assertEqual(errors, [])
            reviews.stop("rv-toy-c")
        self.assertEqual(child.wait(timeout=10), -signal.SIGTERM)
        # New records leave the coalition out.
        plan = dict(label_prefix="rv-toy-d", repo_name="toy", repo="/r", what="main..HEAD", folder="/f")
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}):
            progress = reviews.Progress(plan, "example", 2)
            progress.update(line="started")
        record = json.loads((self.jobs / ".reviews/rv-toy-d.json").read_text())
        self.assertEqual(sorted(record["process"]), ["boot", "pid", "start"])

    def test_a_damaged_review_record_is_refused_not_a_traceback(self):
        from aresx import reviews
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}):
            record = self.review_record("rv-toy-e", processes.identity(), state=["running"])
            (reviews.folder() / "rv-toy-e.json").write_text(json.dumps(record))
            with self.assertRaisesRegex(processes.JobError, "not a review record"):
                reviews.stop("rv-toy-e")
            errors = []
            self.assertEqual(reviews.read_all(errors), [])
            self.assertEqual(errors, [".reviews/rv-toy-e.json: not a review record"])

    def test_a_number_strict_json_cannot_carry_spoils_only_its_own_row(self):
        from aresx import reviews, store
        self.start("--prompt", "finish", "--wait")
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}):
            folder = reviews.folder()
            good = self.review_record("rv-toy-1", processes.identity(), state="complete", ended=store.stamp())
            (folder / "rv-toy-1.json").write_text(json.dumps(good))
            # 1e400 reads back as infinity, which Python would print as Infinity: not JSON a display can read.
            huge = json.dumps(dict(good, id="rv-toy-2")).replace('"finders": {"total": 2', '"finders": {"total": 1e400')
            self.assertIn("1e400", huge)
            (folder / "rv-toy-2.json").write_text(huge)

        def refuse(constant):
            raise ValueError(f"not strict JSON: {constant}")
        data = json.loads(self.cli("overview", "--json"), parse_constant=refuse)
        self.assertEqual([row["label"] for row in data["jobs"]], ["sample"])
        self.assertEqual([r["id"] for r in data["reviews"]], ["rv-toy-1"])
        self.assertEqual([e.split(":")[0] for e in data["errors"]], [".reviews/rv-toy-2.json"])

    def test_checked_kill_signals_only_the_process_it_names(self):
        child = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        start = processes.info(child.pid)[1]
        # Another start time: the number now names another process, which is left alone.
        self.assertFalse(processes.checked_kill(child.pid, start + 1, None, signal.SIGTERM))
        self.assertIsNone(child.poll())
        self.assertTrue(processes.checked_kill(child.pid, start, None, signal.SIGTERM))
        self.assertEqual(child.wait(timeout=10), -signal.SIGTERM)
        self.assertFalse(processes.checked_kill(child.pid, start, None, signal.SIGTERM))

    def test_send_and_stop_act_only_on_the_run_named(self):
        self.start("--prompt", "finish", "--wait")
        job = self.status()
        first = f"{job['id']}-1"
        # The run ended: a message for it is refused and starts no run; a stop leaves the job as it ended.
        self.assertIn("is no longer running", self.cli("send", "sample", "--run", first, "--", "more", code=1))
        self.assertIn("is no longer running", self.cli("stop", "sample", "--run", first, code=1))
        after = self.status()
        self.assertEqual((len(after["runs"]), after["state"], len(after["requests"])),
                         (1, "completed", len(job["requests"])))
        self.assertEqual(list(self.job.glob(".stop-*")), [])
        # A new run: what names the old one reaches nothing; its own key does, and the stop ends it as stopped.
        self.cli("continue", "sample", "keep going")
        self.assertIn("is no longer running", self.cli("stop", "sample", "--run", first, code=1))
        self.assertIn(self.status()["state"], ("starting", "running"))
        second = f"{job['id']}-2"
        self.cli("send", "sample", "--run", second, "--", "steer")
        self.cli("stop", "sample", "--run", second)
        self.assertEqual(len(list(self.job.glob(".stop-*"))), 1)
        self.assertEqual(self.status()["state"], "stopped")

    def test_a_run_is_named_by_its_key_alone(self):
        self.start("--prompt", "hold")
        job = self.status()
        # Its number alone names a run of whichever job holds the label: refused, even for the current run.
        self.assertIn("is no longer running", self.cli("send", "sample", "--run", "1", "--", "steer", code=1))
        self.assertIn("is no longer running", self.cli("stop", "sample", "--run", "1", code=1))
        self.assertEqual(list(self.job.glob(".stop-*")), [])
        self.cli("stop", "sample")
        # Retired, and a new job under the same label: the old job's key reaches nothing of the new one.
        self.expire("sample")
        self.cli("prune")
        self.assertFalse(self.job.exists())
        self.start("--prompt", "hold")
        self.assertNotEqual(self.status()["id"], job["id"])
        self.assertIn("is no longer running", self.cli("stop", "sample", "--run", f"{job['id']}-1", code=1))
        self.assertIn(self.status()["state"], ("starting", "running"))
        self.assertEqual(list(self.job.glob(".stop-*")), [])

    def test_stop_never_replaces_an_outcome_the_run_sealed(self):
        # The turn fails, the worker seals the failure, and closing the agent's connection takes a while: the job
        # is "finishing", its outcome recorded but the run not ended. A Stop pressed now must not turn it into "stopped".
        (self.work / "delay-close").touch()
        self.start("--prompt", "fail")
        self.until((self.work / "closing").exists)
        sealed = self.status()
        self.assertEqual((sealed["state"], sealed["runs"][-1]["proposal"]["state"]), ("finishing", "failed"))
        key = f"{sealed['id']}-1"
        self.assertIn("is no longer running", self.cli("stop", "sample", "--run", key, code=1))
        self.assertEqual(list(self.job.glob(".stop-*")), [])
        (self.work / "release-close").touch()
        result = json.loads(self.cli("wait", "sample", "--json", code=1))
        job = self.status()
        self.assertEqual(job["state"], "failed")
        self.assertTrue(job["error"])
        self.assertEqual(result["error"], job["error"])

    def test_stop_of_a_run_refuses_while_the_record_is_held(self):
        from aresx import store
        self.start("--prompt", "hold")
        key = f"{self.status()['id']}-1"
        # A launch holds the record lock: the stop waits a moment, then refuses and writes nothing.
        with store.lock(self.job):
            began = time.monotonic()
            self.assertIn("is busy", self.cli("stop", "sample", "--run", key, code=1))
            self.assertLess(time.monotonic() - began, 8)
            self.assertEqual(list(self.job.glob(".stop-*")), [])
        self.assertIn(self.status()["state"], ("starting", "running"))
        self.cli("stop", "sample", "--run", key)
        self.assertEqual(self.status()["state"], "stopped")

    def test_overview_shows_the_current_run(self):
        self.start("--prompt", "finish", "--wait")
        first = self.status()
        self.cli("continue", "sample", "finish again")
        self.cli("wait", "sample")
        job = self.status()
        row = json.loads(self.cli("overview", "--json"))["jobs"][0]
        # Started, tokens and key of the second run alone; the job's whole life stays in started and tokens.
        self.assertEqual((row["run"], row["run_key"]), (2, f"{job['id']}-2"))
        self.assertEqual(row["run_started"], job["runs"][1]["started"])
        self.assertEqual(row["started"], first["started"])
        second = [t for t in job["turns"] if t["run"] == 2]
        self.assertEqual(row["run_tokens"]["input"], sum(t["tokens"]["input"] for t in second))
        self.assertEqual(row["tokens"]["input"], sum(t["tokens"]["input"] for t in job["turns"]))
        self.assertLess(row["run_tokens"]["input"], row["tokens"]["input"])

    def test_overview_reads_the_report_where_the_store_is_now(self):
        self.start("--prompt", "finish", "--wait")
        moved = self.work / "moved-jobs"
        sockets = lambda folder, names: [n for n in names if stat.S_ISSOCK(os.lstat(os.path.join(folder, n)).st_mode)]
        shutil.copytree(self.jobs, moved, symlinks=True, ignore=sockets)
        report = next(moved.glob("sample/report-*.md"))
        report.write_text("the copy's own report\n")
        self.env["ARESX_JOBS_DIR"] = str(moved)
        row = json.loads(self.cli("overview", "--json"))["jobs"][0]
        # As `report` reads it: in the job's folder in this store, not at the path the original store recorded.
        self.assertEqual(Path(row["report"]), report.resolve())
        self.assertEqual(self.cli("report", "sample"), "the copy's own report\n")

    def test_one_bad_record_never_breaks_the_overview(self):
        from aresx import reviews, store
        self.start("--prompt", "finish", "--wait")
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}):
            folder = reviews.folder()
            me = processes.identity()
            good = dict(version=1, id="rv-toy-1", name="toy", repo="/r", what="main..HEAD", folder="/f",
                        lead="example", caller={}, process=me, started=store.stamp(), ended=None, state="complete",
                        phase="done", finders={"total": 2, "done": 2}, checks={"total": 0, "done": 0},
                        report=None, recent=[])
            good["ended"] = good["started"]
            (folder / "rv-toy-1.json").write_text(json.dumps(good))
            # A record of the right version, id and state, without the end time the recency check reads.
            (folder / "rv-toy-2.json").write_text(json.dumps({k: v for k, v in dict(good, id="rv-toy-2").items()
                                                              if k != "ended"}))
            (folder / "rv-toy-3.json").write_text(json.dumps(dict(good, id="rv-toy-3", started="yesterday")))
        # A job whose last activity is no time at all.
        (self.jobs / "odd").mkdir(mode=0o700)
        odd = json.loads((self.job / "job.json").read_text())
        odd.update(label="odd", runs=[], last_activity="not a time")
        (self.jobs / "odd/job.json").write_text(json.dumps(odd))
        data = json.loads(self.cli("overview", "--json"))
        self.assertEqual([row["label"] for row in data["jobs"]], ["sample"])
        self.assertEqual([r["id"] for r in data["reviews"]], ["rv-toy-1"])
        self.assertEqual(sorted(e.split(":")[0] for e in data["errors"]),
                         [".reviews/rv-toy-2.json", ".reviews/rv-toy-3.json", "odd"])

    def test_resume_commands(self):
        from aresx import claude, codex
        job = dict(thread_id="t1", worktree="/work", agent_home="/elsewhere",
                   session_file="/acct-a/sessions/2026/12/16/rollout-t1.jsonl")
        with mock.patch.object(codex, "binary", return_value="/bin/codex"), \
                mock.patch.object(claude, "binary", return_value="/bin/claude"):
            # The rollout's own folder wins over the home recorded at the start.
            self.assertEqual(codex.resume_command(job), {"argv": ["/bin/codex", "resume", "t1"], "cwd": "/work",
                                                         "env": {"CODEX_HOME": "/acct-a"}})
            self.assertEqual(codex.resume_command(dict(job, session_file=None))["env"], {"CODEX_HOME": "/elsewhere"})
            self.assertEqual(codex.resume_command(dict(job, session_file=None, agent_home=None))["env"], {})
            self.assertEqual(claude.resume_command(job), {"argv": ["/bin/claude", "--resume", "t1"], "cwd": "/work",
                                                          "env": {"CLAUDE_CONFIG_DIR": "/elsewhere"}})
            self.assertEqual(claude.resume_command(dict(job, agent_home=None))["env"], {})

    def test_usage_after_label_reuse(self):
        self.start("--prompt", "finish", "--wait")
        job = self.status()
        job["last_activity"] = "2020-01-01T00:00:00Z"
        (self.job / "job.json").write_text(json.dumps(job))
        self.cli("prune")
        self.start("--prompt", "finish", "--lead", "other", "--wait")
        groups = json.loads(self.cli("usage", "--by", "job", "--json"))["groups"]
        self.assertEqual(set(groups), {job["id"], self.status()["id"]})
        self.assertTrue(all(g["label"] == "sample" and g["turns"] == 1 for g in groups.values()))

    def until(self, predicate, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(.025)
        self.fail(f"Timed out at {predicate!r}")

    def sleeper_pids(self, directory):
        files = [directory / name for name in ("setsid.pid", "orphan.pid")]
        self.until(lambda: all(f.exists() and f.stat().st_size for f in files))
        return [int(f.read_text()) for f in files]

    @unittest.skipUnless(processes.MAC, "Darwin nested coalitions")
    def test_nested_job_owns_its_guardian(self):
        for stop in (False, True):
            label = "outer-stop" if stop else "outer-finish"
            for directory in (self.work, self.work / "inner"):
                for name in ("setsid.pid", "orphan.pid"):
                    (directory / name).unlink(missing_ok=True)
            # An outer start receipt may still be pending while the inner
            # launch runs. The sleeper files are the ownership barrier.
            waiter = subprocess.Popen(CLI + ["start", label, "-C", str(self.work), "-m", "luna",
                                              "--prompt", "nested", "--wait"], env=self.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(waiter.wait)
            self.addCleanup(waiter.kill)
            outer_pids = self.sleeper_pids(self.work)
            inner_pids = self.sleeper_pids(self.work / "inner")
            outer = json.loads(self.cli("status", label, "--json"))
            inner = json.loads(self.cli("status", "inner", "--json"))
            self.assertNotEqual(outer["guardian"]["coalition"], inner["guardian"]["coalition"])
            if stop:
                self.cli("stop", label)
            else:
                self.cli("send", label, "finish")
            self.assertEqual(waiter.wait(timeout=10), 2 if stop else 0)
            self.assertTrue(all(not processes.info(p) for p in outer_pids))
            self.assertTrue(all(processes.info(p) for p in inner_pids))
            self.assertTrue(all(processes.alive(inner[k]) for k in ("guardian", "owner")))
            os.kill(inner["owner"]["pid"], signal.SIGKILL)
            self.until(lambda: not processes.alive(inner["guardian"]) and all(not processes.info(p) for p in inner_pids))
            self.cli("wait", "inner", code=1)
            self.expire("inner")
            self.cli("prune")

    @unittest.skipIf(processes.MAC, "Linux worker ancestry")
    def test_nested_launch_refused(self):
        self.start("--prompt", "finish", "--wait", label="idle")
        for cleared in (False, True):
            label = "cleared" if cleared else "normal"
            result = self.work / "nested-result"
            if result.exists():
                result.unlink()
            self.start("--prompt", "nested cleared" if cleared else "nested", label=label)
            record = json.loads(self.cli("status", label, "--json"))
            (self.work / "guardian.pid").write_text(str(record["guardian"]["pid"]))
            self.until(result.exists)
            for code, error in json.loads(result.read_text()):
                self.assertEqual(code, 1)
                self.assertIn("Start this job from the lead session", error)
            self.assertFalse((self.jobs / "inner").exists())
            self.assertFalse((self.work / "inner/calls").exists())
            self.assertEqual(len(json.loads(self.cli("status", "idle", "--json"))["requests"]), 1)
            self.cli("stop", label)

    def test_cleanup_proof_precedes_record_lock(self):
        from aresx import store
        unrelated = subprocess.Popen(["/bin/sleep", "60"], cwd=self.work)
        self.addCleanup(unrelated.wait)
        self.addCleanup(unrelated.kill)
        for stopped in (False, True):
            label = "stop" if stopped else "crash"
            self.start("--prompt", "sleepers", label=label)
            path = self.jobs / label
            job = store.read(path)
            pids = self.sleeper_pids(self.work)
            proof = path / (".clean-" + store.run_key(job))
            with store.lock(path), store.lock(self.jobs):
                if stopped:
                    store.stop_file(path, job).touch()
                os.kill(job["owner"]["pid"], signal.SIGKILL)
                self.until(lambda: proof.exists() and not processes.alive(job["guardian"]))
                self.assertTrue(all(not processes.info(p) for p in pids))
                self.assertIsNone(unrelated.poll())
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: self.cli("wait", label, "--json", code=2 if stopped else 1), range(2)))
            self.assertEqual(results[0], results[1])
            rows = [json.loads(l) for l in (self.jobs / "ledger.jsonl").read_text().splitlines()]
            self.assertEqual(sum(r["job_id"] == job["id"] for r in rows), 1)

        (self.work / "delay-close").touch()
        self.start("--prompt", "finish", label="normal")
        self.until((self.work / "closing").exists)
        path = self.jobs / "normal"
        with store.lock(path):
            job = store.read(path)
            self.assertEqual(job["state"], "finishing")
            (self.work / "release-close").touch()
            self.until(lambda: not processes.alive(job["guardian"]))
            self.assertTrue((path / (".clean-" + store.run_key(job))).exists())
        self.cli("wait", "normal")

    def test_blocked_write_retires_connection(self):
        unrelated = subprocess.Popen(["/bin/sleep", "60"], cwd=self.work)
        try:
            for dies in (True, False):
                label = "dies" if dies else "stalled"
                self.start("--prompt", "block input", label=label)
                (self.work / "large").write_bytes(b"x" * (2 * 1024 * 1024))
                with subprocess.Popen(CLI + ["send", label, "--file", str(self.work / "large")],
                                      env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as sending:
                    self.until((self.work / "write-pending").exists)
                    if dies:
                        (self.work / "exit-server").touch()
                    wait = subprocess.run(CLI + ["wait", label, "--json"], env=self.env, capture_output=True, timeout=8)
                    self.assertEqual(wait.returncode, 1, wait.stderr)
                    error = json.loads(wait.stdout)["error"]
                    self.assertIn("Delivery unknown for request 2", error)
                    self.assertEqual("timed out on turn/steer" in error, not dies)
                    sending.communicate(timeout=3)
                self.assertIsNone(processes.info(int((self.work / "holder.pid").read_text())))
                for name in ("write-pending", "exit-server"):
                    (self.work / name).unlink(missing_ok=True)
                self.assertIsNone(unrelated.poll())
        finally:
            unrelated.kill()
            unrelated.wait()

    def test_wait_reports_dispatch_uncertainty(self):
        def assert_result(label, result, number):
            self.assertEqual(result.returncode, 1)
            saved = json.loads(self.cli("wait", label, "--json", code=1))
            self.assertIn(f"Delivery unknown for request {number}", saved["error"])
            self.assertIn(saved["error"], result.stdout + result.stderr)
            job = json.loads(self.cli("status", label, "--json"))
            self.assertEqual(job["runs"][-1]["error"], saved["error"])
        result = subprocess.run(CLI + ["start", "sample", "-C", str(self.work), "-m", "luna", "--prompt",
                                "lost start ack", "--wait"], capture_output=True, text=True, env=self.env, timeout=10)
        assert_result("sample", result, 1)
        self.assertIsNone(json.loads(self.cli("wait", "sample", "--json", code=1))["report"])
        result = subprocess.run(CLI + ["continue", "sample", "lost start ack", "--wait"],
                                capture_output=True, text=True, env=self.env, timeout=10)
        assert_result("sample", result, 2)
        self.cli("continue", "sample", "-m", "missing", "--wait", code=1)
        self.assertNotIn("Delivery unknown", json.loads(self.cli("wait", "sample", "--json", code=1))["error"])
        self.start("--prompt", "hold", label="steer")
        with subprocess.Popen(CLI + ["wait", "steer"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, env=self.env) as waiter:
            self.cli("send", "steer", "lost steer ack", code=1)
            out, err = waiter.communicate(timeout=6)
            assert_result("steer", subprocess.CompletedProcess(waiter.args, waiter.returncode, out, err), 2)

    def expire(self, label):
        file = self.jobs / label / "job.json"
        record = json.loads(file.read_bytes())
        record["last_activity"] = "2020-01-01T00:00:00Z"
        file.write_text(json.dumps(record))
        return record

    def instrument(self, source, args, **env):
        # Instrument only the command under test. Its guardian and fake server
        # start with the production entry point and never import the hooks below.
        import textwrap
        prelude = ("import os, sys, signal, json, time\nfrom pathlib import Path\n"
                   "from contextlib import contextmanager\n"
                   f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                   "from aresx import cli, private, processes, queries, store\n"
                   "barrier = Path(os.environ['BARRIER'])\n"
                   "def pause(value):\n"
                   "    barrier.write_text(json.dumps(value))\n"
                   "    signal.pause()\n")
        return subprocess.Popen([sys.executable, "-c", prelude + textwrap.dedent(source) +
                                 "\nsys.exit(cli.main())", *args], env=dict(self.env, BARRIER=str(self.work / "barrier"), **env),
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def kill_at_barrier(self, proc, freeze_child=False):
        marker = self.work / "barrier"
        try:
            self.until(lambda: marker.exists() and marker.stat().st_size or proc.poll() is not None)
            if proc.poll() is not None:
                self.fail(proc.stderr.read().decode())
            observed = json.loads(marker.read_text())
            if freeze_child:
                os.kill(observed[1]["pid"], signal.SIGSTOP)
        finally:
            proc.kill()
            proc.communicate(timeout=7)
            marker.unlink(missing_ok=True)
        return observed

    def test_launcher_commit_boundaries(self):
        for stage in ("verify", "ready", "saved", "go"):
            proc = self.instrument("""
                stage = os.environ['STAGE']
                recv = processes.packet
                def packet(sock, deadline):
                    value = recv(sock, deadline)
                    if stage == 'verify' and isinstance(value, list):
                        pause(value)
                    return value
                processes.packet = packet
                prepare = processes.prepare_launch
                @contextmanager
                def launch(*args):
                    with prepare(*args) as (guard, owner, commit):
                        if stage == 'ready':
                            pause([guard, owner])
                        def go():
                            if stage == 'saved':
                                pause([guard, owner])
                            commit()
                            if stage == 'go':
                                pause([guard, owner])
                        yield guard, owner, go
                processes.prepare_launch = launch
            """, ["start", stage, "-C", str(self.work), "-m", "luna", "--prompt", "hold"], STAGE=stage)
            with proc:
                identities = self.kill_at_barrier(proc, freeze_child=(stage == "ready"))
            if stage == "go":
                self.cli("send", stage, "finish")
                self.cli("wait", stage)
            else:
                self.until(lambda: not any(processes.alive(i) for i in identities))
                self.assertFalse(self.calls())
                self.cli("wait", stage, code=1)

    @unittest.skipIf(processes.MAC, "Linux pidfds")
    def test_pidfd_refuses_unrelated_parent_and_double_loss(self):
        with mock.patch.object(processes, "info", return_value=(1, 42, 0)), \
             mock.patch.object(signal, "pidfd_send_signal", side_effect=AssertionError("unrelated signal")):
            processes.kill_child(os.getpid())
        self.start("--prompt", "hold")
        job = self.status()
        server = next(r["pid"] for r in self.calls() if r["method"] == "turn/start")
        server_birth = processes.info(server)[1]
        try:
            os.kill(job["guardian"]["pid"], signal.SIGKILL)
            if processes.alive(job["owner"]):
                os.kill(job["owner"]["pid"], signal.SIGKILL)
            self.assertIn("cleanup unverified", self.cli("wait", "sample", "--json", code=1))
            self.assertIn("cleanup unverified", self.cli("continue", "sample", "hold", code=1))
            self.expire("sample")
            self.cli("prune")
            self.assertTrue(self.job.is_dir())
            file = self.job / "job.json"
            record = json.loads(file.read_bytes())
            record["guardian"]["boot"] = "previous-boot"
            file.write_text(json.dumps(record))
            self.cli("prune")
            self.assertFalse(self.job.exists())
            self.start("--prompt", "finish", "--wait")
        finally:
            processes.checked_kill(server, server_birth)

    def test_tombstone_interruption_and_reuse(self):
        import uuid
        sentinel = self.work / "outside"
        sentinel.write_text("keep")
        for stage in ("renamed", "removed-record"):
            self.start("--prompt", "finish", "--wait")
            old = self.expire("sample")
            (self.job / "outside").symlink_to(sentinel)
            with self.instrument("""
                if os.environ['STAGE'] == 'renamed':
                    queries.empty_directory = lambda fd: pause('retired')
                else:
                    unlink = os.unlink
                    def interrupt(name, *args, **kwargs):
                        unlink(name, *args, **kwargs)
                        if name == 'job.json':
                            pause('partially deleted')
                    os.unlink = interrupt
            """, ["prune"], STAGE=stage) as proc:
                self.kill_at_barrier(proc)
            self.assertFalse(self.job.exists())
            tomb, = self.jobs.glob(".prune-*")
            self.assertEqual((tomb / "job.json").exists(), stage == "renamed")
            before = sorted(tomb.iterdir())
            self.assertIn(tomb.name, self.cli("prune", "--dry-run"))
            self.assertEqual(before, sorted(tomb.iterdir()))
            self.start("--prompt", "finish", "--wait")
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda _: self.cli("prune"), range(2)))
            self.assertFalse(tomb.exists())
            self.assertEqual(sentinel.read_text(), "keep")
            self.assertNotEqual(self.status()["id"], old["id"])
            self.expire("sample")
            self.cli("prune")
        alias = self.jobs / (".prune-" + uuid.uuid4().hex + "-" + uuid.uuid4().hex)
        alias.symlink_to(self.work, target_is_directory=True)
        self.assertIn(alias.name, self.cli("prune", code=1))
        self.assertEqual(sentinel.read_text(), "keep")

    def test_retention_skips_busy_entries(self):
        from aresx import store
        import uuid
        self.start("--prompt", "finish", "--wait", label="aaa")
        self.expire("aaa")
        for root_busy in (False, True):
            self.start("--prompt", "finish", "--wait", label="zzz")
            self.expire("zzz")
            ledger = self.jobs / "ledger.jsonl"
            row = json.loads(ledger.read_text().splitlines()[0])
            with ledger.open("a") as stream:
                print(json.dumps(dict(row, time="2020-01-01T00:00:00Z")), file=stream)
            tomb = self.jobs / (".prune-" + uuid.uuid4().hex + "-" + uuid.uuid4().hex)
            tomb.mkdir()
            from contextlib import nullcontext
            with store.lock(self.jobs / "aaa"), store.lock(self.jobs) if root_busy else nullcontext():
                result = self.cli("prune")
            self.assertIn("Deferred: aaa", result)
            self.assertEqual("Deferred: ledger" in result, root_busy)
            self.assertTrue((self.jobs / "aaa").is_dir())
            self.assertFalse((self.jobs / "zzz").exists())
            self.assertFalse(tomb.exists())
            self.assertEqual("2020-01-01" in ledger.read_text(), root_busy)

    def test_enumeration_uses_observed_inode(self):
        from aresx import cli, queries, store
        from contextlib import contextmanager
        self.start("--prompt", "finish", "--wait", label="survivor")
        for action, args in (("list", ["--all", "--json"]), ("usage", ["--json"])):
            for stage in ("enumerated", "opened"):
                for reuse in (False, True):
                    self.start("--prompt", "finish", "--wait")
                    old = self.expire("sample")
                    inode = self.job.stat().st_ino
                    old["turns"][0]["posted"] = False
                    (self.job / "job.json").write_text(json.dumps(old))
                    def retire():
                        self.cli("prune")
                        if reuse:
                            self.start("--prompt", "finish", "--wait")
                    fired = []
                    entries, lock = queries.live_entries, store.locked
                    def enumerate_jobs(base):
                        for entry in entries(base):
                            if stage == "enumerated" and entry.path.name == "sample":
                                fired.append(True)
                                retire()
                            yield entry
                    @contextmanager
                    def acquire(fd, timeout):
                        if stage == "opened" and not fired and os.fstat(fd).st_ino == inode:
                            fired.append(True)
                            retire()
                        with lock(fd, timeout):
                            yield
                    output = io.StringIO()
                    with mock.patch.dict(os.environ, self.env), mock.patch.object(queries, "live_entries", enumerate_jobs), \
                            mock.patch.object(store, "locked", acquire), redirect_stdout(output):
                        cli.dispatch(cli.arguments([action, *args]))
                    self.assertTrue(fired, (action, stage, reuse))
                    data = json.loads(output.getvalue())
                    if action == "list":
                        self.assertEqual([r["label"] for r in data], ["survivor"])
                    else:
                        self.assertEqual(data["groups"][old["id"]]["turns"], 1)
                        if reuse:
                            self.assertEqual(data["groups"][self.status()["id"]]["turns"], 1)
                    if reuse:
                        self.expire("sample")
                        self.cli("prune")

    def test_corrupt_surviving_entries_are_errors(self):
        self.start("--prompt", "finish", "--wait")
        file = self.job / "job.json"
        file.unlink()
        for action in (["list", "--all"], ["usage"], ["prune", "--dry-run"]):
            self.assertIn("Missing job.json", self.cli(*action, code=1))
        file.write_text("{}")
        file.chmod(0)
        try:
            if os.geteuid() != 0:
                self.assertIn("permission denied", self.cli("usage", code=1).lower())
        finally:
            file.chmod(0o600)
        file.write_text("{bad")
        self.assertIn("Expecting property name", self.cli("list", "--all", code=1))
        file.unlink()
        target = self.work / "outside"
        target.touch()
        file.symlink_to(target)
        self.assertIn("symbolic link", self.cli("usage", code=1).lower())
        file.unlink()
        self.assertIn("No job named missing", self.cli("status", "missing", code=1))

    def test_reconcile_lost_turn_and_ledger_checkpoints(self):
        from aresx import store
        self.start("--prompt", "lost start ack", "--effort", "high", "--wait", code=1)
        failed = self.status()["runs"][0]
        self.cli("continue", "sample", "finish follow-up", "-m", "gpt-6-luna", "--effort", "low", "-s", "read-only", "--wait")
        job = self.status()
        first, second = job["turns"]
        self.assertEqual([t["run"] for t in (first, second)], [1, 2])
        self.assertEqual((first["model"], first["effort"], first["sandbox"]), ("luna", "high", "workspace-write"))
        self.assertEqual((second["model"], second["effort"], second["sandbox"]), ("gpt-6-luna", "low", "read-only"))
        self.assertEqual(first["duration"], 2)
        self.assertEqual(store.epoch(first["ended"]) - store.epoch(first["started"]), 2)
        self.assertEqual((first["outcome"], second["outcome"]), ("completed", "completed"))
        self.assertEqual(self.cli("report", "sample", "--turn", "1").strip(), "Recovered final")
        self.assertEqual(job["runs"][0]["state"], "failed")
        self.assertEqual(job["runs"][0]["error"], failed["error"])
        self.assertEqual([r["report"] for r in job["runs"]], [first["report"], second["report"]])
        self.assertFalse(first["tokens_known"] or second["tokens_known"])
        self.assertEqual(first["tokens"], store.tokens())
        self.assertEqual(second["tokens"], store.tokens())
        self.assertEqual(sum(r["params"] and r["params"].get("clientUserMessageId") == job["messages"][0]["client_id"]
                             or False for r in self.calls()), 1)
        from aresx.worker import Worker
        from aresx.codex import history as codex_history
        worker = Worker(self.job, None)
        worker.thread = job["thread_id"]
        history = json.loads((self.work / (worker.thread + ".unacked")).read_text())
        for _ in range(2):
            with store.edit(self.job) as record:
                record["messages"][0].update(ack_pending=True, turn=None)
                worker.confirm_history(record, codex_history([history]))
                record["turns"][0]["posted"] = False  # simulate loss after ledger replacement
            usage = json.loads(self.cli("usage", "--json"))["groups"][job["id"]]
            self.assertEqual((usage["turns"], usage["incomplete_turns"]), (2, 2))
            rows = [json.loads(l) for l in (self.jobs / "ledger.jsonl").read_text().splitlines()]
            self.assertEqual({r["turn_id"] for r in rows}, {first["id"], second["id"]})
            self.assertEqual(self.status()["messages"][0]["turn"], 1)

    def test_partial_and_active_history(self):
        self.start("--prompt", "lost start ack", code=1)
        job = self.status()
        file = self.work / (job["thread_id"] + ".unacked")
        saved = json.loads(file.read_text())
        file.write_text(json.dumps(dict(saved, status="inProgress")))
        result = self.cli("continue", "sample", "hold", "--wait", code=1)
        self.assertIn("active turn", result)
        job = self.status()
        self.assertEqual(job["messages"][0]["state"], "accepted")
        self.assertIsNone(job["turns"][0]["outcome"])
        self.assertFalse((self.jobs / "ledger.jsonl").exists())
        self.assertEqual(sum(r["method"] == "turn/start" for r in self.calls()), 1)
        file.write_text(json.dumps(dict(saved, items=[])))  # the turn ID is already bound
        self.cli("continue", "sample", "finish later", "--wait")
        self.assertEqual(len(self.status()["turns"]), 2)
        self.assertEqual(len((self.jobs / "ledger.jsonl").read_text().splitlines()), 2)
        self.start("--prompt", "hold", label="steer")
        self.cli("send", "steer", "lost steer ack", code=1)
        self.cli("continue", "steer", "finish later", "--wait")
        job = json.loads(self.cli("status", "steer", "--json"))
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 1, 2])
        self.assertEqual(job["turns"][0]["outcome"], "completed")
        self.assertEqual(job["runs"][0]["state"], "failed")

    def test_auxiliary_writes_and_authoritative_reply(self):
        import asyncio
        from aresx import protocol
        async def exercise():
            initial = asyncio.all_tasks()
            for mode in ("initialized", "unsolicited", "reply"):
                class Output:
                    def __init__(self):
                        self.sent = asyncio.Event()
                        self.transport = mock.Mock()

                    def write(self, _):
                        self.sent.set()

                    async def drain(self):
                        await asyncio.Future()
                stream, writer = asyncio.StreamReader(), Output()
                proc = mock.Mock()
                async def wait():
                    await asyncio.Future()
                proc.wait = wait
                server = protocol.Server(proc, stream, writer)
                try:
                    if mode == "initialized":
                        with self.assertRaisesRegex(protocol.Disconnected, "timed out"):
                            await server.write({"method": "initialized"}, .05)
                    elif mode == "unsolicited":
                        send = server.write
                        server.write = lambda packet: send(packet, .05)
                        stream.feed_data(b'{"id":7,"method":"unexpected"}\n')
                        await asyncio.wait_for(server.reader, 1)
                    else:
                        call = asyncio.create_task(server.call("model/list", {}, 2))
                        await writer.sent.wait()
                        stream.feed_data(b'{"id":1,"result":{"known":true}}\n')
                        stream.feed_eof()
                        self.assertEqual(await call, {"known": True})
                    self.assertFalse(server.pending)
                    self.assertTrue(server.disconnected.done())
                    writer.transport.abort.assert_called_once()
                finally:
                    for task in (server.reader, server.exited):
                        task.cancel()
                    await asyncio.gather(server.reader, server.exited, return_exceptions=True)
            self.assertEqual(asyncio.all_tasks(), initial)
        asyncio.run(exercise())

    def test_guardian_retries_empty_membership_scan(self):
        guard = processes.identity()
        owner = dict(guard, pid=424242)
        args = (guard, owner, lambda: False)
        if processes.MAC:
            with mock.patch.object(os, "waitpid", side_effect=[(owner["pid"], 0), ChildProcessError(), ChildProcessError()]), \
                 mock.patch.object(processes, "members", return_value={}), \
                 mock.patch.object(processes, "coalition_count", side_effect=[2, 1]) as count:
                self.assertEqual(processes.guard_children(*args), 0)
                self.assertEqual(count.call_count, 2)
        else:
            with mock.patch.object(os, "waitpid", side_effect=[(owner["pid"], 0), (0, 0), ChildProcessError()]), \
                 mock.patch.object(processes, "direct_children", return_value=[]) as children:
                self.assertEqual(processes.guard_children(*args), 0)
                children.assert_called_once()

    def test_stop_and_accepted_followup_name_uncertain_request(self):
        self.start("--prompt", "hold")
        self.cli("send", "sample", "--after", "lost start ack")
        self.cli("send", "sample", "finish initial")
        self.assertIn("Delivery unknown for request 2", self.cli("wait", "sample", "--json", code=1))
        self.start("--prompt", "block input", label="stop")
        large = self.work / "large"
        large.write_bytes(b"x" * (2 * 1024 * 1024))
        with subprocess.Popen(CLI + ["send", "stop", "--file", str(large)], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as sender:
            self.until((self.work / "write-pending").exists)
            self.cli("stop", "stop")
            self.assertIn("Delivery unknown for request 2", self.cli("wait", "stop", "--json", code=2))
            sender.communicate(timeout=4)

    @unittest.skipUnless(processes.MAC, "Darwin startup verification")
    def test_invalid_startup_coalition_leaves_gate_closed(self):
        target = processes.identity()
        with self.instrument("""
            original = processes.packet
            def packet(sock, deadline):
                result = original(sock, deadline)
                if isinstance(result, list):
                    result[0]['coalition'] = processes.coalition(os.getpid())
                return result
            processes.packet = packet
        """, ["start", "sample", "-C", str(self.work), "-m", "luna", "--prompt", "hold"]) as proc:
            _, err = proc.communicate(timeout=8)
            self.assertEqual(proc.returncode, 1, err)
        self.assertTrue(processes.alive(target))
        self.assertFalse(self.calls())
        self.cli("wait", "sample", code=1)

    def test_waiter_refuses_a_reused_label(self):
        from aresx import cli
        self.start("--prompt", "finish", "--wait")
        old = self.expire("sample")
        self.cli("prune")
        self.start("--prompt", "finish", "--wait")
        with self.assertRaisesRegex(processes.JobError, "original job was retired"):
            cli.wait_for(self.job, 1, True, run=1, job_id=old["id"])

    def test_mail_after_seal_belongs_to_next_run(self):
        (self.work / "delay-close").touch()
        self.start("--prompt", "finish initial")
        self.until((self.work / "closing").exists)
        with self.instrument("""
            read = store.read
            def observed(path):
                job = read(path)
                if job["state"] == "finishing":
                    barrier.touch()
                return job
            store.read = observed
        """, ["send", "sample", "finish next"]) as proc:
            self.until((self.work / "barrier").exists)
            self.assertEqual(len(self.status()["requests"]), 1)
            (self.work / "release-close").touch()
            _, err = proc.communicate(timeout=8)
            self.assertEqual(proc.returncode, 0, err)
        self.cli("wait", "sample")
        job = self.status()
        self.assertEqual([r["run"] for r in job["requests"]], [1, 2])
        self.assertEqual([t["run"] for t in job["turns"]], [1, 2])
        from aresx import cli
        args = cli.arguments(["send", "sample", "too late"])
        with mock.patch.dict(os.environ, self.env), mock.patch.object(cli, "CONTROL_ACK_TIMEOUT", 0), \
                self.assertRaisesRegex(processes.JobError, "was not recorded"):
            cli.submit(args)
        self.assertEqual(len(self.status()["requests"]), 2)

    def test_refuses_unsupported_job_schema(self):
        self.start("--prompt", "finish", "--wait")
        record = self.status()
        for version in (None, 1, 999):
            with self.subTest(version=version):
                path = self.job / "job.json"
                old = dict(record, version=version)
                if version is None:
                    del old["version"]
                path.write_text(json.dumps(old))
                for args in (("wait", "sample", "--json"), ("continue", "sample", "finish"),
                             ("stop", "sample"), ("list", "--all")):
                    self.assertIn("Unsupported job record version", self.cli(*args, code=1))
        self.assertFalse(list(self.job.glob(".stop-*")))

    def test_wait_json_honors_deadline_under_job_lock(self):
        from aresx import store
        (self.work / "delay-close").touch()
        self.start("--prompt", "finish")
        self.until((self.work / "closing").exists)
        with store.lock(self.job):
            job = store.read(self.job)
            (self.work / "release-close").touch()
            self.until(lambda: not processes.alive(job["guardian"]))
            result = subprocess.run(CLI + ["wait", "sample", "--timeout", ".1", "--json"],
                                    env=self.env, capture_output=True, text=True, timeout=2)
            self.assertEqual(result.returncode, 3, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual((data["state"], data["exit_code"]), ("finishing", 3))
        self.assertEqual(json.loads(self.cli("wait", "sample", "--json"))["state"], "completed")

    def test_wait_retries_busy_within_deadline(self):
        from aresx import cli, store
        self.start("--prompt", "finish", "--wait")
        snapshot = store.snapshot
        with mock.patch.object(store, "snapshot", side_effect=[store.Busy("locked"), snapshot(self.job)]), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.wait_for(self.job, 1, True), 0)
        self.assertEqual(json.loads(out.getvalue())["state"], "completed")

    def test_wait_uses_completed_run_while_continuation_holds_lock(self):
        from copy import deepcopy
        from aresx import cli, store

        self.start("--prompt", "finish", "--wait")
        completed = self.status()
        finishing = deepcopy(completed)
        finishing["state"] = "finishing"
        finishing["runs"][0].pop("state")
        finishing["runs"][0]["ended"] = None
        read_view, snapshot = store.JobView.read, store.snapshot

        # Publish run 2 at either boundary while it still holds the startup lock.
        for boundary in ("before recovery", "during recovery"):
            with self.subTest(boundary=boundary), store.lock(self.job):
                continuation = deepcopy(completed)
                store.request(self.job, continuation, "continue", "next turn")
                cli.prepare_run(continuation)
                selected = False

                def read(view):
                    nonlocal selected
                    if not selected:
                        selected = True
                        if boundary == "before recovery":
                            store.save(self.job, continuation)
                        return finishing
                    return read_view(view)

                def recover(*args, **kwargs):
                    if boundary == "during recovery":
                        store.save(self.job, continuation)
                    return snapshot(*args, **kwargs)

                store.save(self.job, finishing)
                try:
                    with mock.patch.object(store.JobView, "read", read), \
                            mock.patch.object(store, "snapshot", side_effect=recover) as attempt, \
                            redirect_stdout(io.StringIO()) as out:
                        code = cli.wait_for(self.job, .05, True)
                    self.assertEqual(code, 0, out.getvalue())
                    result = json.loads(out.getvalue())
                    self.assertEqual((result["state"], result["exit_code"], result["report"]),
                                     ("completed", 0, completed["turns"][0]["report"]))
                    if boundary == "before recovery":
                        attempt.assert_not_called()
                    else:
                        attempt.assert_called_once()
                finally:
                    store.save(self.job, completed)

    def test_pending_idle_stop_recovers_after_unlock(self):
        from aresx import store
        self.start("--prompt", "finish", "--wait")
        with store.lock(self.job):
            self.assertIn("Stop pending for run", self.cli("stop", "sample", code=1))
        result = json.loads(self.cli("wait", "sample", "--json", code=2))
        self.assertEqual(result["state"], "stopped")
        job = self.status()
        self.assertEqual(job["runs"][0]["state"], "stopped")
        self.assertEqual(job["turns"][0]["outcome"], "completed")
        self.assertEqual(sum(req["action"] == "stop" for req in job["requests"]), 1)

    def test_late_history_does_not_reset_token_baseline_twice(self):
        self.start("--prompt", "lost start ack", "--wait", code=1)
        job = self.status()
        history = self.work / (job["thread_id"] + ".unacked")
        saved = history.read_bytes()
        history.unlink()
        (self.work / job["thread_id"]).write_text("5")
        self.cli("continue", "sample", "finish with missing history", "--wait")
        first_observed = self.status()["turns"][0]
        self.assertEqual(first_observed["tokens"]["input"], 0)
        self.assertFalse(first_observed["tokens_known"])
        history.write_bytes(saved)
        self.cli("continue", "sample", "finish after history arrives", "--wait")
        last = next(t for t in self.status()["turns"] if t["run"] == 3)
        self.assertEqual(last["tokens"]["input"], 15)
        self.assertTrue(last["tokens_known"])

    def test_inferred_turn_keeps_partial_tokens(self):
        self.start("--prompt", "hold")
        self.until(lambda: self.status()["turns"][0]["tokens"]["input"] == 15)
        self.cli("send", "sample", "lost steer ack", code=1)
        job = self.status()
        self.assertEqual(job["turns"][0]["tokens"]["input"], 15)
        self.assertFalse(job["turns"][0]["tokens_known"])
        (self.work / job["thread_id"]).write_text("5")
        self.cli("continue", "sample", "finish after disconnect", "--wait")
        job = self.status()
        self.assertEqual(job["turns"][0]["outcome"], "completed")
        self.assertEqual(job["turns"][0]["tokens"]["input"], 15)
        self.assertFalse(job["turns"][0]["tokens_known"])
        rows = {r["turn"]: r for r in map(json.loads, (self.jobs / "ledger.jsonl").read_text().splitlines())}
        self.assertEqual(rows[1]["input"], 15)
        self.assertFalse(rows[1]["tokens_known"])
        self.assertEqual(rows[2]["input"], 0)

    @unittest.skipUnless(processes.MAC, "Darwin bootstrap")
    def test_bootstrap_environment_write_has_deadline(self):
        listener, bootstrap, control = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        listener.__enter__.return_value = listener
        bootstrap.__enter__.return_value = bootstrap
        control.__enter__.return_value = control
        listener.accept.side_effect = [(bootstrap, None), (control, None)]
        loaded = subprocess.CompletedProcess([], 0, "Aqua\n", "")
        with mock.patch.object(processes.socket, "socket", return_value=listener), \
                mock.patch.object(processes.os, "chmod"), \
                mock.patch.object(processes.subprocess, "run", return_value=loaded), \
                mock.patch.object(processes, "remaining", side_effect=[5.0, 4.8, 4.6, 4.4, 4.2]):
            with processes.launch_channel(self.work, "run", {"fixture": "x" * 65536}, time.monotonic() + 5):
                pass
        bootstrap.assert_has_calls([mock.call.settimeout(4.4),
                                    mock.call.sendall(mock.ANY)])

    @unittest.skipUnless(processes.MAC, "Darwin launchd")
    def test_launchd_job_is_interactive_one_shot_and_in_callers_session(self):
        import plistlib
        uid = os.getuid()
        odd = str(self.work / "path\rwith\x01odd")  # survives a binary plist, not an XML one
        for manager, domain, session in (("Aqua", f"gui/{uid}", "Aqua"),
                                         ("Background", f"user/{uid}", "Background")):
            loads = []

            def launchctl(argv, **kwargs):
                if argv[1] == "managername":
                    return subprocess.CompletedProcess(argv, 0, manager + "\n", "")
                loads.append((argv[2], Path(argv[3]).read_bytes()))
                return subprocess.CompletedProcess(argv, 0, "", "")

            with mock.patch.object(processes.subprocess, "run", side_effect=launchctl):
                chosen = processes.launch_domain(time.monotonic() + 5)
                processes.load_service(self.work, *chosen, "org.example.job", ["/bin/true", odd],
                                       time.monotonic() + 5)
            self.assertEqual(chosen, (domain, session))
            self.assertEqual(len(loads), 1)
            self.assertEqual(loads[0][0], domain)
            self.assertTrue(loads[0][1].startswith(b"bplist00"))
            # Interactive, not launchd's throttled default (utility priority, throttled disk I/O); no KeepAlive.
            self.assertEqual(plistlib.loads(loads[0][1]), {
                "Label": "org.example.job", "ProgramArguments": ["/bin/true", odd], "ProcessType": "Interactive",
                "RunAtLoad": True, "LimitLoadToSessionType": session})
            self.assertEqual(list(self.work.glob(".launch-*")), [])
        for answer, error in ((subprocess.CompletedProcess([], 0, "StandardIO\n", ""), "'StandardIO'"),
                              (subprocess.CompletedProcess([], 1, "", "Bad request.\n"), "'Bad request.'")):
            with mock.patch.object(processes.subprocess, "run", return_value=answer):
                with self.assertRaisesRegex(processes.JobError, f"launchd session {error}"):
                    processes.launch_domain(time.monotonic() + 5)
        with mock.patch.object(processes.os, "getuid", return_value=0), \
                mock.patch.object(processes.subprocess, "run", side_effect=AssertionError("root must not launch")):
            with self.assertRaisesRegex(processes.JobError, "not as root"):
                processes.launch_domain(time.monotonic() + 5)
        refused = subprocess.CompletedProcess([], 5, "", "Bootstrap failed: 5: Input/output error\nTry root\n")
        with mock.patch.object(processes.subprocess, "run", return_value=refused):
            with self.assertRaisesRegex(processes.JobError, f"into gui/{uid}: Bootstrap failed: 5: Input/output error$"):
                processes.load_service(self.work, f"gui/{uid}", "Aqua", "org.example.job", ["/bin/true"],
                                       time.monotonic() + 5)
        self.assertEqual(list(self.work.glob(".launch-*")), [])

    @unittest.skipUnless(processes.MAC, "Darwin launchd")
    def test_launch_boots_out_job_whose_bootstrap_never_connected_or_timed_out(self):
        uid = os.getuid()
        for failure in ("never connects", "launchctl times out"):
            booted_out = []

            def launchctl(argv, **kwargs):
                if argv[1] == "managername":
                    return subprocess.CompletedProcess(argv, 0, "Aqua\n", "")
                if argv[1] == "bootout":
                    booted_out.append(argv[2])
                elif failure == "launchctl times out":
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                return subprocess.CompletedProcess(argv, 0, "", "")

            with mock.patch.object(processes.subprocess, "run", side_effect=launchctl):
                # accept timed out, the deadline passed, or launchctl timed out
                with self.assertRaises((OSError, processes.JobError, subprocess.TimeoutExpired)):
                    with processes.launch_channel(self.work, "run", {}, time.monotonic() + .3):
                        pass
            self.assertEqual(len(booted_out), 1, failure)
            self.assertRegex(booted_out[0], rf"^gui/{uid}/local\.aresx\.[0-9a-f]{{32}}$")
            self.assertEqual(list(self.work.glob(".launch-*")), [])

    @unittest.skipUnless(processes.MAC, "Darwin launchd")
    def test_failed_bootout_target_is_retried_by_stop_and_doctor(self):
        from aresx import cli, queries
        import plistlib

        real_run = subprocess.run
        for action in ("stop", "doctor"):
            loaded, attempted = set(), []

            def launchctl(argv, **kwargs):
                if argv[0] != "/bin/launchctl":
                    return real_run(argv, **kwargs)
                if argv[1] == "managername":
                    return subprocess.CompletedProcess(argv, 0, "Aqua\n", "")
                if argv[1] == "bootstrap":
                    name = plistlib.loads(Path(argv[3]).read_bytes())["Label"]
                    loaded.add(f"{argv[2]}/{name}")
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                self.assertEqual(argv[1], "bootout")
                attempted.append(argv[2])
                if len(attempted) == 1:
                    return subprocess.CompletedProcess(argv, 5)
                loaded.remove(argv[2])
                return subprocess.CompletedProcess(argv, 0)

            path = self.jobs / action
            with mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(processes.subprocess, "run", side_effect=launchctl), redirect_stdout(io.StringIO()):
                args = cli.arguments(["start", action, "-C", str(self.work), "--prompt", "test"])
                with self.assertRaises(subprocess.TimeoutExpired):
                    cli.start(args)
                self.assertEqual(len(loaded), 1)
                self.assertEqual(len(processes.service_targets(path)), 1)
                if action == "stop":
                    cli.stop_job(path)
                else:
                    queries.doctor()
                self.assertEqual(attempted, [attempted[0]] * 2)
                self.assertFalse(loaded)
                self.assertEqual(processes.service_targets(path), [])

    @unittest.skipUnless(processes.MAC, "Darwin launchd")
    def test_root_is_refused_before_the_job_store(self):
        from aresx import cli, store
        with mock.patch.object(processes.os, "getuid", return_value=0), \
                mock.patch.object(store, "directory", side_effect=AssertionError("job store touched")), \
                mock.patch.object(store, "root", side_effect=AssertionError("job store touched")), \
                mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(self.jobs)}):
            for argv in (["start", "sample", "-C", str(self.work), "-m", "luna", "--lead", "x", "--prompt", "hi"],
                         ["doctor", "--live"]):
                with self.assertRaisesRegex(processes.JobError, "not as root"):
                    cli.dispatch(cli.arguments(argv))
        self.assertFalse(self.jobs.exists())

    @unittest.skipUnless(processes.MAC, "Darwin launchd")
    def test_worker_runs_at_normal_priority(self):
        self.start("--prompt", "hold")
        server = next(r["pid"] for r in self.calls() if r["method"] == "turn/start")
        # The task's base priority (proc_taskinfo.pti_priority), not ps's current one, which moves with load.
        # 31 is macOS's default; launchd's throttled default for a job without ProcessType is 20.
        info = ctypes.create_string_buffer(96)
        self.assertEqual(processes.LIB.proc_pidinfo(server, 4, 0, info, 96), 96)  # PROC_PIDTASKINFO
        self.assertGreaterEqual(struct.unpack_from("=i", info, 92)[0], 31)
        self.cli("send", "sample", "finish")
        self.cli("wait", "sample")

    def test_doctor_and_method_allowlist(self):
        self.env.pop("CODEX_JOB_MODEL")
        self.assertIn("Live check passed", self.cli("doctor", "--live"))
        from aresx.protocol import METHODS
        self.assertEqual([m for m in METHODS if m.startswith("account/")], ["account/rateLimits/read"])


if __name__ == "__main__":
    unittest.main()
