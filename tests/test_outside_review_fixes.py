#!/usr/bin/env python3
"""Tests written from the specification of four behaviours, not from their code:

1. A review agent whose own events show that its tools could not run, or that it could not read the change, is
   shown as failed with the diagnostic; the run is partial, exits 1, and its summary and report begin with
   "Incomplete review." A run whose tools worked normally (including commands that simply exit non-zero) stays
   complete.
2. On Linux the Codex permission profile of review agents may read the resolved `codex` executable, or its one
   versioned release folder, and nothing broader. On macOS it gains no readable paths.
3. Agents (jobs and review agents, Codex and Claude) run with the caller's umask; aresx's own store stays private.
4. The Linux workflow runs on every pull request and by hand, runs its Python 3.9 leg on ubuntu-24.04, and fails
   when any one of git, ps or python3 is missing.

Review runs use tests/fake-review-agents.py, or the real codex-job with tests/fake-codex.py where Codex's own command
events matter. Everything happens in temporary folders.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
FAKE_AGENTS = ROOT / "tests/fake-review-agents.py"
FAKE_CODEX = ROOT / "tests/fake-codex.py"
FAKE_CLAUDE = ROOT / "tests/fake-claude.py"
CODEX_JOB = [sys.executable, str(ROOT / "scripts/codex-job")]
CLAUDE_JOB = [sys.executable, str(ROOT / "scripts/claude-job")]
WORKFLOW = ROOT / ".github/workflows/linux-tests.yml"
INCOMPLETE = "Incomplete review."
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "scripts"))


def load_review_verify():
    loader = importlib.machinery.SourceFileLoader("review_verify_outside", str(ROOT / "scripts/review-verify"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def caller_env():
    """This process's environment without the variables that mark it as running inside an agent session or a git hook."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("CLAUDE", "CODEX_", "ARESX_", "GIT_")) and k not in ("ANTHROPIC_API_KEY",)}


def summary_line(stdout):
    """The terminal summary: the first line after the one naming the report files."""
    return next((line.strip() for line in stdout.splitlines() if line.strip() and not line.startswith("Report:")), "")


def result_line(report):
    """The report's result line, the first thing it says about the run after naming the commit."""
    line = next((line for line in report.splitlines() if line.startswith("**Result:**")), "")
    return line[len("**Result:**"):].strip()


def tree_modes(folder):
    """(path, mode) for every file and folder below `folder`, links not followed."""
    entries = []
    for path in [folder, *sorted(folder.rglob("*"))]:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or stat.S_ISSOCK(info.st_mode):
            continue
        entries.append((path, stat.S_IMODE(info.st_mode)))
    return entries


# Diagnostics as agents record them when a tool could not run.
BWRAP_USERNS = "bwrap: setting up uid map: Permission denied"
BWRAP_EXEC = "bwrap: execvp /usr/bin/git: No such file or directory"
SEATBELT = "sandbox-exec: sandbox_apply: Operation not permitted"
CLAUDE_BASH_SANDBOX = "bwrap: execvp /bin/bash: No such file or directory"


