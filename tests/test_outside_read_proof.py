#!/usr/bin/env python3
"""Tests written from the specification of proof of read in reviews, not from its code.

A finder or verifier counts only if its own successful tool results, over all its turns, contain at least
min(3, number of witnesses) distinct witnesses: added or removed lines of the change, at least 12 characters
long and capped at their first 500 characters, that the agent was not already given (prompt, scope, history,
context files). With no such lines the changed paths
are the witnesses. Verifiers may also prove with lines of their finding's location files at head. Without proof an
agent is unconfirmed and the review is incomplete. On Linux, the Codex install read grant never covers a Codex home
or a folder holding account data.

Review runs use tests/fake-review-agents.py, or the real codex-job with tests/fake-codex.py where Codex's own
command log matters. Everything happens in temporary folders.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
FAKE_AGENTS = ROOT / "tests/fake-review-agents.py"
FAKE_CODEX = ROOT / "tests/fake-codex.py"
INCOMPLETE = "Incomplete review"
EVIDENCE_KEYS = {"hits", "needed", "tool_results", "hint"}
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "scripts"))

BASE_CALC = "def average(xs):\n    total = sum(xs)\n    return total / len(xs)\n"
CONFIG = "def parse_port(text):\n    if not text: return None\n    return int(text)\n"
# The default change has five witnesses: one removed line and four added ones. Blank lines are too short.
REMOVED = "    return total / len(xs)"
ADDED = "    return total / (len(xs) - 1)"
SPREAD_DEF = "def spread(xs):"
SPREAD_DOC = '    """Largest value minus smallest value."""'
SPREAD_BODY = "    return max(xs) - min(xs)"
HEAD_CALC = ("def average(xs):\n    total = sum(xs)\n" + ADDED + "\n\n\n" + SPREAD_DEF + "\n" + SPREAD_DOC + "\n"
             + SPREAD_BODY + "\n")
# Unchanged lines: context in the diff, never witnesses.
UNCHANGED = "def average(xs):\n    total = sum(xs)\n" + CONFIG


def load_review_verify():
    loader = importlib.machinery.SourceFileLoader("review_verify_read_proof", str(ROOT / "scripts/review-verify"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def caller_env():
    """This process's environment without the variables that mark it as running inside an agent session."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("CLAUDE", "CODEX_", "ARESX_")) and k != "ANTHROPIC_API_KEY"}


def lines(*texts):
    return "".join(text + "\n" for text in texts)