class ReviewRun(unittest.TestCase):
    """A toy repository with one committed change and the fake agents on hand."""

    def setUp(self):
        (ROOT / ".test-tmp").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix=".outside-review-", dir=str(ROOT / ".test-tmp"))
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.state = self.base / "fake"
        self.state.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        for name, family in (("codex-job", "codex"), ("claude", "claude")):
            script = self.bin / name
            script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_AGENTS}" {family} "$@"\n')
            script.chmod(0o755)
        self.env = dict(caller_env(), FAKE_AGENTS_DIR=str(self.state),
                        REVIEW_VERIFY_CODEX_JOB=str(self.bin / "codex-job"), CLAUDE_BIN=str(self.bin / "claude"),
                        GIT_AUTHOR_NAME="Test", GIT_COMMITTER_NAME="Test",
                        GIT_AUTHOR_EMAIL="1+test@users.noreply.github.com",
                        GIT_COMMITTER_EMAIL="1+test@users.noreply.github.com",
                        XDG_STATE_HOME=str(self.base / "state"))
        self.repo = self.base / "toy"
        self.git("init", "-q", "-b", "main", str(self.repo))
        (self.repo / "calc.py").write_text("def average(xs):\n    total = sum(xs)\n    return total / len(xs)\n")
        (self.repo / "config.py").write_text("def parse_port(text):\n    if not text: return None\n"
                                             "    return int(text)\n")
        self.git("-C", str(self.repo), "add", ".")
        self.git("-C", str(self.repo), "commit", "-q", "-m", "start")
        self.git("-C", str(self.repo), "checkout", "-q", "-b", "feature")
        (self.repo / "calc.py").write_text("def average(xs):\n    total = sum(xs)\n    return total / (len(xs) - 1)\n")
        self.git("-C", str(self.repo), "add", ".")
        self.git("-C", str(self.repo), "commit", "-q", "-m", "change average")
        self.runs = 0

    def git(self, *args):
        subprocess.run(["git", *args], check=True, env=self.env, capture_output=True)

    def use_real_codex_job(self, codex_bin=FAKE_CODEX):
        """Codex agents through the real codex-job and the Codex app-server stand-in, whose command events count."""
        del self.env["REVIEW_VERIFY_CODEX_JOB"]
        self.env.update(CODEX_BIN=str(codex_bin), FAKE_CODEX=str(self.state),
                        CODEX_HOME=str(self.base / "codex-home"), ARESX_JOBS_DIR=str(self.base / "jobs"),
                        FAKE_CODEX_REVIEW="1")

    def extra(self, claim="parse_port('') raises ValueError.", title="parse_port crashes on empty input"):
        path = self.base / f"extra-{len(list(self.base.glob('extra-*')))}.json"
        path.write_text(json.dumps({"source": "planted", "family": "claude", "findings": [
            {"kind": "bug", "locations": [{"path": "config.py", "start_line": 2}], "title": title,
             "claim": claim, "severity": "high"}]}))
        return str(path)

    def review(self, *args, umask=None):
        self.runs += 1
        out = self.base / f"run-{self.runs}"
        command = [sys.executable, str(ROOT / "scripts/review-verify"), "-C", str(self.repo),
                   "--range", "main..feature", "--out", str(out), "--lead", "test-lead", *args]
        kwargs = {"umask": umask} if umask is not None else {}
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=240, **kwargs)
        data = json.loads((out / "report.json").read_text()) if (out / "report.json").exists() else None
        report = (out / "report.md").read_text() if (out / "report.md").exists() else ""
        return result, data, report

    def finder(self, run, family):
        matches = [f for f in run["finders"] if f["family"] == family]
        self.assertEqual(len(matches), 1, run["finders"])
        return matches[0]

    def checks(self, run):
        return [g["verification"] for g in run["groups"] if g.get("verification")]

    def assert_incomplete(self, result, run, report, diagnostic):
        self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
        self.assertEqual(run["status"], "partial")
        self.assert_marked_incomplete(result, report)
        self.assertIn(diagnostic, report)

    def assert_marked_incomplete(self, result, report):
        self.assertTrue(summary_line(result.stdout).startswith(INCOMPLETE), result.stdout)
        self.assertTrue(result_line(report).startswith(INCOMPLETE), report[:800])
        self.assertLess(report.index(INCOMPLETE), report.index("\n## "), "said before the first section")

    def assert_complete(self, result, run, report):
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(run["status"], "complete")
        self.assertNotIn(INCOMPLETE, result.stdout)
        self.assertNotIn(INCOMPLETE, report)
        for finder in run["finders"]:
            self.assertEqual(finder["status"], "ok", finder)
        for check in self.checks(run):
            self.assertEqual(check["status"], "ok", check)
        for agent in run["agents"]:
            self.assertNotEqual(agent["status"], "failed", agent)

    def assert_unconfirmed_agent(self, run, entry, diagnostic):
        """The finder or check entry and its agent record are unconfirmed and carry the diagnostic."""
        self.assertEqual(entry["status"], "unconfirmed", entry)
        self.assertIn(diagnostic, entry.get("error") or "", entry)
        self.assertNotIn("verdict", entry)
        name = entry.get("name") or entry.get("verifier")
        agent = next(a for a in run["agents"] if a["name"] == name)
        self.assertEqual(agent["status"], "unconfirmed", agent)
        self.assertIn(diagnostic, agent.get("error") or "", agent)


class ToolFailureMixedRuns(ReviewRun):
    """One agent could not use its tools while the others worked: only that one fails, the run is incomplete."""

    def test_claude_finder_without_tools_beside_a_clean_codex_finder(self):
        self.env.update(FAKE_CLAUDE_FAILURE_ROLE="finder", FAKE_CLAUDE_TOOL_FAILURE=json.dumps(
            dict(name="Bash", input={"command": "git diff main...HEAD"}, error=CLAUDE_BASH_SANDBOX)))
        result, run, report = self.review("--finder", "codex:fake", "--finder", "claude:sonnet", "--verify-max", "1")
        codex, claude = self.finder(run, "codex"), self.finder(run, "claude")
        self.assertEqual((codex["status"], codex["findings"]), ("ok", 3))
        self.assert_unconfirmed_agent(run, claude, CLAUDE_BASH_SANDBOX)
        # The clean finder's top finding is still checked, by a Claude verifier whose tools work.
        check, = self.checks(run)
        self.assertEqual((check["status"], check["verdict"]), ("ok", "CONFIRMED"))
        self.assert_incomplete(result, run, report, CLAUDE_BASH_SANDBOX)
        name = claude["name"]
        listed = next(line for line in report.splitlines() if line.startswith(f"  - {name} · "))
        self.assertIn("unconfirmed", listed)
        self.assertIn(CLAUDE_BASH_SANDBOX, listed)
        self.assertIn("0 findings", listed)
        row = next(line for line in report.splitlines() if line.startswith(f"| {name} "))
        self.assertIn("unconfirmed", row.rsplit("|", 2)[-2])

    def test_claude_verifier_without_tools_while_the_finder_is_clean(self):
        reason = "EACCES: permission denied, open 'calc.py'"
        self.env.update(FAKE_CLAUDE_FAILURE_ROLE="verifier", FAKE_CLAUDE_TOOL_FAILURE=json.dumps(
            dict(name="Read", input={"file_path": "calc.py"}, error=reason)))
        result, run, report = self.review("--finder", "codex:fake", "--no-open-finder", "--verify-max", "1")
        finder = self.finder(run, "codex")
        self.assertEqual((finder["status"], finder["findings"]), ("ok", 3))
        check, = self.checks(run)
        self.assert_unconfirmed_agent(run, check, reason)
        self.assertIn("**Check failed:**", report)
        self.assertIn("**Unconfirmed verdict:** UNSURE (not counted)", report)
        self.assertIn("0 unsure", report)
        self.assertNotIn("## Unsure", report)
        self.assert_incomplete(result, run, report, reason)

    def test_codex_finder_with_one_failed_command_among_working_ones(self):
        self.use_real_codex_job()
        self.env["FAKE_CODEX_COMMAND"] = json.dumps([
            dict(command="git diff main...HEAD", exitCode=0, status="completed", aggregatedOutput="diff --git"),
            dict(command="git log -1", exitCode=1, status="failed", aggregatedOutput=BWRAP_EXEC),
            dict(command="sed -n 1,5p calc.py", exitCode=0, status="completed", aggregatedOutput="def average"),
        ])
        result, run, report = self.review("--finder", "codex:luna", "--finder", "claude:sonnet",
                                          "--verifier-family", "claude", "--verify-max", "1")
        self.assert_unconfirmed_agent(run, self.finder(run, "codex"), BWRAP_EXEC)
        claude = self.finder(run, "claude")
        self.assertEqual((claude["status"], claude["findings"]), ("ok", 1))
        check, = self.checks(run)
        self.assertEqual((check["status"], check["verdict"]), ("ok", "CONFIRMED"))
        self.assert_incomplete(result, run, report, BWRAP_EXEC)

    def test_codex_verifier_without_tools_while_the_finder_is_clean(self):
        self.use_real_codex_job()
        self.env.update(FAKE_CODEX_COMMAND_ROLE="verifier", FAKE_CODEX_COMMAND=json.dumps(
            dict(command="python3 -c 'import calc'", exitCode=1, status="failed", aggregatedOutput=BWRAP_USERNS)))
        result, run, report = self.review("--finder", "claude:sonnet", "--no-open-finder", "--verify-max", "1")
        claude = self.finder(run, "claude")
        self.assertEqual((claude["status"], claude["findings"]), ("ok", 1))
        check, = self.checks(run)
        self.assertEqual(check["family"], "codex")
        self.assert_unconfirmed_agent(run, check, BWRAP_USERNS)
        self.assertIn("**Check failed:**", report)
        self.assert_incomplete(result, run, report, BWRAP_USERNS)