class ProofRun(unittest.TestCase):
    """A toy repository whose feature branch holds one committed change, and the fake agents on hand."""

    def setUp(self):
        (ROOT / ".test-tmp").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix=".read-proof-", dir=str(ROOT / ".test-tmp"))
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
        (self.repo / "calc.py").write_text(BASE_CALC)
        (self.repo / "config.py").write_text(CONFIG)
        self.git("-C", str(self.repo), "add", ".")
        self.git("-C", str(self.repo), "commit", "-q", "-m", "start")
        self.change(lambda repo: (repo / "calc.py").write_text(HEAD_CALC))
        self.runs = 0

    def git(self, *args):
        subprocess.run(["git", *args], check=True, env=self.env, capture_output=True)

    def change(self, apply):
        """Make `feature` main plus one commit holding what `apply(repo)` does."""
        self.git("-C", str(self.repo), "checkout", "-q", "-B", "feature", "main")
        apply(self.repo)
        self.git("-C", str(self.repo), "add", "-A")
        self.git("-C", str(self.repo), "commit", "-q", "-m", "change")

    def review(self, *args):
        self.runs += 1
        out = self.base / f"run-{self.runs}"
        command = [sys.executable, str(ROOT / "scripts/review-verify"), "-C", str(self.repo),
                   "--range", "main..feature", "--out", str(out), "--lead", "test-lead", *args]
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, timeout=240)
        run = json.loads((out / "report.json").read_text()) if (out / "report.json").exists() else None
        report = (out / "report.md").read_text() if (out / "report.md").exists() else ""
        self.assertIsNotNone(run, (result.stdout, result.stderr))
        return result, run, report

    def finders(self, *args):
        """One Codex and one Claude finder, no verification."""
        return self.review("--finder", "codex:fake", "--finder", "claude:sonnet", "--no-open-finder",
                           "--verify-max", "0", *args)

    def tools(self, successes=(), failures=(), codex=True, claude=True):
        """The same tool results for each family, in its own event format: successes (command, output),
        failures (command, output, exit code)."""
        if codex:
            self.env["FAKE_REVIEW_CODEX_COMMANDS"] = json.dumps(
                [dict(command=c, output=o, exit_code=0, status="completed") for c, o in successes]
                + [dict(command=c, output=o, exit_code=code, status="failed") for c, o, code in failures])
        if claude:
            self.env["FAKE_CLAUDE_TOOL_RESULTS"] = json.dumps(
                [dict(name="Bash", input={"command": c}, output=o) for c, o in successes]
                + [dict(name="Bash", input={"command": c}, error=o) for c, o, _ in failures])

    def finder(self, run, family):
        matches = [f for f in run["finders"] if f["family"] == family]
        self.assertEqual(len(matches), 1, run["finders"])
        return matches[0]

    def evidence(self, entry):
        evidence = entry.get("read_evidence")
        self.assertIsInstance(evidence, dict, entry)
        self.assertEqual(set(evidence), EVIDENCE_KEYS, evidence)
        return evidence

    def assert_counts(self, entry, status, hits, needed):
        evidence = self.evidence(entry)
        self.assertEqual((entry["status"], evidence["hits"], evidence["needed"]), (status, hits, needed), entry)

    def assert_incomplete(self, result, run, report):
        self.assertEqual((result.returncode, run["status"]), (1, "partial"), (result.stdout, result.stderr))
        self.assertIn(INCOMPLETE, result.stdout)
        self.assertIn(INCOMPLETE, report)

    def assert_complete(self, result, run, report):
        self.assertEqual((result.returncode, run["status"]), (0, "complete"), (result.stdout, result.stderr))
        self.assertNotIn(INCOMPLETE, result.stdout)
        self.assertNotIn(INCOMPLETE, report)

    def checks(self, run):
        return [g["verification"] for g in run["groups"] if g.get("verification")]