class ToolFailureKinds(ReviewRun):
    """Other ways the events show that tools could not run or the change could not be read."""

    def test_codex_commands_that_could_not_run_or_read_fail_the_finder(self):
        self.use_real_codex_job()
        cases = {
            "Linux sandbox": dict(command="git diff main...HEAD", exitCode=1, status="failed",
                                  aggregatedOutput=BWRAP_USERNS),
            "macOS sandbox": dict(command="cat calc.py", exitCode=71, status="failed", aggregatedOutput=SEATBELT),
            "unreadable changed file": dict(command="cat calc.py", exitCode=1, status="failed",
                                            aggregatedOutput="cat: calc.py: Operation not permitted\n"),
            "unreadable git folder": dict(command="git diff main...HEAD", exitCode=128, status="failed",
                                          aggregatedOutput="fatal: not a git repository: "
                                                           "/review/.git/worktrees/finders\n"),
            "declined": dict(command="git diff main...HEAD", exitCode=None, status="declined",
                             aggregatedOutput=None),
        }
        for name, command in cases.items():
            with self.subTest(case=name):
                self.env["FAKE_CODEX_COMMAND"] = json.dumps(command)
                result, run, report = self.review("--finder", "codex:luna", "--no-open-finder", "--verify-max", "0")
                finder = self.finder(run, "codex")
                diagnostic = (command["aggregatedOutput"] or command["command"]).strip()
                self.assert_unconfirmed_agent(run, finder, diagnostic)
                self.assert_incomplete(result, run, report, diagnostic)

    def test_claude_unreadable_change_fails_finder_and_verifier(self):
        path = "@CWD@/calc.py"  # the agent's own worktree copy of the changed file
        denial = [{"tool_name": "Read", "tool_use_id": "test-read", "tool_input": {"file_path": path}}]
        cases = {
            "denied read, as Claude Code records it": (
                dict(name="Read", input={"file_path": path},
                     error=f"Claude requested permissions to read from {path}, but you haven't granted it yet."),
                denial),
            "denial record only": ([], denial),
            "macOS refuses the folder": (
                dict(name="Read", input={"file_path": path}, error=f"EPERM: operation not permitted, open '{path}'"),
                None),
            "denied git diff": (
                dict(name="Bash", input={"command": "git diff main...HEAD"},
                     error="Claude requested permissions to use Bash, but you haven't granted it yet."),
                [{"tool_name": "Bash", "tool_use_id": "test-read", "tool_input": {"command": "git diff main...HEAD"}}]),
        }
        for name, (use, denials) in cases.items():
            with self.subTest(case=name):
                for key, value in (("FAKE_CLAUDE_TOOL_FAILURE", use), ("FAKE_CLAUDE_DENIALS", denials)):
                    if value is not None:
                        self.env[key] = json.dumps(value)
                    else:
                        self.env.pop(key, None)
                result, run, report = self.review(
                    "--finder", "claude:sonnet", "--no-open-finder", "--verifier-family", "claude",
                    "--single-turn", "--verify-max", "1", "--extra-findings", self.extra())
                finder = self.finder(run, "claude")
                check, = self.checks(run)
                for entry in (finder, check):
                    with self.subTest(entry=entry.get("name") or entry.get("verifier")):
                        self.assertEqual(entry["status"], "unconfirmed", entry)
                        self.assertNotIn("verdict", entry)
                        self.assertTrue(entry.get("error"), entry)
                self.assertEqual((result.returncode, run["status"]), (1, "partial"), result.stdout)
                self.assert_marked_incomplete(result, report)

    def test_claude_one_failed_tool_among_working_ones(self):
        self.env["FAKE_CLAUDE_TOOL_FAILURE"] = json.dumps([
            dict(name="Read", input={"file_path": "calc.py"}, output="1\tdef average(xs):"),
            dict(name="Bash", input={"command": "git log -1"}, error=CLAUDE_BASH_SANDBOX),
            dict(name="Grep", input={"pattern": "average"}, output="calc.py"),
        ])
        result, run, report = self.review("--finder", "claude:sonnet", "--no-open-finder", "--verify-max", "0")
        self.assert_unconfirmed_agent(run, self.finder(run, "claude"), CLAUDE_BASH_SANDBOX)
        self.assert_incomplete(result, run, report, CLAUDE_BASH_SANDBOX)


class ToolsWorkedNormally(ReviewRun):
    """Commands that ran and simply exited non-zero, or reads the review's rules keep out, are not tool failures."""

    def change(self):
        return subprocess.check_output(["git", "-C", str(self.repo), "diff", "main", "HEAD"], env=self.env, text=True)

    def run_codex(self, command):
        if command is None:
            self.env.pop("FAKE_CODEX_COMMAND", None)
        else:
            self.env["FAKE_CODEX_COMMAND"] = json.dumps([
                dict(command="git diff main HEAD", exitCode=0, status="completed", aggregatedOutput=self.change()),
                dict(command="cat config.py", exitCode=0, status="completed",
                     aggregatedOutput=(self.repo / "config.py").read_text()),
                command,
            ])
        return self.review("--finder", "codex:luna", "--no-open-finder", "--verifier-family", "codex",
                           "--codex-verifier", "luna", "--single-turn", "--verify-max", "1",
                           "--extra-findings", self.extra())

    def test_codex_ordinary_command_results_keep_the_review_complete(self):
        self.use_real_codex_job()
        cases = {
            "exit 0": None,
            "grep without a match": dict(command="grep -n median calc.py", exitCode=1, status="failed",
                                         aggregatedOutput=""),
            "failing test": dict(command="python3 -m pytest -q", exitCode=1, status="failed",
                                 aggregatedOutput="F\nFAILED test_calc.py::test_average - assert 6.0 == 3.0\n"
                                                  "1 failed in 0.02s\n"),
            "missing path": dict(command="ls docs", exitCode=2, status="failed",
                                 aggregatedOutput="ls: cannot access 'docs': No such file or directory\n"),
            "file absent at the base": dict(command="git show main:notes.md", exitCode=128, status="failed",
                                            aggregatedOutput="fatal: path 'notes.md' does not exist in 'main'\n"),
            "unknown revision": dict(command="git log -1 release", exitCode=128, status="failed",
                                     aggregatedOutput="fatal: ambiguous argument 'release': unknown revision or "
                                                      "path not in the working tree.\n"),
        }
        for name, command in cases.items():
            with self.subTest(case=name):
                result, run, report = self.run_codex(command)
                self.assert_complete(result, run, report)
                check, = self.checks(run)
                self.assertEqual(check["verdict"], "UNSURE")

    def test_claude_ordinary_tool_errors_keep_the_review_complete(self):
        outside = "/etc/hosts"
        cases = {
            "grep without a match": (dict(name="Bash", input={"command": "grep -n median calc.py"},
                                          error="Exit code 1"), None),
            "failing test": (dict(name="Bash", input={"command": "python3 -m pytest -q"},
                                  error="Exit code 1\nFAILED test_calc.py::test_average - assert 6.0 == 3.0"), None),
            "missing file": (dict(name="Read", input={"file_path": "@CWD@/notes.md"},
                                  error="File does not exist. Note: your current working directory is @CWD@."),
                             None),
            "read outside the worktree denied": (
                dict(name="Read", input={"file_path": outside},
                     error=f"Claude requested permissions to read from {outside}, but you haven't granted it yet."),
                [{"tool_name": "Read", "tool_use_id": "test-read", "tool_input": {"file_path": outside}}]),
        }
        for name, (use, denials) in cases.items():
            with self.subTest(case=name):
                self.env["FAKE_CLAUDE_TOOL_FAILURE"] = json.dumps([
                    dict(name="Bash", input={"command": "git diff main HEAD"}, output=self.change()),
                    dict(name="Read", input={"file_path": "config.py"}, output=(self.repo / "config.py").read_text()),
                    use,
                ])
                if denials:
                    self.env["FAKE_CLAUDE_DENIALS"] = json.dumps(denials)
                else:
                    self.env.pop("FAKE_CLAUDE_DENIALS", None)
                result, run, report = self.review(
                    "--finder", "claude:sonnet", "--no-open-finder", "--verifier-family", "claude",
                    "--single-turn", "--verify-max", "1", "--extra-findings", self.extra())
                self.assert_complete(result, run, report)
                check, = self.checks(run)
                self.assertEqual(check["verdict"], "UNSURE")