class Threshold(ProofRun):
    """min(3, witnesses) distinct witnesses, counted once each, from lines of the right length."""

    def test_two_of_five_witnesses_leave_both_finders_unconfirmed(self):
        self.tools([("sed -n 3,6p calc.py", lines(ADDED, "", SPREAD_DEF))])
        result, run, report = self.finders()
        self.assertEqual(run["witness_kind"], "lines")
        for family, count in (("codex", 3), ("claude", 1)):
            with self.subTest(family=family):
                finder = self.finder(run, family)
                self.assert_counts(finder, "unconfirmed", 2, 3)
                self.assertEqual(finder["findings"], count)  # still shown
        self.assert_incomplete(result, run, report)

    def test_three_distinct_witnesses_confirm(self):
        self.tools([("sed -n 6,8p calc.py", lines(SPREAD_DEF, SPREAD_DOC)), ("grep -n max calc.py", SPREAD_BODY)])
        result, run, report = self.finders()
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                finder = self.finder(run, family)
                self.assert_counts(finder, "ok", 3, 3)
                self.assertIsNone(finder["read_evidence"]["hint"])
        self.assert_complete(result, run, report)

    def test_a_witness_seen_many_times_counts_once(self):
        self.tools([(f"sed -n 3p calc.py # {n}", lines(ADDED, SPREAD_BODY)) for n in range(4)])
        result, run, report = self.finders()
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                self.assert_counts(self.finder(run, family), "unconfirmed", 2, 3)
        self.assert_incomplete(result, run, report)

    def test_a_line_repeated_in_the_change_is_one_witness(self):
        shared, unique = "SHARED_LIMIT = 1000  # the same line", "UNIQUE_LIMIT = 2000  # only here"

        def apply(repo):
            for name in ("a.py", "b.py", "c.py"):
                (repo / name).write_text(shared + "\n")
            (repo / "d.py").write_text(unique + "\n")
        self.change(apply)
        # Two distinct witnesses: both are needed, and three sightings of the shared one are still one hit.
        self.tools([(f"cat {name}", shared + "\n") for name in ("a.py", "b.py", "c.py")])
        result, run, report = self.finders()
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                self.assert_counts(self.finder(run, family), "unconfirmed", 1, 2)
        self.assert_incomplete(result, run, report)

    def test_lines_need_12_characters_and_contribute_at_most_the_first_500(self):
        short, twelve = "eleven-char", "twelve-chars"
        five_hundred = "five-hundred:" + "b" * 487
        too_long = "five-hundred-one:" + "c" * 484
        self.assertEqual([len(s) for s in (short, twelve, five_hundred, too_long)], [11, 12, 500, 501])
        self.change(lambda repo: (repo / "notes.txt").write_text(lines(short, twelve, five_hundred, too_long)))
        diff = subprocess.check_output(["git", "-C", str(self.repo), "diff", "main", "feature"], text=True)
        headers = "".join(line + "\n" for line in diff.splitlines() if not line.startswith("+") or
                          line.startswith("+++"))
        # Headers and 11 characters are not witnesses. A clipped line with only 499 characters gives no hit.
        self.tools([("git diff main HEAD | grep -v twelve", headers + lines("+" + short, "+" + too_long[:499])),
                    ("grep twelve notes.txt", twelve + "\n")])
        result, run, report = self.finders()
        for family in ("codex", "claude"):
            with self.subTest(family=family, proof="one of three"):
                self.assert_counts(self.finder(run, family), "unconfirmed", 1, 3)
        self.assertEqual(run["witness_kind"], "lines")
        self.assert_incomplete(result, run, report)

        self.tools([("cut -c1-500 notes.txt", lines(twelve, five_hundred, too_long[:500]))])
        result, run, report = self.finders()
        for family in ("codex", "claude"):
            with self.subTest(family=family, proof="all three"):
                self.assert_counts(self.finder(run, family), "ok", 3, 3)
        self.assert_complete(result, run, report)

    def test_codex_can_prove_a_change_that_also_rewrites_a_minified_file(self):
        # A minified file rewritten beside a small code change. Codex's log keeps only the head and tail of the long
        # `git diff` output, so neither minified line can appear whole. With lines over 500 characters left out,
        # the two code lines, which the head does show, are the only witnesses.
        old = "".join(f"var a{n}=function(){{return {n}}};" for n in range(2000))
        new = "".join(f"var b{n}=function(){{return {n}}};" for n in range(2000))
        self.assertGreater(len(old), 48 * 1024)
        self.git("-C", str(self.repo), "checkout", "-q", "main")
        (self.repo / "bundle.min.js").write_text(old + "\n")
        self.git("-C", str(self.repo), "add", "bundle.min.js")
        self.git("-C", str(self.repo), "commit", "-q", "-m", "bundle")
        self.change(lambda repo: ((repo / "app.py").write_text(lines("BUNDLE_NAME = 'bundle.min.js'",
                                                                     "BUNDLE_VERSION = 'second'")),
                                  (repo / "bundle.min.js").write_text(new + "\n")))
        del self.env["REVIEW_VERIFY_CODEX_JOB"]
        self.env.update(CODEX_BIN=str(FAKE_CODEX), FAKE_CODEX=str(self.state),
                        CODEX_HOME=str(self.base / "codex-home"), ARESX_JOBS_DIR=str(self.base / "jobs"),
                        FAKE_CODEX_REVIEW="1")  # its one command: `git diff main HEAD`
        result, run, report = self.review("--finder", "codex:luna", "--no-open-finder", "--verify-max", "0")
        finder = self.finder(run, "codex")
        self.assertEqual(finder["status"], "ok", finder)
        self.assert_complete(result, run, report)

    def test_a_change_with_one_witness_needs_one_hit(self):
        self.change(lambda repo: (repo / "calc.py").write_text(
            BASE_CALC + lines("", "", "x = 1", "LIMIT_FOR_AVERAGES = 1000")))
        self.tools([("tail -n 1 calc.py", "LIMIT_FOR_AVERAGES = 1000\n")])
        result, run, report = self.finders()
        self.assertEqual(run["witness_kind"], "lines")
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                self.assert_counts(self.finder(run, family), "ok", 1, 1)
        self.assert_complete(result, run, report)

    def test_lines_the_agents_were_given_in_scope_or_history_do_not_count(self):
        scope, history = self.base / "scope.md", self.base / "history.txt"
        scope.write_text(f"Only the divisor matters:\n{ADDED}\n")
        history.write_text(f"A function added without a caller, such as\n{SPREAD_DEF}\n")
        # Codex is the history finder (given scope and history), Claude the open finder (given the scope).
        self.tools([("sed -n 6,8p calc.py", lines(SPREAD_DEF, SPREAD_DOC, SPREAD_BODY))], claude=False)
        self.tools([("sed -n 3,8p calc.py", lines(ADDED, SPREAD_DOC, SPREAD_BODY))], codex=False)
        result, run, report = self.review("--finder", "claude:sonnet", "--no-open-finder", "--verify-max", "0",
                                          "--scope", str(scope), "--history", str(history),
                                          "--history-finder", "codex:fake")
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                self.assert_counts(self.finder(run, family), "unconfirmed", 2, 3)
        self.assert_incomplete(result, run, report)