class LinuxCodexInstallRead(unittest.TestCase):
    """Unit level: the permission table review-verify gives Codex review agents, with a constructed install.

    The real Linux resolution is exercised with processes.MAC patched to False, so this runs on any platform."""

    @classmethod
    def setUpClass(cls):
        cls.rv = load_review_verify()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.home = root / "home"
        self.work = root / "work"
        self.repo = self.work / "repo"
        self.scratch = self.work / "scratch"
        for folder in (self.home, self.repo, self.scratch):
            folder.mkdir(parents=True)
        self.releases = self.home / ".codex/packages/standalone/releases"

    def executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return path

    def granted(self, env, mac, role="finder"):
        """{path: access} of the review profile's filesystem table."""
        with patch.dict(os.environ, env, clear=True), patch.object(self.rv.processes, "MAC", mac):
            config = self.rv.codex_permissions(role, self.repo, self.scratch, [])
        table = next(item for item in config if ".filesystem=" in item)
        table = table.split(".filesystem=", 1)[1]
        entries = dict((json.loads(f'"{key}"'), access)
                       for key, access in re.findall(r'"((?:[^"\\]|\\.)*)"\s*=\s*"([a-z-]+)"', table))
        self.assertTrue(entries, table)
        return entries

    def install_grants(self, env, mac, role):
        """What the profile grants because of this codex: the table minus the table for a codex executable that
        lives outside the home folder, with the same PATH (whose folders are readable for their own reasons)."""
        elsewhere = self.executable(self.work / "elsewhere/codex")
        granted = self.granted(env, mac, role)
        baseline = self.granted(dict(env, CODEX_BIN=str(elsewhere)), mac, role)
        return {Path(path): access for path, access in granted.items() if baseline.get(path) != access}, granted

    def assert_reads_only(self, env, allowed, forbidden=()):
        """Linux: the profile adds exactly one of `allowed`, read-only, and none of the folders above the release
        (nor `forbidden`) is readable at all."""
        for role in ("finder", "verifier"):
            with self.subTest(role=role):
                added, granted = self.install_grants(env, mac=False, role=role)
                self.assertEqual(len(added), 1, added)
                path, access = added.popitem()
                self.assertIn(path, set(allowed), granted)
                self.assertEqual(access, "read")
                for broader in (self.home, self.home / ".codex", self.home / ".codex/packages",
                                self.home / ".codex/packages/standalone", self.releases, *forbidden):
                    self.assertNotIn(str(broader), granted)

    def test_symlink_chain_into_a_release_grants_only_that_release(self):
        release = self.releases / "0.177.1-x86_64-unknown-linux-musl"
        binary = self.executable(release / "bin/codex")
        older = self.releases / "0.176.0-x86_64-unknown-linux-musl"
        self.executable(older / "bin/codex")
        current = self.home / ".codex/packages/standalone/current"
        current.symlink_to(release, target_is_directory=True)
        link = self.home / ".local/bin/codex"
        link.parent.mkdir(parents=True)
        link.symlink_to(current / "bin/codex")
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "CODEX_BIN": str(link)}
        # Package manifests (test_review_verify marks a release with one), also above and beside the release.
        for manifests in ((), (release,), (release, older, self.releases, self.releases.parent)):
            with self.subTest(manifests=[p.name for p in manifests]):
                for folder in manifests:
                    (folder / "codex-package.json").write_text("{}")
                self.assert_reads_only(env, (binary, release),
                                       forbidden=(link, link.parent, current, current / "bin/codex", older))

    def test_codex_found_on_path_is_resolved_too(self):
        release = self.releases / "0.177.1-aarch64-unknown-linux-musl"
        binary = self.executable(release / "bin/codex")
        link = self.home / ".local/bin/codex"
        link.parent.mkdir(parents=True)
        link.symlink_to(binary)
        env = {"HOME": str(self.home), "PATH": f"{link.parent}:/usr/bin:/bin"}
        self.assert_reads_only(env, (binary, release))

    def test_codex_outside_a_release_grants_only_the_file(self):
        binary = self.executable(self.home / "tools/codex-cli/codex")
        self.executable(self.home / "tools/codex-cli/helper")
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "CODEX_BIN": str(binary)}
        self.assert_reads_only(env, (binary,), forbidden=(binary.parent, self.home / "tools"))

    def test_codex_directly_in_the_releases_folder_never_grants_the_folder(self):
        binary = self.executable(self.releases / "codex")
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "CODEX_BIN": str(binary)}
        self.assert_reads_only(env, (binary,))

    def test_macos_profile_gains_no_install_paths(self):
        release = self.releases / "0.177.1-aarch64-apple-darwin"
        binary = self.executable(release / "bin/codex")
        link = self.home / ".local/bin/codex"
        link.parent.mkdir(parents=True)
        link.symlink_to(binary)
        for codex_bin in (link, binary):
            with self.subTest(codex_bin=codex_bin.name):
                env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "CODEX_BIN": str(codex_bin)}
                for role in ("finder", "verifier"):
                    added, granted = self.install_grants(env, mac=True, role=role)
                    self.assertEqual(added, {}, granted)
                    self.assertFalse([p for p in granted if p.startswith(str(self.home))], granted)