class ProofSources(ProofRun):
    """Only successful tool results count: not failed ones, not tool inputs, not the agent's own answer."""

    def change_text(self):
        return subprocess.check_output(["git", "-C", str(self.repo), "diff", "main", "feature"], text=True)

    def test_witnesses_only_in_failed_tool_results_do_not_count(self):
        diff = self.change_text()
        self.tools(failures=[("git diff main HEAD; exit 1", diff, 1), ("cat calc.py && false", HEAD_CALC, 1)])
        result, run, report = self.finders()
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                self.assert_counts(self.finder(run, family), "unconfirmed", 0, 3)
        self.assert_incomplete(result, run, report)

    def test_witnesses_in_tool_inputs_and_the_final_answer_do_not_count(self):
        quoted = [REMOVED, ADDED, SPREAD_DEF, SPREAD_DOC, SPREAD_BODY]
        self.env["FAKE_FINDER_ANSWER"] = "```json\n" + json.dumps({"findings": [
            {"kind": "bug", "locations": [{"path": "calc.py", "start_line": 3, "end_line": 8}],
             "title": "The new lines", "claim": "The change turns\n" + "\n".join(quoted) + "\ninto a bug.",
             "severity": "high"}]}) + "\n```"
        self.tools([(f"grep -cF '{line}' calc.py", "1\n") for line in quoted])
        result, run, report = self.finders()
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                finder = self.finder(run, family)
                self.assert_counts(finder, "unconfirmed", 0, 3)
                self.assertEqual(finder["findings"], 1)
        self.assert_incomplete(result, run, report)

    def test_proof_can_be_spread_over_turns(self):
        # Both finders' first answers can't be used, so each runs a second turn.
        self.env["FAKE_PROOF_ON_RETRY"] = "1"
        turns = [[("sed -n 3p calc.py", ADDED + "\n")],
                 [("sed -n 6p calc.py", SPREAD_DEF + "\n"), ("sed -n 8p calc.py", SPREAD_BODY + "\n")]]
        self.env["FAKE_REVIEW_CODEX_COMMANDS_BY_TURN"] = json.dumps(
            [[dict(command=c, output=o, exit_code=0, status="completed") for c, o in turn] for turn in turns])
        self.env["FAKE_CLAUDE_TOOL_RESULTS_BY_TURN"] = json.dumps(
            [[dict(name="Bash", input={"command": c}, output=o) for c, o in turn] for turn in turns])
        result, run, report = self.finders()
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                finder = self.finder(run, family)
                self.assert_counts(finder, "ok", 3, 3)
                agent = next(a for a in run["agents"] if a["name"] == finder["name"])
                self.assertEqual(agent["turns"], 2)
        self.assert_complete(result, run, report)

    def test_missing_proof_messages_say_what_was_missing_and_hint_at_the_first_failure(self):
        first = "bwrap: setting up uid map: Permission denied"
        second = "cat: calc.py: second failure text"
        failures = [("git diff main HEAD", first, 1), ("cat calc.py", second, 1)]
        cases = {
            "no tool output": ((), ()),
            "no hits": ([("cat config.py", CONFIG), ("head -n 2 calc.py", lines("def average(xs):",
                                                                                "    total = sum(xs)"))], failures),
            "too few hits": ([("sed -n 3,6p calc.py", lines(ADDED, "", "", SPREAD_DEF))], failures),
        }
        wording = {}
        for name, (successes, errors) in cases.items():
            self.tools(successes, errors)
            result, run, report = self.finders()
            self.assert_incomplete(result, run, report)
            for family in ("codex", "claude"):
                with self.subTest(case=name, family=family):
                    finder = self.finder(run, family)
                    self.assertEqual(finder["status"], "unconfirmed", finder)
                    message = finder.get("error") or ""
                    self.assertTrue(message)
                    self.assertIn(message, report)
                    self.assertNotIn(second, message)
                    self.assertNotIn("CODEX_BIN", message)  # no execvp failure here
                    if errors:
                        self.assertIn(first, message)
                        self.assertEqual(self.evidence(finder)["hint"], first)
                    else:
                        self.assertIsNone(self.evidence(finder)["hint"])
                    # What the message says, without its counts and hint.
                    wording.setdefault(family, {})[name] = re.sub(r"\d+", "#", message.replace(first, ""))
        for family, by_case in wording.items():
            with self.subTest(family=family, wording=by_case):
                self.assertEqual(len(set(by_case.values())), 3)


class CodexOutputCap(ProofRun):
    """Codex logs keep a head and a tail of long command output; a witness never matches across the gap."""

    HEAD, TAIL, TOTAL = 48 * 1024, 8 * 1024, 100_000
    FIRST, SECOND = "JOINED_HALF_ONE|", "JOINED_HALF_TWO = 12345"

    def setUp(self):
        super().setUp()
        self.change(lambda repo: (repo / "gap.txt").write_text(self.FIRST + self.SECOND + "\n"))
        del self.env["REVIEW_VERIFY_CODEX_JOB"]
        self.env.update(CODEX_BIN=str(FAKE_CODEX), FAKE_CODEX=str(self.state),
                        CODEX_HOME=str(self.base / "codex-home"), ARESX_JOBS_DIR=str(self.base / "jobs"),
                        FAKE_CODEX_REVIEW="1")

    def output(self, head_end, tail_start):
        """TOTAL characters of filler whose kept head ends with `head_end` and whose kept tail starts with
        `tail_start`."""
        filler = "".join(f"filler line {n:06}\n" for n in range(self.TOTAL // 10))
        middle = self.TOTAL - self.HEAD - self.TAIL
        head = filler[:self.HEAD - len(head_end)] + head_end
        tail = tail_start + filler[:self.TAIL - len(tail_start)]
        text = head + filler[:middle] + tail
        self.assertEqual(len(text), self.TOTAL)
        self.assertTrue(text[:self.HEAD].endswith(head_end) and text[-self.TAIL:].startswith(tail_start))
        return text

    def run_with(self, output):
        self.env["FAKE_CODEX_COMMAND"] = json.dumps(dict(command="git diff main HEAD", exitCode=0, status="completed",
                                                         aggregatedOutput=output))
        return self.review("--finder", "codex:luna", "--no-open-finder", "--verify-max", "0")

    def test_a_witness_split_by_the_omitted_middle_does_not_match(self):
        result, run, report = self.run_with(self.output(self.FIRST, self.SECOND + "\n"))
        self.assert_counts(self.finder(run, "codex"), "unconfirmed", 0, 1)
        self.assert_incomplete(result, run, report)

    def test_a_witness_inside_the_tail_matches(self):
        result, run, report = self.run_with(self.output("", self.FIRST + self.SECOND + "\n"))
        self.assert_counts(self.finder(run, "codex"), "ok", 1, 1)
        self.assert_complete(result, run, report)


class PathWitnesses(ProofRun):
    """Deletions prove with removed lines; changes without witness lines prove with their changed paths."""

    def test_a_deletion_proves_with_its_removed_lines(self):
        self.change(lambda repo: self.git("-C", str(repo), "rm", "-q", "config.py"))
        self.tools([("git show main:config.py", CONFIG)])
        result, run, report = self.finders()
        self.assertEqual(run["witness_kind"], "lines")
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                self.assert_counts(self.finder(run, family), "ok", 3, 3)
        self.assert_complete(result, run, report)

    def test_rename_only_change(self):
        self.change(lambda repo: self.git("-C", str(repo), "mv", "config.py", "settings.py"))
        self.tools([("cat calc.py", BASE_CALC)])
        result, run, report = self.finders()
        self.assertEqual(run["witness_kind"], "paths")
        for family in ("codex", "claude"):
            with self.subTest(family=family, listed=False):
                self.assert_counts(self.finder(run, family), "unconfirmed", 0, self.evidence(
                    self.finder(run, family))["needed"])
        self.assert_incomplete(result, run, report)

        self.tools([("git diff --name-status main HEAD", "R100\tconfig.py\tsettings.py\n")])
        result, run, report = self.finders()
        self.assertEqual(run["witness_kind"], "paths")
        for family in ("codex", "claude"):
            with self.subTest(family=family, listed=True):
                finder = self.finder(run, family)
                self.assertEqual(finder["status"], "ok", finder)
                self.assertGreaterEqual(self.evidence(finder)["hits"], 1)
        self.assert_complete(result, run, report)

    def test_mode_only_change(self):
        self.change(lambda repo: (repo / "calc.py").chmod(0o755))
        self.tools([("git diff --summary main HEAD", " mode change 100644 => 100755 calc.py\n")])
        result, run, report = self.finders()
        self.assertEqual(run["witness_kind"], "paths")
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                self.assert_counts(self.finder(run, family), "ok", 1, 1)
        self.assert_complete(result, run, report)

    def test_a_change_of_only_short_lines_uses_paths(self):
        # "+++ b/calc.py" and "--- a/calc.py" are diff headers, not changed lines.
        self.change(lambda repo: (repo / "calc.py").write_text(BASE_CALC + lines("x = 1", "y = 22")))
        self.tools([("git diff --stat main HEAD", " calc.py | 2 ++\n")])
        result, run, report = self.finders()
        self.assertEqual(run["witness_kind"], "paths")
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                self.assert_counts(self.finder(run, family), "ok", 1, 1)
        self.assert_complete(result, run, report)


class Verifiers(ProofRun):
    """A verifier proves with the change or with its finding's location files at head."""

    def finding(self, where="config.py", line=2, claim="parse_port('') raises ValueError on empty input."):
        path = self.base / f"extra-{len(list(self.base.glob('extra-*')))}.json"
        path.write_text(json.dumps({"source": "an earlier review", "family": "codex", "findings": [
            {"kind": "bug", "locations": [{"path": where, "start_line": line}],
             "title": "parse_port crashes on empty input", "claim": claim, "severity": "high"}]}))
        return str(path)

    def verify(self, results, **finding):
        """A Codex finder without findings, so the one extra finding goes to a single Claude verifier."""
        self.env.update(FAKE_REVIEW_CODEX_EMPTY="1", FAKE_CLAUDE_FAILURE_ROLE="verifier",
                        FAKE_CLAUDE_TOOL_RESULTS=json.dumps(
                            [dict(name="Read", input={"file_path": p}, output=o) for p, o in results]))
        result, run, report = self.review("--finder", "codex:fake", "--no-open-finder", "--verifier-family",
                                          "claude", "--single-turn", "--verify-max", "1",
                                          "--extra-findings", self.finding(**finding))
        self.assertEqual(self.finder(run, "codex")["status"], "ok")
        check, = self.checks(run)
        return result, run, report, check

    def assert_check_failed(self, result, run, report, check):
        self.assertEqual(check["status"], "unconfirmed", check)
        self.assertNotIn("verdict", check)
        self.assertIn("**Check failed:**", report)
        self.assertNotIn("## Confirmed", report)
        self.assert_incomplete(result, run, report)

    def test_location_lines_and_a_diff_line_together_prove(self):
        result, run, report, check = self.verify(
            [("config.py", lines("def parse_port(text):", "    if not text: return None")), ("calc.py", ADDED)])
        self.assertEqual((check["status"], check["verdict"]), ("ok", "CONFIRMED"))
        self.assertEqual(self.evidence(check)["hits"], 3)
        self.assert_complete(result, run, report)

    def test_a_codex_verifier_proves_with_location_lines(self):
        self.env["FAKE_FINDER_ANSWER"] = '{"findings": []}'
        self.tools([("cat config.py", CONFIG)], claude=False)
        extra = self.finding()
        data = json.loads(Path(extra).read_text())
        Path(extra).write_text(json.dumps(dict(data, family="claude")))
        result, run, report = self.review("--finder", "claude:sonnet", "--no-open-finder", "--single-turn",
                                          "--verify-max", "1", "--extra-findings", extra)
        check, = self.checks(run)
        self.assertEqual((check["family"], check["status"], check.get("verdict")), ("codex", "ok", "CONFIRMED"))
        self.assertEqual(self.evidence(check)["hits"], 3)
        self.assert_complete(result, run, report)

    def test_unchanged_lines_of_another_file_do_not_prove(self):
        result, run, report, check = self.verify([("calc.py", "def average(xs):\n    total = sum(xs)\n")])
        self.assertEqual(self.evidence(check)["hits"], 0)
        self.assert_check_failed(result, run, report, check)

    def test_location_lines_past_the_first_500_do_not_prove(self):
        table = [f"ENTRY_{n:04} = 'value number {n:04}'" for n in range(1, 601)]
        self.git("-C", str(self.repo), "checkout", "-q", "main")
        (self.repo / "table.py").write_text(lines(*table))
        self.git("-C", str(self.repo), "add", "table.py")
        self.git("-C", str(self.repo), "commit", "-q", "-m", "table")
        self.change(lambda repo: (repo / "calc.py").write_text(HEAD_CALC))
        result, run, report, check = self.verify([("table.py", lines(*table[550:]))], where="table.py")
        self.assertEqual(self.evidence(check)["hits"], 0)
        self.assert_check_failed(result, run, report, check)

        result, run, report, check = self.verify([("table.py", lines(*table[:3]))], where="table.py")
        self.assertEqual((check["status"], check.get("verdict")), ("ok", "CONFIRMED"))
        self.assert_complete(result, run, report)

    def test_diff_lines_quoted_in_the_verifiers_claim_do_not_prove(self):
        claim = f"The change adds\n{ADDED}\n{SPREAD_DEF}\n{SPREAD_BODY}\nand parse_port('') raises ValueError."
        result, run, report, check = self.verify(
            [("calc.py", lines(ADDED, "", "", SPREAD_DEF, SPREAD_BODY))], claim=claim)
        self.assertEqual(self.evidence(check)["hits"], 0)
        self.assert_check_failed(result, run, report, check)


class MixedFamilies(ProofRun):
    """One family proves its reads and the other doesn't: only the unproven agent is unconfirmed."""

    def test_codex_finder_proves_and_claude_finder_does_not(self):
        self.env.update(FAKE_CLAUDE_FAILURE_ROLE="finder", FAKE_CLAUDE_TOOL_RESULTS=json.dumps(
            [dict(name="Read", input={"file_path": "config.py"}, output=CONFIG)]))
        result, run, report = self.review("--finder", "codex:fake", "--finder", "claude:sonnet", "--no-open-finder",
                                          "--verify-max", "3")
        codex, claude = self.finder(run, "codex"), self.finder(run, "claude")
        self.assertEqual((codex["status"], self.evidence(codex)["needed"]), ("ok", 3))
        self.assertGreaterEqual(codex["read_evidence"]["hits"], 3)  # five witnesses, all in `git diff`
        self.assertEqual(codex["findings"], 3)
        self.assert_counts(claude, "unconfirmed", 0, 3)
        self.assertEqual(claude["findings"], 1)
        listed = next(line for line in report.splitlines() if claude["name"] in line and "unconfirmed" in line)
        self.assertIn("1 finding", listed)
        # A verifier whose turn failed is a hard failure, whatever its tool output showed.
        failed = [g["verification"] for g in run["groups"]
                  if g.get("verification") and "FAILME" in g["members"][0]["title"]]
        self.assertEqual([c["status"] for c in failed], ["failed"])
        self.assertNotIn("verdict", failed[0])
        for check in self.checks(run):
            if check not in failed:
                self.assertEqual(check["status"], "ok", check)
                self.assertEqual(set(self.evidence(check)), EVIDENCE_KEYS)
        self.assert_incomplete(result, run, report)

    def test_claude_finder_proves_and_codex_verifier_does_not(self):
        self.tools([("cat config.py", CONFIG)], claude=False)
        result, run, report = self.review("--finder", "claude:sonnet", "--no-open-finder", "--single-turn",
                                          "--verify-max", "1")
        finder = self.finder(run, "claude")
        self.assertEqual((finder["status"], self.evidence(finder)["needed"]), ("ok", 3))
        self.assertGreaterEqual(finder["read_evidence"]["hits"], 3)
        check, = self.checks(run)
        self.assertEqual(check["family"], "codex")
        self.assertEqual(check["status"], "unconfirmed", check)
        self.assertNotIn("verdict", check)  # its answer was CONFIRMED
        self.assertEqual(self.evidence(check)["hits"], 0)
        self.assertIn("**Check failed:**", report)
        self.assert_incomplete(result, run, report)


class InstallGrant(unittest.TestCase):
    """Linux: a recognised release folder or npm platform package is readable as a folder, unless it is or
    holds a Codex home or account data; then only the resolved executable is."""

    @classmethod
    def setUpClass(cls):
        cls.rv = load_review_verify()

    def grants(self, home, codex_bin, codex_home=None, root=None):
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CODEX_BIN": str(codex_bin)}
        if codex_home:
            env["CODEX_HOME"] = str(codex_home)
        with patch.dict(os.environ, env, clear=True), patch.object(self.rv.processes, "MAC", False), \
                patch("platform.machine", return_value="x86_64"):
            return self.rv.codex_permissions("finder", root / "repo", root / "scratch", [])[-1]

    def executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return path

    def assert_only_binary(self, config, binary, folder, root):
        self.assertIn(f'"{binary}"="read"', config)
        for path in [folder, *folder.parents]:
            if path == root.parent:
                break
            self.assertNotIn(f'"{path}"=', config)

    def release(self, root, name="0.179.0-x86_64-unknown-linux-musl", parent="releases"):
        folder = root / "opt" / parent / name
        return folder, self.executable(folder / "bin/codex")

    def test_clean_release_folder_is_granted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder, binary = self.release(root)
            (root / "home").mkdir()
            self.assertIn(f'"{folder}"="read"', self.grants(root / "home", binary, root=root))

    def test_release_folder_holding_account_data_is_not_granted(self):
        cases = {
            "auth.json": lambda f: (f / "auth.json").write_text("{}"),
            "sessions": lambda f: (f / "sessions/2026").mkdir(parents=True),
            "config": lambda f: (f / "config").write_text("model = 'x'\n"),
            "nested config.toml": lambda f: ((f / "share/deep").mkdir(parents=True),
                                             (f / "share/deep/config.toml").write_text("")),
        }
        for name, plant in cases.items():
            with self.subTest(sensitive=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                folder, binary = self.release(root)
                plant(folder)
                (root / "home").mkdir()
                self.assert_only_binary(self.grants(root / "home", binary, root=root), binary, folder, root)

    def test_release_folder_that_is_or_holds_a_codex_home_is_not_granted(self):
        for name in ("home is the release", "home inside the release", "CODEX_HOME inside the release"):
            with self.subTest(layout=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                folder, binary = self.release(root)
                codex_home = None
                if name == "home is the release":
                    home = folder
                elif name == "home inside the release":
                    home = folder / "users/someone"
                else:
                    home, codex_home = root / "home", folder / "state"
                    codex_home.mkdir()
                (home / ".codex").mkdir(parents=True, exist_ok=True)
                config = self.grants(home, binary, codex_home=codex_home, root=root)
                self.assert_only_binary(config, binary, folder, root)
                self.assertNotIn(f'"{home / ".codex"}"=', config)

    def test_unrecognised_folders_are_not_granted(self):
        for parent, name in (("releases", "latest"), ("versions", "0.179.0-x86_64-unknown-linux-musl"),
                             ("releases", "0.179.0")):
            with self.subTest(folder=f"{parent}/{name}"), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                folder, binary = self.release(root, name=name, parent=parent)
                (root / "home").mkdir()
                self.assert_only_binary(self.grants(root / "home", binary, root=root), binary, folder, root)

    def npm(self, root):
        package = root / "lib/node_modules/@openai/codex"
        native = package.with_name("codex-linux-x64")
        launcher = self.executable(package / "bin/codex.js")
        binary = self.executable(native / "vendor/x86_64-unknown-linux-musl/bin/codex")
        for path in (package, native):
            (path / "package.json").write_text('{"name": "@openai/codex"}')
        return launcher, native, binary

    def test_npm_platform_package_holding_configuration_is_not_granted(self):
        cases = {
            "clean": None,
            "config.toml": lambda n: (n / "config.toml").write_text(""),
            "config": lambda n: ((n / "vendor/etc").mkdir(parents=True), (n / "vendor/etc/config").write_text("")),
        }
        for name, plant in cases.items():
            with self.subTest(sensitive=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                launcher, native, binary = self.npm(root)
                (root / "home").mkdir()
                if plant:
                    plant(native)
                config = self.grants(root / "home", launcher, root=root)
                if plant is None:
                    self.assertIn(f'"{native}"="read"', config)
                else:
                    self.assert_only_binary(config, binary, native, root)


if __name__ == "__main__":
    unittest.main()