class AgentUmask(unittest.TestCase):
    """Jobs: the agent process (and what it runs) gets the umask of whoever called codex-job or claude-job."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name).resolve()
        self.jobs = self.work / "store" / "jobs"
        self.home = self.work / "home"
        self.home.mkdir()
        self.probes = self.work / "probes"
        self.probes.mkdir()
        self.env = dict(caller_env(), HOME=str(self.home), ARESX_JOBS_DIR=str(self.jobs), ARESX_LEAD="example",
                        FAKE_CLAUDE=str(self.work), FAKE_CODEX=str(self.work), CODEX_JOB_MODEL="luna",
                        CLAUDE_CONFIG_DIR=str(self.home / ".claude"), CODEX_HOME=str(self.home / ".codex"),
                        PROBES=str(self.probes))
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for path in self.jobs.glob("*/job.json"):
            job = json.loads(path.read_bytes())
            if job.get("state") in ("running", "starting", "finishing"):
                tool = CLAUDE_JOB if job.get("agent") == "claude" else CODEX_JOB
                subprocess.run(tool + ["stop", path.parent.name], env=self.env, capture_output=True, timeout=30)

    def wrap(self, family):
        """An agent executable that, when started as the agent (not for --version or --help), creates a file the
        way a command it runs would, then becomes the stand-in."""
        fixture = FAKE_CODEX if family == "codex" else FAKE_CLAUDE
        folder = self.work / f"{family}-bin"
        folder.mkdir()
        wrapper = folder / family
        wrapper.write_text(textwrap.dedent(f"""\
            #!/bin/sh
            case "$1" in --version|--help|generate-json-schema) ;; *)
              /bin/sh -c ': > "$PROBES/{family}-$$"' ;;
            esac
            exec "{sys.executable}" "{fixture}" "$@"
            """))
        wrapper.chmod(0o755)
        self.env[family.upper() + "_BIN"] = str(wrapper)

    def run_cli(self, tool, *args, umask):
        result = subprocess.run(tool + list(args), env=self.env, cwd=self.work, umask=umask,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result

    def new_probe_modes(self, family, seen):
        modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in self.probes.glob(f"{family}-*") if p.name not in seen}
        seen.update(modes)
        return modes

    def test_start_and_continue_follow_each_callers_umask(self):
        for family, tool in (("codex", CODEX_JOB), ("claude", CLAUDE_JOB)):
            with self.subTest(family=family):
                self.wrap(family)
                seen = set()
                label = f"umask-{family}"
                for umask, args in ((0o022, ["start", label, "-C", str(self.work), "--prompt", "finish one"]),
                                    (0o027, ["continue", label, "finish two"]),
                                    (0o022, ["continue", label, "finish three"])):
                    self.run_cli(tool, *args, umask=umask)
                    self.run_cli(tool, "wait", label, umask=0o077)
                    modes = self.new_probe_modes(family, seen)
                    self.assertTrue(modes, f"{args[0]} started no agent process")
                    self.assertEqual(set(modes.values()), {0o666 & ~umask}, (args[0], oct(umask), modes))

    def test_store_stays_private_under_a_permissive_umask(self):
        for family, tool in (("codex", CODEX_JOB), ("claude", CLAUDE_JOB)):
            with self.subTest(family=family):
                self.wrap(family)
                label = f"open-{family}"
                self.run_cli(tool, "start", label, "-C", str(self.work), "--prompt", "finish open", umask=0)
                self.run_cli(tool, "wait", label, umask=0)
                self.run_cli(tool, "report", label, umask=0)
                modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in self.probes.glob(f"{family}-*")}
                self.assertEqual(set(modes.values()), {0o666}, modes)
                entries = tree_modes(self.jobs)
                self.assertTrue(any(p.name == "job.json" for p, _ in entries), entries)
                for path, mode in entries:
                    with self.subTest(path=str(path.relative_to(self.jobs.parent))):
                        self.assertEqual(mode & 0o077, 0, oct(mode))


class ReviewAgentUmask(ReviewRun):
    """Review agents through the real codex-job and the Claude stand-in get the caller's umask; the stores don't."""

    def test_review_agents_get_umask_022_and_the_stores_stay_private(self):
        probes = self.base / "probes"
        probes.mkdir()
        wrapper = self.base / "codex-bin/codex"
        wrapper.parent.mkdir()
        wrapper.write_text(textwrap.dedent(f"""\
            #!/bin/sh
            case "$1" in app-server) /bin/sh -c ': > "$PROBES/codex-$$"' ;; esac
            exec "{sys.executable}" "{FAKE_CODEX}" "$@"
            """))
        wrapper.chmod(0o755)
        self.use_real_codex_job(codex_bin=wrapper)
        self.env.update(PROBES=str(probes), FAKE_AGENT_UMASK_PROBE="1")
        result, run, report = self.review(
            "--finder", "codex:luna", "--finder", "claude:sonnet", "--verifier-family", "claude",
            "--verify-max", "1", umask=0o022)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        codex = {p.name: stat.S_IMODE(p.stat().st_mode) for p in probes.iterdir()}
        self.assertTrue(codex, "no Codex app-server started")
        self.assertEqual(set(codex.values()), {0o644}, codex)
        claude = [json.loads(line) for line in (self.state / "prompts.jsonl").read_text().splitlines()
                  if json.loads(line)["family"] == "claude"]
        self.assertTrue(claude)
        self.assertEqual({p["probe_mode"] for p in claude}, {0o644}, claude)
        stores = [store for store in (self.base / "jobs", self.base / "state") if store.exists()]
        self.assertIn(self.base / "jobs", stores)
        for store in stores:
            entries = tree_modes(store)
            self.assertTrue(entries, store)
            for path, mode in entries:
                with self.subTest(path=str(path.relative_to(self.base))):
                    self.assertEqual(mode & 0o077, 0, oct(mode))


class LinuxWorkflow(unittest.TestCase):
    """The workflow file, read as text (no YAML library in the standard library)."""

    text = WORKFLOW.read_text()

    def block(self, key, indent):
        """The lines below `key:` at `indent`, up to the next line at that indent or less."""
        lines = self.text.splitlines()
        start = next(i for i, line in enumerate(lines) if re.fullmatch(" " * indent + re.escape(key) + r":\s*", line))
        body = []
        for line in lines[start + 1:]:
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            body.append(line)
        return body

    def test_every_pull_request_and_manual_runs(self):
        triggers = self.block("on", 0)
        keys = [line.strip() for line in triggers if re.match(r"^  \S", line)]
        self.assertIn("pull_request:", keys)
        self.assertIn("workflow_dispatch:", keys)
        pull = self.block("pull_request", 2)
        for line in pull:
            self.assertNotRegex(line, r"^\s+(paths|paths-ignore|branches|branches-ignore)\s*:", pull)

    def test_python_39_leg_runs_on_ubuntu_24_04(self):
        runs_on = re.search(r"(?m)^    runs-on:\s*(.+?)\s*$", self.text)[1]
        include = "\n".join(self.block("include", 8))
        legs = [dict(re.findall(r"(\w+):\s*'?([^'\n]+?)'?\s*$", leg, re.M))
                for leg in re.split(r"(?m)^\s+- ", include) if leg.strip()]
        python39 = [leg for leg in legs if leg.get("python") == "3.9"]
        self.assertEqual(len(python39), 1, legs)
        runner = python39[0]["runner"] if runs_on == "${{ matrix.runner }}" else runs_on
        self.assertEqual(runner, "ubuntu-24.04")
        self.assertNotRegex("\n".join(self.block("matrix", 6)), r"(?m)^\s+python:\s*\[", "a python list would cross")

    def test_test_step_fails_without_each_required_tool(self):
        run = next(block for block in re.findall(r"(?m)^( +)run: \|\n((?:\1  .*\n|\s*\n)+)", self.text)
                   if "command -v" in block[1])
        script = textwrap.dedent(run[1])
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "tests").mkdir()
            (folder / "tests/test_sample.py").write_text("")
            (folder / "step.sh").write_text(script)
            tools = folder / "bin"
            tools.mkdir()
            ran = folder / "unittest-ran"
            for missing in (None, "git", "ps", "python3", "all"):
                with self.subTest(missing=missing):
                    ran.unlink(missing_ok=True)
                    for name in ("git", "ps", "python3", "python"):
                        stub = tools / name
                        stub.unlink(missing_ok=True)
                        if name == missing or (missing == "all" and name != "python"):
                            continue
                        body = (f'case "$*" in *unittest*) : > "{ran}" ;; esac\n' if name == "python" else "")
                        stub.write_text("#!/bin/sh\n" + body)
                        stub.chmod(0o755)
                    # As GitHub runs a `shell: bash` step.
                    result = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail",
                                             str(folder / "step.sh")], env={"PATH": str(tools)}, cwd=folder,
                                            capture_output=True, text=True)
                    if missing:
                        self.assertNotEqual(result.returncode, 0, f"passed without {missing}")
                        self.assertFalse(ran.exists(), f"ran the tests without {missing}")
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertTrue(ran.exists())


if __name__ == "__main__":
    unittest.main()
