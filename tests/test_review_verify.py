#!/usr/bin/env python3
"""Run with /usr/bin/python3 tests/test_review_verify.py (also supports newer Python).

Parsing, grouping, prompts and the report from fixtures, then whole runs against tests/fake-review-agents.py
standing in for codex-job and claude: no account, allowance or network. All repos are temporary.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
FAKE = ROOT / "tests/fake-review-agents.py"
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "scripts"))


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


rv = load("review_verify", ROOT / "scripts/review-verify")


def finding(finder, path, start=None, end=None, kind="bug", title="t", claim="c", severity="medium", family="codex"):
    return {"finder": finder, "family": family, "kind": kind,
            "locations": [{"path": path, "start_line": start, "end_line": end or start}],
            "title": title, "claim": claim, "severity": severity, "out_of_scope": False}


class SpecTests(unittest.TestCase):
    def test_linux_npm_codex_profile_reads_only_the_platform_package_or_binary(self):
        for layout in ("adjacent dependency", "nested dependency", "bundled"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as folder:
                home = Path(folder).resolve()
                prefix = home / ".nvm/versions/node/current"
                modules = prefix / "lib/node_modules"
                package = modules / "@openai/codex"
                launcher = package / "bin/codex.js"
                launcher.parent.mkdir(parents=True)
                launcher.write_text("#!/usr/bin/env node\n")
                launcher.chmod(0o755)
                (package / "package.json").write_text('{"name": "@openai/codex"}')
                link = prefix / "bin/codex"
                link.parent.mkdir()
                link.symlink_to(launcher)

                if layout == "bundled":
                    native = package
                else:
                    dependencies = modules if layout == "adjacent dependency" else package / "node_modules"
                    native = dependencies / "@openai/codex-linux-x64"
                    native.mkdir(parents=True)
                    (native / "package.json").write_text('{"name": "@openai/codex"}')
                vendor = native / "vendor"
                bundle = vendor / "x86_64-unknown-linux-musl"
                binary = bundle / "bin/codex"
                binary.parent.mkdir(parents=True)
                binary.write_text("#!/bin/sh\n")
                binary.chmod(0o755)
                (bundle / "codex-package.json").write_text("{}")
                (bundle / "codex-path").mkdir()
                (bundle / "codex-path/rg").touch()
                wrong = vendor / "aarch64-unknown-linux-musl"
                (wrong / "bin").mkdir(parents=True)
                (wrong / "bin/codex").touch()

                env = {"HOME": str(home), "PATH": str(link.parent)}
                args = ("finder", home / "repo", home / "scratch", [])
                with patch.dict(os.environ, env, clear=True), patch("platform.machine", return_value="x86_64"):
                    with patch.object(rv.processes, "MAC", False):
                        config = rv.codex_permissions(*args)[-1]
                    with patch.object(rv.processes, "MAC", True):
                        mac_config = rv.codex_permissions(*args)[-1]
                allowed = binary if layout == "bundled" else native
                self.assertIn(f'"{allowed}"="read"', config)
                for path in (prefix, modules, package, bundle, vendor, wrong, launcher):
                    self.assertNotIn(f'"{path}"=', config)
                self.assertNotIn(f'"{allowed}"=', mac_config)
                with patch.dict(os.environ, dict(env, CODEX_BIN=str(binary)), clear=True), \
                        patch.object(rv.processes, "MAC", False), patch("platform.machine", return_value="x86_64"):
                    self.assertIn(f'"{allowed}"="read"', rv.codex_permissions(*args)[-1])

    def test_linux_codex_profile_reads_the_resolved_installation(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            local_bin = home / ".local/bin"
            local_bin.mkdir(parents=True)
            releases = home / ".codex/packages/standalone/releases"
            release = releases / "0.179.0-x86_64-unknown-linux-musl"
            binary = release / "bin/codex"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
            (local_bin / "codex").symlink_to(binary)
            env = {"HOME": str(home), "PATH": str(local_bin), "CODEX_BIN": str(local_bin / "codex")}
            with patch.dict(os.environ, env, clear=True), patch.object(rv.processes, "MAC", False):
                args = ("finder", home / "repo", home / "scratch", [])
                config = rv.codex_permissions(*args)[-1]
                self.assertIn(f'"{release}"="read"', config)
                for path in (releases, releases.parent, home / ".codex"):
                    self.assertNotIn(f'"{path}"=', config)

    def test_codex_reexec_hint_matches_the_install_grant(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            release = root / "install: package/releases/0.179.0-x86_64-unknown-linux-musl"
            binary = release / "bin/codex"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
            env = {"HOME": str(root), "PATH": "/usr/bin:/bin", "CODEX_BIN": str(binary)}
            with patch.dict(os.environ, env, clear=True), patch.object(rv.processes, "MAC", False):
                exe, install = rv.codex_review_install()
            self.assertEqual((exe, install), (binary, release))
            helper = release / "bin/rg"
            sibling = release.with_name(release.name + "-older") / "bin/codex"
            link = release / "bin/other"
            link.symlink_to(sibling)
            for target, grant, expected in ((helper, install, True), (sibling, install, False),
                                            (link, install, False), (install, install, False),
                                            (helper, helper, True), (helper, exe, False),
                                            (exe / "nested", exe, False), (exe, exe, True), ("codex", install, False)):
                with self.subTest(target=target, grant=grant):
                    hint = f"command failed\nbwrap: execvp {target}: No such file or directory"
                    self.assertEqual(rv.codex_reexec_hint(hint, exe, grant), expected)

    def test_linux_codex_does_not_grant_an_install_folder_with_account_data(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            home = root / "home"
            release = root / "releases/0.179.0-x86_64-unknown-linux-musl"
            codex_home = home / ".codex"
            package = root / "node_modules/@openai/codex"
            native = package.with_name("codex-linux-x64")
            launcher = package / "bin/codex.js"
            for path in (launcher, native / "vendor/x86_64-unknown-linux-musl/bin/codex",
                         release / "bin/codex", codex_home / "bin/codex"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("#!/bin/sh\n")
                path.chmod(0o755)
            for path in (package, native):
                (path / "package.json").write_text("{}")
            (codex_home / "codex-package.json").write_text("{}")
            for path, sensitive in ((codex_home, codex_home), (release, release / "config.toml"),
                                    (native, native / "nested/auth.json"), (native, native / "sessions")):
                if sensitive != codex_home:
                    sensitive.parent.mkdir(parents=True, exist_ok=True)
                    sensitive.touch()
                binary = next(path.glob("**/bin/codex"))
                selected = launcher if path == native else binary
                env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CODEX_BIN": str(selected)}
                with self.subTest(sensitive=sensitive.name), patch.dict(os.environ, env, clear=True), \
                        patch.object(rv.processes, "MAC", False), patch("platform.machine", return_value="x86_64"):
                    config = rv.codex_permissions("finder", root / "repo", root / "scratch", [])[-1]
                    self.assertIn(f'"{binary}"="read"', config)
                    self.assertNotIn(f'"{path}"=', config)
                if sensitive != codex_home:
                    sensitive.unlink()
            bundle = native / "vendor/x86_64-unknown-linux-musl"
            shutil.rmtree(bundle)
            bundle.symlink_to(codex_home, target_is_directory=True)
            env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "CODEX_BIN": str(launcher)}
            with patch.dict(os.environ, env, clear=True), patch.object(rv.processes, "MAC", False), \
                    patch("platform.machine", return_value="x86_64"):
                config = rv.codex_permissions("finder", root / "repo", root / "scratch", [])[-1]
                self.assertIn(f'"{codex_home / "bin/codex"}"="read"', config)
                self.assertNotIn(f'"{codex_home}"=', config)
                self.assertNotIn(f'"{native}"=', config)

    def test_codex_job_subprocess_timeout_exceeds_startup_ack(self):
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            from aresx.cli import STARTUP_ACK_TIMEOUT

        self.assertGreater(rv.CODEX_JOB_START_TIMEOUT, STARTUP_ACK_TIMEOUT)

    def test_finder_spec_with_focus_containing_colons(self):
        spec = rv.parse_spec("codex:gpt-6.2-sol:high:bugs in retry: the backoff path")
        self.assertEqual(spec, {"family": "codex", "model": "gpt-6.2-sol", "effort": "high",
                                "focus": "bugs in retry: the backoff path"})

    def test_empty_effort_and_verifier_spec(self):
        self.assertEqual(rv.parse_spec("claude:opus::security")["effort"], None)
        self.assertEqual(rv.parse_spec("claude:opus::security")["focus"], "security")
        self.assertEqual(rv.parse_spec("gpt-6.2-sol:xhigh", "codex"),
                         {"family": "codex", "model": "gpt-6.2-sol", "effort": "xhigh", "focus": None})
        for bad in ("gemini:pro", "codex", "codex::high", "codex:m:Hi gh"):
            with self.assertRaises(rv.SetupError):
                rv.parse_spec(bad)

    def test_builder_specs(self):
        self.assertEqual(rv.parse_builders(["Codex:GPT-6.2-sol:High", "claude:opus", "codex:gpt-6.2-sol:high"]),
                         [{"family": "codex", "model": "gpt-6.2-sol", "effort": "high"},
                          {"family": "claude", "model": "opus", "effort": None}])
        self.assertEqual(rv.parse_builders([]), [])
        for bad in ("gemini:pro", "codex", "codex::high", "codex:m:high:focus", "claude:Opus 5", "claude:opus:x y"):
            with self.subTest(bad), self.assertRaises(rv.SetupError):
                rv.parse_builders([bad])

    def test_default_codex_job_comes_from_the_plugin(self):
        env = {k: v for k, v in os.environ.items() if k != "REVIEW_VERIFY_CODEX_JOB"}
        with patch.dict(os.environ, env, clear=True), patch.object(rv.shutil, "which", return_value="/elsewhere/codex-job"):
            runner = rv.Runner({"folder": "."}, rv.arguments(["--range", "main..HEAD"]))
        self.assertEqual(runner.codex_job, [*rv.processes.PYTHON, str(ROOT / "scripts/codex-job")])

    def test_claude_reviewers_refuse_paths_with_pattern_characters(self):
        # The paths go into a Claude reviewer's rules, where these characters are patterns: refuse before any agent.
        args = rv.arguments(["--range", "main..HEAD"])
        good = {"folder": "/runs/one", "git_common_dir": "/runs/one/review.git", "source_objects": "/src/.git/objects",
                "source_git_dir": "/src/.git"}
        with patch.object(rv.shutil, "which", return_value="/bin/claude"):
            rv.preflight(rv.Runner(good, args), False, True)
            for key, bad in (("source_git_dir", "/src (1)/.git"), ("source_objects", "/src[1]/.git/objects"),
                             ("git_common_dir", "/runs/{one}/review.git"), ("folder", "/runs/one*")):
                with self.subTest(key), self.assertRaisesRegex(rv.SetupError, "Claude reviewers need paths without"):
                    rv.preflight(rv.Runner(dict(good, **{key: bad}), args), False, True)
            rv.preflight(rv.Runner(dict(good, source_git_dir="/src (1)/.git"), args), False, False)  # no Claude agent
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": "/home/config (1)"}), \
                    self.assertRaisesRegex(rv.SetupError, r"Claude reviewers need paths without.*config \(1\)/git"):
                rv.preflight(rv.Runner(good, args), False, True)  # its git configuration is in the rules too

    def test_open_finder_is_added_unless_switched_off(self):
        default = rv.plan_finders(None, rv.DEFAULT_OPEN_FINDER, False)
        self.assertEqual([f["family"] for f in default], ["codex", "claude"])
        self.assertTrue(all(f["open"] and not f["added_as_open"] for f in default))
        focused = rv.plan_finders(["claude:opus:high:the design of X"], "codex:gpt-6.2-sol:high", False)
        self.assertEqual(len(focused), 2)
        self.assertEqual((focused[1]["open"], focused[1]["added_as_open"], focused[1]["name"]), (True, True, "f2"))
        self.assertEqual(len(rv.plan_finders(["claude:opus:high:X"], rv.DEFAULT_OPEN_FINDER, True)), 1)
        mixed = rv.plan_finders(["claude:opus::X", "codex:gpt-6.2-sol"], rv.DEFAULT_OPEN_FINDER, False)
        self.assertEqual(len(mixed), 2)
        with self.assertRaises(rv.SetupError):
            rv.plan_finders(["claude:opus::X"], "codex:m:high:a focus", False)

    def test_history_adds_a_recurrence_finder(self):
        finders = rv.plan_finders(None, rv.DEFAULT_OPEN_FINDER, False, "codex:gpt-6.2-sol:high")
        self.assertEqual([(f["name"], f["open"], f["history"]) for f in finders],
                         [("f1", True, False), ("f2", True, False), ("f3", False, True)])
        focused = rv.plan_finders(["claude:opus::X"], rv.DEFAULT_OPEN_FINDER, False, "claude:sonnet")
        self.assertEqual([f["added_as_open"] for f in focused], [False, True, False])
        with self.assertRaises(rv.SetupError):
            rv.plan_finders(None, rv.DEFAULT_OPEN_FINDER, False, "codex:m:high:focus")


class ParsingTests(unittest.TestCase):
    def test_extract_json_forms(self):
        self.assertEqual(rv.extract_json('{"findings": []}', "findings"), {"findings": []})
        fenced = 'Here you go:\n```json\n{"findings": [{"a": {"b": 1}}]}\n```\nDone.'
        self.assertEqual(rv.extract_json(fenced, "findings"), {"findings": [{"a": {"b": 1}}]})
        two = 'Draft {"verdict": "UNSURE"} then final {"verdict": "CONFIRMED", "x": "{not json"}'
        self.assertEqual(rv.extract_json(two, "verdict")["verdict"], "CONFIRMED")
        for text in ("", "no json here", '{"other": 1}', '{"findings": [1, }'):
            with self.assertRaises(rv.ParseError):
                rv.extract_json(text, "findings")

    def test_locations(self):
        n = rv.normalize_location
        self.assertEqual(n("src/a.py:12-18"), {"path": "src/a.py", "start_line": 12, "end_line": 18})
        self.assertEqual(n("`./src/a.py:7`"), {"path": "src/a.py", "start_line": 7, "end_line": 7})
        self.assertEqual(n("src/a.py#L5-L9"), {"path": "src/a.py", "start_line": 5, "end_line": 9})
        self.assertEqual(n({"path": "/wt/src/a.py", "line": 3}, "/wt"),
                         {"path": "src/a.py", "start_line": 3, "end_line": 3})
        self.assertEqual(n({"file": "a.py", "start_line": 9, "end_line": 4}),
                         {"path": "a.py", "start_line": 9, "end_line": 9})
        self.assertEqual(n({"path": "a.py", "start_line": 0}), {"path": "a.py", "start_line": None,
                                                                 "end_line": None})
        self.assertEqual(n({"path": "a.py:3", "start_line": 10})["start_line"], 10)  # explicit lines win
        for bad in ({}, {"path": " "}, 5, {"path": "./"}):
            with self.assertRaises(rv.ParseError):
                n(bad)
        self.assertEqual(rv.format_location(n("a.py")), "a.py")
        self.assertEqual(rv.format_location(n("a.py:4")), "a.py:4")
        self.assertEqual(rv.format_location(n("a.py:4-6")), "a.py:4-6")

    def test_findings_are_validated_and_normalized(self):
        data = {"findings": [
            {"kind": "Correctness", "location": "a.py:3", "title": " Off by one ", "claim": "Drops the last item.",
             "severity": "Major"},
            {"kind": "weird", "locations": [{"path": "b.py"}], "title": "T", "description": "D",
             "severity": "nit", "out_of_scope": True},
            {"kind": "bug", "locations": [], "title": "No place", "claim": "x", "severity": "low"},
            {"kind": "bug", "locations": ["a.py"], "title": "", "claim": "x", "severity": "low"},
            {"kind": "bug", "locations": ["a.py"], "title": "T", "claim": "x", "severity": "huge"},
            "not an object",
        ]}
        findings, problems = rv.parse_findings(data, "f1", "codex")
        self.assertEqual(len(findings), 2)
        self.assertEqual((findings[0]["kind"], findings[0]["severity"], findings[0]["title"]),
                         ("bug", "high", "Off by one"))
        self.assertEqual((findings[1]["kind"], findings[1]["severity"], findings[1]["claim"],
                          findings[1]["out_of_scope"]), ("other", "info", "D", True))
        self.assertEqual(len(problems), 4)
        self.assertIn("item 3: no location", problems)
        self.assertEqual(rv.parse_findings([], "f1", "codex"), ([], []))  # a bare list is accepted
        with self.assertRaises(rv.ParseError):
            rv.parse_findings({"items": []}, "f1", "codex")

    def test_long_claims_are_cut(self):
        item = {"kind": "bug", "locations": ["a.py"], "title": "x" * 500, "claim": "y" * 5000, "severity": "low"}
        f = rv.finding_from(item, "f1", "codex")
        self.assertEqual((len(f["title"]), len(f["claim"])), (rv.TITLE_MAX, rv.CLAIM_MAX))
        self.assertTrue(all(f[key].endswith(" [truncated]") for key in ("title", "claim")))

    def test_verdicts(self):
        v = rv.parse_verdict({"verdict": "not an issue", "summary": "Handled.", "likelihood": "Very low",
                              "other_issues": ["a.py:1 odd", {"location": {"path": "b.py", "line": 2}, "note": "n"},
                                               {"note": ""}],
                              "evidence": ["$ python3 -c 'print(1)'", "1"], "spotted_in_first_pass": "yes"},
                             strict=True)
        self.assertEqual((v["verdict"], v["severity"], v["likelihood"]), ("NOT-AN-ISSUE", "info", "very-low"))
        self.assertEqual(v["other_issues"], ["a.py:1 odd", "b.py:2: n"])
        self.assertEqual((v["evidence"], v["spotted_in_first_pass"]), ("$ python3 -c 'print(1)'\n1", None))
        self.assertEqual(rv.parse_verdict({"verdict": "different_issue", "summary": "s", "severity": "minor"})
                         ["verdict"], "DIFFERENT-ISSUE")
        for bad in ({"verdict": "MAYBE", "summary": "s"}, {"verdict": "CONFIRMED"}, []):
            with self.assertRaises(rv.ParseError):
                rv.parse_verdict(bad)

    def test_a_rebuttal_needs_evidence(self):
        argued = {"verdict": "NOT-AN-ISSUE", "severity": "info", "summary": "The caller surely checks this first.",
                  "evidence": "It is clearly handled upstream, as any reader can see."}
        with self.assertRaises(rv.ParseError):
            rv.parse_verdict(argued, strict=True)  # first answer: asked again
        v = rv.parse_verdict(argued)  # after the retry: it stands as UNSURE
        self.assertEqual(v["verdict"], "UNSURE")
        self.assertIsNone(v["severity"])
        self.assertIn("without evidence", v["note"])
        for evidence in ("src/app.py:41: if not token: return", "$ pytest -q tests/test_a.py\n3 passed",
                         ">>> parse('')\nNone", "scripts/review-verify:228: return bool(matches)", "Makefile:3: build:"):
            self.assertTrue(rv.has_evidence(evidence), evidence)
        for evidence in ("$ pytest -q", "$ pytest\n$ other", "```sh\n$ pytest\n```",
                         "README.md:0: text", "example.com:443", "calc.py:3 is fine"):
            self.assertFalse(rv.has_evidence(evidence), evidence)
        self.assertEqual(rv.parse_verdict(dict(argued, evidence="lib/x.ts:7: guard()"))["verdict"], "NOT-AN-ISSUE")
        self.assertEqual(rv.parse_verdict({"verdict": "CONFIRMED", "summary": "s"}, strict=True)["note"], "")


class ClaudeResultTests(unittest.TestCase):
    """A headless Claude run can print several results: its answer's, and those of turns it takes by itself after it."""

    ANSWER = {"type": "result", "subtype": "success", "is_error": False, "result": '{"verdict": "UNSURE"}',
              "total_cost_usd": 0.5, "usage": {"input_tokens": 20, "cache_read_input_tokens": 7, "output_tokens": 10}}
    OWN = {"type": "result", "subtype": "success", "is_error": False, "result": "The command has finished.",
           "origin": {"kind": "task-notification", "runId": "run"}, "total_cost_usd": 0.75,
           "usage": {"input_tokens": 1, "output_tokens": 2}}
    FAILED = dict(OWN, is_error=True, result="API Error: overloaded")

    def read(self, *results):
        return rv.claude_turn_result("\n".join(map(json.dumps, results)), rv.ToolResults())

    def test_the_answer_is_found_before_and_after_other_text(self):
        for results in ([self.ANSWER], [self.ANSWER, self.OWN],
                        [dict(self.ANSWER, result="Waiting for it."), dict(self.OWN, result=self.ANSWER["result"])]):
            data = self.read(*results)
            self.assertEqual(rv.extract_json(data["result"], "verdict"), {"verdict": "UNSURE"})
            self.assertEqual(data["result"], "\n\n".join(r["result"] for r in results))
        revised = self.read(self.ANSWER, dict(self.OWN, result='{"verdict": "CONFIRMED"}'))
        self.assertEqual(rv.extract_json(revised["result"], "verdict"), {"verdict": "CONFIRMED"})
        self.assertEqual(self.read(self.ANSWER, dict(self.OWN, result=""), self.OWN)["result"],
                         self.ANSWER["result"] + "\n\nThe command has finished.")  # nothing for the empty one

    def test_a_failed_turn_of_claudes_own_leaves_the_answer_alone(self):
        for text in ('{"verdict": "CONFIRMED"}', "API Error: overloaded"):
            failed = dict(self.FAILED, result=text)
            for results in ([self.ANSWER, failed], [self.ANSWER, failed, self.OWN]):
                with self.subTest(text=text, results=len(results)):
                    data = self.read(*results)
                    self.assertEqual(rv.extract_json(data["result"], "verdict"), {"verdict": "UNSURE"})
                    self.assertNotIn(text, data["result"])
                    self.assertIn(text, data["printed"])
        # Without an answer before it, its text says why there is none.
        self.assertEqual(self.read(self.FAILED)["result"], "API Error: overloaded")

    def test_tokens_and_denials_add_up_and_the_cost_is_the_last(self):
        first, second = {"tool_name": "Bash", "tool_use_id": "1"}, {"tool_name": "Edit", "tool_use_id": "2"}
        data = self.read(dict(self.ANSWER, permission_denials=[first]), dict(self.OWN, permission_denials=[second]))
        self.assertEqual(data["usage"], {"input_tokens": 21, "cache_creation_input_tokens": 0,
                                         "cache_read_input_tokens": 7, "output_tokens": 12})
        self.assertEqual((data["permission_denials"], data["total_cost_usd"]), ([first, second], 0.75))
        # One result without its use makes the sum unknown, not too small.
        self.assertIsNone(self.read(self.ANSWER, {k: v for k, v in self.OWN.items() if k != "usage"})["usage"])

    def test_a_failure_counts_unless_an_answer_came_before_claudes_own_turn(self):
        def outcome(*results):
            data = self.read(*results)
            return rv.claude_failed(data), data["own_failure"]

        self.assertEqual(outcome(self.ANSWER, self.OWN), (False, None))
        self.assertEqual(outcome(self.ANSWER, self.FAILED), (False, "API Error: overloaded"))
        self.assertEqual(outcome(self.ANSWER, self.FAILED, self.OWN), (False, None))
        failed_answer = dict(self.ANSWER, is_error=True, result="API Error: overloaded")
        for results in ([failed_answer], [failed_answer, self.FAILED], [dict(self.ANSWER, result=""), self.FAILED],
                        [self.ANSWER, dict(failed_answer, subtype="error_during_execution")]):
            self.assertEqual(outcome(*results), (True, None))


class GroupingTests(unittest.TestCase):
    def test_duplicates_across_finders_merge(self):
        a = finding("f1", "calc.py", 2, 3, title="Average divides by the wrong count",
                    claim="average() divides the sum by len(xs) - 1, so every average is too large.")
        b = finding("f2", "calc.py", 3, family="claude", severity="high", title="Average uses the wrong divisor",
                    claim="average divides by len(xs) - 1, which overstates the average of every list.")
        groups = rv.group_findings([a, b])
        self.assertEqual(len(groups), 1)
        self.assertEqual((groups[0]["raised_by"], groups[0]["severity"]), (["f1", "f2"], "high"))
        self.assertIs(groups[0]["members"][0], b)  # the most severe member leads

    def test_paraphrases_merge_but_distinct_claims_stay_separate(self):
        """Two descriptions of the same bug merge. Two different claims
        about one function stay apart, so a false claim can't hide a different one."""
        same = [finding("f1", "pager.py", 8, 9, severity="high", title="Pagination drops the final partial page",
                        claim="Floor division omits the final page whenever the item count is not a multiple of the "
                              "page size. A nonempty input shorter than one page returns no items, violating the "
                              "documented guarantee that every item appears exactly once."),
                finding("f2", "pager.py", 8, 9, severity="high", title="paginate drops trailing partial page",
                        claim="The change replaced ceiling division with floor division. Items left over after the "
                              "last full page are silently dropped. For example, paginate([1,2,3], 2) returns "
                              "[[1,2]] and loses 3. This breaks the documented rule that every item lands on exactly "
                              "one page.")]
        self.assertEqual(len(rv.group_findings(same)), 1)
        different = [finding("x1", "pager.py", 12, 16, severity="high", title="parse_port crashes on empty input",
                             claim="parse_port('') calls int('') and raises ValueError instead of returning None, so "
                                   "an unset port crashes startup."),
                     finding("f2", "pager.py", 14, 19, severity="low", title="parse_port edge cases",
                             claim="A non-string input such as an int has no .strip(), so it raises AttributeError "
                                   "instead of ValueError. Non-numeric text raises int()'s generic ValueError.")]
        self.assertEqual(len(rv.group_findings(different)), 2)

    def test_kept_apart(self):
        base = finding("f1", "a.py", 10, 12, title="Retry loop never ends", claim="The retry loop has no limit.")
        cases = {
            "same finder": finding("f1", "a.py", 10, 12, title="Retry loop never ends", claim="No limit."),
            "other file": finding("f2", "b.py", 10, 12, title="Retry loop never ends", claim="No limit."),
            "far lines": finding("f2", "a.py", 40, 41, title="Retry loop never ends", claim="No limit."),
            "other problem": finding("f2", "a.py", 11, kind="security", title="Token logged in plain text",
                                     claim="The auth header is written to the debug log."),
        }
        for name, other in cases.items():
            with self.subTest(name):
                self.assertEqual(len(rv.group_findings([base, other])), 2)

    def test_equal_titles_do_not_merge_different_claims(self):
        issues = [finding("f1", "handler.py", 10, title="Missing request validation",
                          claim="A missing field crashes the handler."),
                  finding("f2", "handler.py", 10, title="Missing request validation",
                          claim="Oversized input exhausts memory.")]
        self.assertEqual(len(rv.group_findings(issues)), 2)

    def test_file_level_and_kind_rules(self):
        a = finding("f1", "a.py", kind="tests", title="No tests for retry backoff",
                    claim="The retry backoff has no tests.")
        b = finding("f2", "a.py", kind="tests", title="Missing tests for the retry backoff",
                    claim="Backoff timing is untested.")
        self.assertEqual(len(rv.group_findings([a, b])), 1)
        c = finding("f2", "a.py", kind="docs", title="Missing tests for the retry backoff",
                    claim="Backoff timing is untested.")
        self.assertEqual(len(rv.group_findings([a, c])), 2)

    def findings_for_select(self):
        return rv.group_findings([
            finding("f1", "a.py", 1, severity="low", title="one thing", claim="alpha"),
            finding("f1", "b.py", 1, severity="critical", title="two thing", claim="beta"),
            finding("f1", "d.py", 1, severity="medium", title="solo", claim="epsilon"),
            finding("f1", "c.py", 1, severity="medium", title="shared problem here", claim="gamma delta"),
            finding("f2", "c.py", 1, severity="medium", title="shared problem here", claim="gamma delta"),
        ])

    def test_select_material_findings_by_severity_only(self):
        selected = rv.select(self.findings_for_select(), 2)
        # c.py was raised by two finders, d.py by one: agreement is no vote, so d.py keeps its place.
        self.assertEqual([g["members"][0]["locations"][0]["path"] for g in selected],
                         ["b.py", "d.py", "c.py", "a.py"])
        self.assertEqual([g["id"] for g in selected], [1, 2, 3, 4])
        self.assertEqual([g["selected"] for g in selected], [True, True, False, False])
        self.assertEqual([g["skipped"] for g in selected], [None, None, "over the cap", "below the bar"])
        everything = rv.select(self.findings_for_select(), 10, "info")
        self.assertTrue(all(g["selected"] for g in everything))

    def test_verifier_family(self):
        group = {"members": [finding("f1", "a.py", family="codex")]}
        self.assertEqual(rv.verifier_family(group, "other"), "claude")
        group["members"][0]["family"] = "claude"
        self.assertEqual(rv.verifier_family(group, "other"), "codex")
        group["members"][0]["family"] = None
        self.assertEqual(rv.verifier_family(group, "other"), "codex")
        self.assertEqual(rv.verifier_family(group, "claude"), "claude")


def plan_fixture(**extra):
    plan = {"base": "a" * 40, "head": "b" * 40, "change": {"shortstat": "1 file changed", "commits": 1},
            "scope_text": "SCOPE-SECRET: only the parser matters", "context": [
                {"path": "docs/DESIGN.md", "source": "docs/DESIGN.md", "copy": None},
                {"path": ".review-context/1-brief.md", "source": "/notes/brief.md", "copy": "/x"}]}
    plan.update(extra)
    return plan


class PromptTests(unittest.TestCase):
    def test_finder_prompts(self):
        plan = plan_fixture()
        focused = rv.finder_prompt(plan, {"focus": "FOCUS-TEXT: the retry logic", "open": False, "history": False})
        self.assertIn('"""\nFOCUS-TEXT: the retry logic\n"""', focused)
        self.assertIn("SCOPE-SECRET", focused)
        self.assertIn("docs/DESIGN.md", focused)
        self.assertNotIn("not limited", focused)
        open_finder = {"focus": None, "open": True, "history": False}
        open_prompt = rv.finder_prompt(plan, open_finder)
        self.assertIn("not limited by these notes", open_prompt)
        self.assertIn("anything that matters", open_prompt)
        self.assertNotIn("Scope notes", rv.finder_prompt(plan_fixture(scope_text=""), open_finder))
        recurrence = rv.finder_prompt(plan_fixture(history_text="HISTORY: races in the queue"),
                                      {"focus": None, "open": False, "history": True})
        self.assertIn("Recurrence hunt", recurrence)
        self.assertIn("HISTORY: races in the queue", recurrence)
        self.assertNotIn("not limited", recurrence)
        for text in (focused, open_prompt, recurrence):
            self.assertEqual(text.count("Don't leave commands running in the background"), 1)

    def test_verifier_prompts_hide_the_finder_side(self):
        plan = plan_fixture()
        f = finding("f2", "calc.py", 3, title="Average uses the wrong divisor", claim="CLAIM-TEXT", severity="high")
        first = rv.verifier_first_prompt(plan, f)
        second = rv.verifier_claim_prompt(f)
        single = rv.verifier_single_prompt(plan, f)
        self.assertNotIn("CLAIM-TEXT", first)
        self.assertIn("`calc.py:3`", first)
        for text in (second, single):
            self.assertIn("CLAIM-TEXT", text)
            self.assertIn("often", text)
            self.assertIn("hypothesis", text)
        for text in (first, second, single):
            for hidden in ("SCOPE-SECRET", "FOCUS", "f2", "finders", "raised"):
                self.assertNotIn(hidden, text)
        for text in (first, single):
            self.assertIn("docs/DESIGN.md", text)
            self.assertIn("on purpose", text)
        for text in (first, second, single):
            self.assertEqual(text.count("Don't leave commands running in the background"), 1)
        self.assertIn("spotted_in_first_pass: true if", second)
        self.assertIn("spotted_in_first_pass: null", single)


def run_fixture(status="complete", open_finder=True):
    def group(gid, verdict, severity="high", likelihood="medium", title=None, members=None, status="ok"):
        f = finding("f1", f"m{gid}.py", gid, title=title or f"title {gid}", claim=f"claim {gid}",
                    severity=severity)
        v = {"verifier": f"v{gid}", "family": "claude", "model": "opus", "effort": "high", "status": status,
             "error": None if status == "ok" else "timed out after 1800s"}
        if status == "ok":
            v.update(verdict=verdict, summary=f"summary {gid}", evidence="ran it\n```\nout\n```",
                     likelihood=likelihood, likelihood_note="", severity=severity, spotted_in_first_pass=True,
                     other_issues=["m.py:1 nearby thing"])
        return {"id": gid, "members": members or [f], "raised_by": ["f1"], "severity": severity,
                "selected": True, "verification": v}

    groups = [group(1, "NOT-AN-ISSUE", severity="info"), group(2, "CONFIRMED", severity="medium"),
              group(3, "CONFIRMED", severity="critical"), group(4, "OVERSTATED", likelihood="very-low"),
              group(5, "UNSURE"), group(6, "DIFFERENT-ISSUE", likelihood="low"),
              group(7, None, status="failed")]
    groups.append({"id": 8, "members": [finding("f2", "z.py", 1, title="minor thing", family="claude")],
                   "raised_by": ["f2"], "severity": "low", "selected": False, "verification": None,
                   "skipped": "below the bar"})
    finders = [{"name": "f1", "family": "codex", "model": "gpt-6.2-sol", "effort": "high", "focus": None,
                "history": False, "open": open_finder, "added_as_open": False, "status": "ok", "findings": 7,
                "problems": []},
               {"name": "f2", "family": "claude", "model": "opus", "effort": None, "history": False,
                "focus": 'the "retry" logic: backoff', "open": False, "added_as_open": False, "status": "ok",
                "findings": 1, "problems": ["item 2: no title"]},
               {"name": "f3", "family": "codex", "model": "gpt-6.2-sol", "effort": "high", "focus": None,
                "history": True, "open": False, "added_as_open": False, "status": "ok", "findings": 0,
                "problems": []}]
    if not open_finder:
        finders[0]["focus"] = "security"
    agents = [{"name": "f1", "role": "finder", "family": "codex", "model": "gpt-6.2-sol", "effort": "high",
               "id": "rv-x-f1", "turns": 1, "started": "2026-11-30T10:00:00+01:00",
               "ended": "2026-11-30T10:04:05+01:00", "tokens": {"input": 2500000, "cached": 1000000, "output": 20000,
                                                       "reasoning": 1}, "cost_usd": None, "status": "ok",
               "error": None},
              {"name": "v3", "role": "verifier", "family": "claude", "model": "opus", "effort": "high",
               "id": "uuid", "turns": 2, "started": "2026-11-30T10:05:00+01:00", "ended": None,
               "tokens": {"input": 5000, "cached": 4000, "output": 700},
               "cost_usd": 1.5, "status": "ok", "error": None},
              {"name": "v7", "role": "verifier", "family": "codex", "model": "gpt-6.2-sol", "effort": "high",
               "id": "rv-x-v7", "turns": 1, "started": None, "ended": None, "tokens": None, "cost_usd": None,
               "status": "failed",
               "error": "timed out after 1800s"}]
    return {"status": status, "repo": "/r", "repo_name": "toy", "what": "main..feature", "base": "a" * 40,
            "head": "b" * 40, "change": {"commits": 2, "shortstat": "1 file changed"}, "folder": "/run",
            "finders": finders, "scope_file": "/notes/scope.md",
            "context": [{"path": "docs/DESIGN.md", "source": "docs/DESIGN.md"}], "extra": [], "verify_max": 7,
            "verify_min": "medium", "history_file": "/notes/history.txt",
            "verifier_family": "other", "single_turn": False, "claude_billing": "subscription",
            "groups": groups, "agents": agents, "codex_weekly": {"before": 40, "after": 43}, "leftovers": []}


class ReportTests(unittest.TestCase):
    def test_sections_in_order(self):
        report = rv.build_report(run_fixture())
        heads = [line for line in report.splitlines() if line.startswith("## ")]
        self.assertEqual([h.split(" (")[0] for h in heads],
                         ["## Confirmed", "## Overstated", "## Different issue", "## Unsure", "## Not an issue",
                          "## Check failed or cancelled", "## For the owner: real but unlikely in practice",
                          "## Not checked: unverified claims", "## Finder answers that were dropped", "## Agents"])
        confirmed = report.index("## Confirmed")
        self.assertLess(report.index("#3 · critical", confirmed), report.index("#2 · medium", confirmed))
        self.assertIn("**Result:** 4 real findings (2 confirmed, 1 overstated, 1 different issue). "
                      "1 unsure, 1 not an issue, "
                      "1 not checked, 1 checks failed. Run status: complete.", report)
        self.assertIn("Overstated (real, with lower severity or likelihood)", report)
        self.assertIn("**Severity:** finder critical · verifier critical", report)
        self.assertIn(f"**Reviewed commit:** `{'b' * 40}`. Every verdict here holds for this commit only.", report)
        not_an_issue = report[report.index("## Not an issue"):report.index("## Check failed")]
        self.assertIn("**Evidence:**", not_an_issue)  # rejected findings keep their evidence

    def test_header_names_finders_word_for_word(self):
        report = rv.build_report(run_fixture())
        self.assertIn('f2 · claude opus · focus, word for word: "the "retry" logic: backoff"', report)
        self.assertIn("f1 · codex gpt-6.2-sol (effort high) · open: anything that matters · 7 findings", report)
        self.assertIn("f2 · claude opus · focus, word for word: \"the \"retry\" logic: backoff\" · 1 finding\n",
                      report)
        self.assertIn("(2 commits, 1 file changed)", report)
        self.assertIn("Open finder: on (f1).", report)
        self.assertIn("Scope notes supplied in finder prompts only: /notes/scope.md", report)
        self.assertIn("two turns", report)
        self.assertIn("f3 · codex gpt-6.2-sol (effort high) · recurrence: assumes each defect kind in "
                      "/notes/history.txt has come back", report)
        self.assertIn("only evidence decides a verdict", report)
        self.assertIn("in /r\n- Builder: not given (--builder)\n- Finders,", report)  # reports from before --builder
        built = run_fixture()
        built["builders"] = [{"family": "codex", "model": "gpt-6.2-sol", "effort": "high"},
                             {"family": "claude", "model": "opus", "effort": None}]
        self.assertIn("\n- Builder: codex gpt-6.2-sol (effort high), claude opus\n", rv.build_report(built))
        off = rv.build_report(run_fixture(open_finder=False))
        self.assertIn("**Open finder: OFF (--no-open-finder).", off)

    def test_owner_section_costs_and_details(self):
        report = rv.build_report(run_fixture())
        owner = report[report.index("## For the owner"):report.index("## Not checked")]
        self.assertIn("#4", owner)
        self.assertIn("#6", owner)
        self.assertNotIn("#5", owner)  # unsure is not "real"
        self.assertIn("````\nran it\n```\nout\n```\n````", report)  # evidence with a fence inside stays intact
        self.assertIn("  - m.py:1 nearby thing", report)
        self.assertIn("Claude $1.50 (list-price equivalent, billed to the subscription)", report)
        self.assertIn("Codex 2.50M in (1.00M cached) / 20k out, 1 agents unknown; Codex weekly limit 40% → 43%",
                      report)
        self.assertIn("**Check failed:** timed out after 1800s", report)
        self.assertIn("- #8 · low · below the bar · minor thing · `z.py:1` · raised by f2", report)
        self.assertIn("| f1 `rv-x-f1` | finder | codex gpt-6.2-sol (effort high) | 10:00:00–10:04:05 (4m 05s) |",
                      report)
        self.assertIn("| 10:05:00 | 2 |", report)
        self.assertIn("- f2: item 2: no title", report)

    def test_check_not_run_and_merged_members(self):
        run = run_fixture(status="interrupted")
        run["groups"][6]["verification"] = None
        merged = run["groups"][1]
        merged["members"].append(finding("f2", "m2.py", 2, title="same thing", claim="said differently"))
        merged["members"][1]["out_of_scope"] = True
        merged["raised_by"] = ["f1", "f2"]
        run["groups"][-1]["members"].append(dict(merged["members"][1], finder="f3"))
        report = rv.build_report(run)
        self.assertIn("**Check not run** (the run stopped first)", report)
        self.assertIn("raised by f1 (codex gpt-6.2-sol (effort high)), f2 (claude opus) (2 of 3)", report)
        self.assertIn("- **Grouped claim, unchecked** (f2 · medium · `m2.py:2`): same thing. said differently", report)
        self.assertIn("**Outside the stated scope**", report)
        unchecked = report[report.index("## Not checked"):]
        self.assertIn("f3 · medium · same thing · `m2.py:2`: said differently **Outside the stated scope.**", unchecked)
        self.assertIn("Run status: interrupted", report)


class PipelineTests(unittest.TestCase):
    """Whole runs with fake agents: worktrees, retries, failures, timeouts, interrupts, cleanup."""

    def setUp(self):
        (ROOT / ".test-tmp").mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix=".review-verify-test-", dir=str(ROOT / ".test-tmp"))
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.state = self.base / "fake"
        self.state.mkdir()
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        for name, family in (("codex-job", "codex"), ("claude", "claude")):
            script = bin_dir / name
            script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" {family} "$@"\n')
            script.chmod(0o755)
        api_wrapper = bin_dir / "claude-api"
        api_wrapper.write_text('#!/bin/sh\n'
                               'if [ "${ANTHROPIC_API_KEY+x}" ]; then exit 1; fi\n'
                               f'ANTHROPIC_API_KEY=wrapper-test-key exec "{bin_dir / "claude"}" "$@"\n')
        api_wrapper.chmod(0o755)
        credentials = dict.fromkeys(("GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "SERVICE_TOKEN", "SERVICE_API_KEY",
                                     "SERVICE_SECRET", "service_secret", "AWS_ACCESS_KEY_ID"), "not-a-real-credential")
        inherited = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # a git hook sets GIT_DIR
        self.env = dict(inherited, **credentials, FAKE_AGENTS_DIR=str(self.state),
                        FAKE_CREDENTIAL_NAMES=" ".join(credentials),
                        REVIEW_VERIFY_CODEX_JOB=str(bin_dir / "codex-job"),
                        CLAUDE_BIN=str(bin_dir / "claude"),
                        REVIEW_VERIFY_CLAUDE_API=str(api_wrapper),
                        CLAUDE_CODE_SESSION_ID="lead-session", ANTHROPIC_API_KEY="not-a-real-key",
                        GIT_AUTHOR_NAME="Test", GIT_COMMITTER_NAME="Test",
                        GIT_AUTHOR_EMAIL="1+test@users.noreply.github.com",
                        GIT_COMMITTER_EMAIL="1+test@users.noreply.github.com", XDG_STATE_HOME=str(self.base / "st"))
        self.repo = self.base / "toy"
        self.git("init", "-q", "-b", "main", str(self.repo))
        (self.repo / "calc.py").write_text("def average(xs):\n    total = sum(xs)\n    return total / len(xs)\n")
        (self.repo / "config.py").write_text("def parse_port(text):\n    if not text: return None\n"
                                             "    return int(text)\n")
        self.git("-C", str(self.repo), "add", ".")
        self.git("-C", str(self.repo), "commit", "-q", "-m", "start")
        self.git("-C", str(self.repo), "checkout", "-q", "-b", "feature")
        (self.repo / "calc.py").write_text("def average(xs):\n    total = sum(xs)\n    return total / (len(xs) - 1)\n")
        (self.repo / "docs").mkdir()
        (self.repo / "docs/DESIGN.md").write_text("Averages are exact.\n")
        self.git("-C", str(self.repo), "add", ".")
        self.git("-C", str(self.repo), "commit", "-q", "-m", "change average")
        self.brief = self.base / "brief.md"
        self.brief.write_text("The brief: averages must be exact.\n")
        self.scope = self.base / "scope.md"
        self.scope.write_text("SCOPE-SECRET: only calc.py matters\n")
        self.history = self.base / "history.txt"
        self.history.write_text("HISTORY-KIND: off-by-one in divisors\n")

    def git(self, *args):
        subprocess.run(["git", *args], check=True, env=self.env, capture_output=True)

    def extra(self, claim, family="claude", title="planted: parse_port crashes on empty input", where="config.py"):
        path = self.base / f"extra-{family}-{len(list(self.base.glob('extra-*')))}.json"
        path.write_text(json.dumps({"source": "planted", "family": family, "findings": [
            {"kind": "bug", "locations": [{"path": where, "start_line": 2}], "title": title,
             "claim": claim, "severity": "high"}]}))
        return path

    def command(self, *args):
        return [sys.executable, str(ROOT / "scripts/review-verify"), "-C", str(self.repo), "--range", "main..feature",
                "--out", str(self.base / "run"), "--lead", "test-lead", *args]

    def run_tool(self, *args, timeout=120):
        result = subprocess.run(self.command(*args), env=self.env, capture_output=True, text=True, timeout=timeout)
        folder = Path(args[args.index("--out") + 1]) if "--out" in args else self.base / "run"
        report = folder / "report.json"
        return result, json.loads(report.read_text()) if report.exists() else None

    def prompts(self):
        return [json.loads(line) for line in (self.state / "prompts.jsonl").read_text().splitlines()]

    def assert_clean(self):
        listing = subprocess.run(["git", "-C", str(self.repo), "worktree", "list", "--porcelain"],
                                 capture_output=True, text=True).stdout
        self.assertEqual(listing.count("worktree "), 1, listing)
        self.assertEqual(list((self.base / "run/worktrees").iterdir()), [])

    def test_full_run(self):
        result, run = self.run_tool(
            "--finder", "codex:gpt-6.2-sol:high", "--finder", "claude:sonnet:low:FOCUS-TEXT averages",
            "--scope", str(self.scope), "--context", "docs/*.md", "--context", str(self.brief),
            "--history", str(self.history), "--history-finder", "codex:gpt-6.2-sol:medium",
            "--extra-findings", str(self.extra("parse_port('') raises ValueError.")))
        self.assertEqual(result.returncode, 1, result.stderr)  # the FAILME check fails: partial
        self.assertEqual(run["status"], "partial")
        self.assertIn("Report:", result.stdout)
        verdicts = {g["members"][0]["title"]: (g["verification"] or {}).get("verdict") for g in run["groups"]}
        self.assertEqual(verdicts, {"Average divides by the wrong count": "CONFIRMED",
                                    "planted: parse_port crashes on empty input": "NOT-AN-ISSUE",
                                    "FAILME no tests for average": None, "No docstring": None})
        info = next(g for g in run["groups"] if g["members"][0]["title"] == "No docstring")
        self.assertEqual((info["selected"], info["skipped"]), (False, "below the bar"))
        merged = next(g for g in run["groups"] if g["members"][0]["title"].startswith("Average"))
        self.assertEqual(merged["raised_by"], ["f1", "f2", "f3"])
        self.assertEqual(merged["verification"]["family"], "claude")  # Codex finding, Claude verifier
        self.assertEqual(merged["verification"]["first_pass"], "- calc.py:3 the divisor looks off")
        planted = next(g for g in run["groups"] if g["members"][0]["finder"] == "x1")
        self.assertEqual(planted["verification"]["family"], "codex")
        self.assertEqual([f["status"] for f in run["finders"]], ["ok", "ok", "ok"])
        self.assertTrue(all(a["started"] and a["ended"] >= a["started"] for a in run["agents"]))
        saved = sorted(p.stem for p in (self.base / "run/agents").glob("*.json"))
        self.assertEqual(saved, ["f1", "f2", "f3", "v1", "v2", "v3"])
        self.assertEqual(json.loads((self.base / "run/agents/f2.json").read_text())["finder"]["findings"][0]
                         ["title"], "Average uses the wrong divisor")
        claude_finder = next(a for a in run["agents"] if a["name"] == "f2")
        self.assertEqual((claude_finder["turns"], claude_finder["cost_usd"]), (2, 0.5))  # malformed, then retried
        self.assertEqual(run["codex_weekly"], {"before": 40, "after": 41})
        # The record job displays read: the finished review, its counts and its report.
        records = list((self.base / "st/aresx-jobs/.reviews").glob("rv-*.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text())
        self.assertEqual((record["state"], record["phase"], record["name"]), ("partial", "done", "toy"))
        self.assertEqual(record["finders"], {"total": 3, "done": 3})
        self.assertEqual(record["checks"], {"total": 3, "done": 3})
        self.assertEqual(record["report"], str(self.base / "run/report.md"))
        self.assertEqual((record["lead"], record["caller"]), ("test-lead", {"claude_session": "lead-session"}))
        self.assertTrue(record["ended"] and len(record["recent"]) == 4)
        self.assertTrue(all(label.startswith(record["id"] + "-") for label in
                            (p.stem for p in (self.state / "jobs").glob("*.json"))))

        prompts = self.prompts()
        verifier_prompts = [p for p in prompts if p["role"] == "verifier"]
        self.assertEqual(len(verifier_prompts), 6)  # three verifiers, two turns each
        for p in verifier_prompts:
            for hidden in ("SCOPE-SECRET", "FOCUS-TEXT", "HISTORY-KIND", "raised by", "planted\"", "finders"):
                self.assertNotIn(hidden, p["prompt"])
            self.assertIsNone(re.search(r"\b(f1|f2|x1)\b", p["prompt"]))  # no finder names (hashes may hold f1)
            self.assertTrue(p["cwd"].startswith(str(self.base / "run/worktrees/v")), p["cwd"])
        for p in prompts:
            self.assertFalse(p["api_key"])
            self.assertEqual(p["credentials"], [], (p["family"], p["role"], p["credentials"]))
            if p["family"] == "claude":
                self.assertFalse(p["claude_session_env"])
        first = [p for p in verifier_prompts if p["turn"] == 1]
        self.assertTrue(all(".review-context/" in p["prompt"] and "docs/DESIGN.md" in p["prompt"] for p in first))
        finder_prompts = [p for p in prompts if p["role"] == "finder" and p["turn"] == 1]
        self.assertTrue(all("SCOPE-SECRET" in p["prompt"] for p in finder_prompts))
        self.assertEqual(sum("FOCUS-TEXT" in p["prompt"] for p in finder_prompts), 1)
        recurrence = [p for p in finder_prompts if "Recurrence hunt" in p["prompt"]]
        self.assertEqual(len(recurrence), 1)
        self.assertIn("HISTORY-KIND: off-by-one in divisors", recurrence[0]["prompt"])
        jobs = {p.stem: json.loads(p.read_text()) for p in (self.state / "jobs").glob("*.json")}
        for label, job in jobs.items():
            # A permission profile, not an -s mode: -s modes leave the whole disk readable.
            name, args = label.rsplit("-", 1)[1], job["args"]
            self.assertIsNone(job["sandbox"])
            self.assertIn(f'default_permissions="{rv.CODEX_PROFILE}"', args)
            table = next(a for a in args if a.startswith(f"permissions.{rv.CODEX_PROFILE}.filesystem="))
            worktree = str(Path(job["cwd"]).resolve())
            temp = str((self.base / "run/tmp" / name).resolve())
            self.assertIn(f'{json.dumps(worktree)}={json.dumps("write" if name.startswith("v") else "read")}', table)
            self.assertIn(f'{json.dumps(worktree + "/.git")}="read"', table)
            self.assertIn(f'{json.dumps(temp)}="write"', table)
            self.assertIn('":minimal"="read"', table)
            self.assertNotIn(json.dumps(str(self.base)) + "=", table)
            self.assertEqual(job["tmpdir"], [temp + os.sep] * len(job["turns"]))
            self.assertEqual(job["time_limits"], [str(1800 + rv.CODEX_TIME_LIMIT_MARGIN)] * len(job["turns"]))
        self.assertFalse((self.base / "run/tmp").exists() and any((self.base / "run/tmp").iterdir()))
        argv = [json.loads(line) for line in (self.state / "claude-argv.jsonl").read_text().splitlines()]
        finder_argv = next(a["argv"] for a in argv if "/worktrees/finders" in a["cwd"])
        self.assertEqual(finder_argv[finder_argv.index("--permission-mode") + 1], "default")
        self.assertIn("--safe-mode", finder_argv)
        self.assertIn("Read,Grep,Glob,Bash", finder_argv)
        verifier = next(a for a in argv if "/worktrees/v" in a["cwd"])
        verifier_argv, worktree = verifier["argv"], str(Path(verifier["cwd"]).resolve())
        self.assertEqual(verifier_argv[verifier_argv.index("--permission-mode") + 1], "default")
        # Path-scoped allowances only: a bare Read, Edit or Write allowance reaches outside the worktree.
        self.assertEqual(verifier_argv[verifier_argv.index("--allowedTools") + 1:verifier_argv.index("--settings")],
                         ["Bash", f"Read(/{worktree}/**)", f"Edit(/{worktree}/**)"])
        for arg in (finder_argv, verifier_argv):
            settings = json.loads(arg[arg.index("--settings") + 1])
            permissions = settings["permissions"]
            self.assertTrue(permissions["blockReadsOutsideWorkingDirectories"])
            self.assertTrue(permissions["blockWritesOutsideWorkingDirectories"])
            self.assertNotIn("defaultMode", permissions)
            self.assertIn("Cd", permissions["deny"])
            self.assertFalse({"Read", "Edit", "Write"} & set(arg[arg.index("--allowedTools") + 1:arg.index("--settings")]))
            self.assertEqual(permissions.get("allow", []), [] if arg is finder_argv else [f"Edit(/{worktree}/**)"])
            self.assertEqual("Edit" in permissions["deny"], arg is finder_argv)
            self.assertNotIn("--add-dir", arg)
            sandbox = settings["sandbox"]
            self.assertTrue(sandbox["enabled"])
            self.assertTrue(sandbox["failIfUnavailable"])
            self.assertFalse(sandbox["allowUnsandboxedCommands"])
            self.assertIn(str(self.repo / ".git"), sandbox["filesystem"]["denyWrite"])
            self.assertIn(str(self.base / "run/.review-git"), sandbox["filesystem"]["denyWrite"])
            self.assertEqual(sandbox["filesystem"]["allowRead"],
                             [str(self.base / "run/.review-git"), str(self.repo / ".git/objects")])
            self.assertIn(str(Path(f"/tmp/claude-{os.getuid()}").resolve()), sandbox["filesystem"]["denyWrite"])
        self.assert_clean()

        report = (self.base / "run/report.md").read_text()
        self.assertLess(report.index("## Confirmed"), report.index("## Not an issue"))
        self.assertIn('focus, word for word: "FOCUS-TEXT averages"', report)
        self.assertIn("**Check failed:** error_during_execution: model error", report)
        self.assertIn('x1 · extra findings from', report)

    def test_timeouts_stop_agents(self):
        self.env["FAKE_CLAUDE_STDERR"] = "fake startup diagnostic"
        started = time.monotonic()
        result, run = self.run_tool(
            "--finder", "claude:sonnet", "--no-open-finder", "--timeout", "2",
            "--extra-findings", str(self.extra("SLOWME codex hangs", family="claude")),
            "--extra-findings", str(self.extra("SLOWME claude hangs", family="codex", title="planted two",
                                               where="other.py")))
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual(result.returncode, 1, result.stderr)
        errors = sorted(g["verification"]["error"] for g in run["groups"] if g["verification"]
                        and g["verification"]["status"] != "ok")
        self.assertEqual(errors, ["timed out after 2s", "timed out after 2s"])
        self.assertTrue(list((self.state / "jobs").glob("*.stopped")))
        slow = [p for p in self.prompts() if "SLOWME" in p["prompt"] and p["family"] == "claude"]
        with self.assertRaises(ProcessLookupError):
            os.kill(slow[0]["pid"], 0)
        agents = {a["id"]: a["name"] for a in run["agents"]}
        stderr = self.base / f"run/outputs/{agents[slow[0]['agent']]}-2-claim.stderr.txt"
        self.assertEqual(stderr.read_text(), "fake startup diagnostic\n")
        self.assert_clean()

    def test_claude_configuration_warnings_fail_the_check(self):
        forced = "Permission mode forced to default — CLAUDE_CODE_SUBPROCESS_ENV_SCRUB is set."
        unavailable = "Sandbox is required but failed to initialize."
        for n, reason in enumerate((forced, unavailable)):
            with self.subTest(reason=reason):
                self.env["FAKE_CLAUDE_STDERR"] = reason
                folder = self.base / f"permission-{n}"
                result, _ = self.run_tool(
                    "--finder", "codex:fake", "--verifier-family", "claude", "--single-turn", "--verify-max", "2",
                    "--extra-findings", str(self.extra("Recalculate the result", where="other.py")),
                    "--verify-min", "high", "--out", str(folder))
                self.assertEqual(result.returncode, 1, result.stderr)
                run = json.loads((folder / "report.json").read_text())
                self.assertEqual(run["status"], "partial")
                check = next(g["verification"] for g in run["groups"] if g["members"][0]["finder"] == "x1")
                self.assertEqual((check["status"], check["error"]), ("failed", reason))
                self.assertNotIn("verdict", check)
                agent = next(a for a in run["agents"] if a["name"] == check["verifier"])
                self.assertEqual((agent["status"], agent["error"]), ("failed", reason))
                self.assertEqual((folder / f"outputs/{agent['name']}-2-claim.stderr.txt").read_text(), reason + "\n")
                self.assertIn(f"**Check failed:** {reason}", (folder / "report.md").read_text())

    def evidence_run(self, *args, folder=None):
        return self.run_tool("--finder", "codex:fake", "--finder", "claude:sonnet", "--no-open-finder",
                             "--verify-max", "0", *args, *(("--out", str(folder)) if folder else ()))

    def tool_results(self, successes=(), errors=()):
        """Send the same command results through each family's event format."""
        commands = [(command, text, 0) for command, text in successes] + list(errors)
        self.env["FAKE_REVIEW_CODEX_COMMANDS"] = json.dumps([
            dict(command=command, output=text, exit_code=code, status="failed" if code else "completed")
            for command, text, code in commands])
        self.env["FAKE_CLAUDE_TOOL_RESULTS"] = json.dumps([
            dict(name="Bash", input={"command": command}, output=text) for command, text in successes] + [
            dict(name="Bash", input={"command": command}, error=text) for command, text, _ in errors])

    def change_output(self):
        return subprocess.check_output(["git", "-C", str(self.repo), "diff", "main", "HEAD"], env=self.env, text=True)

    def commit_files(self):
        self.git("-C", str(self.repo), "add", ".")
        self.git("-C", str(self.repo), "commit", "-qm", "extend change")

    def test_terminal_and_markdown_escape_hints_paths_and_findings(self):
        controls = "\x1b]52;c;test\x07\x9b31m\x7f"
        escaped = r"\x1b]52;c;test\x07\x9b31m\x7f"
        folder = self.base / "run-\x9bname"
        self.tool_results(errors=[("cat calc.py", "failed " + controls, 1)])
        claim = "café\n\tmore " + controls
        self.env["FAKE_FINDER_ANSWER"] = json.dumps({"findings": [finding("f1", "calc.py", 2, claim=claim)]})
        result, run = self.evidence_run(folder=folder)
        self.assertEqual((result.returncode, run["status"]), (1, "partial"))
        for finder in run["finders"]:
            self.assertEqual(finder["read_evidence"]["hint"], "failed " + escaped)
        self.assertEqual(run["groups"][0]["members"][0]["claim"], claim)
        report = (folder / "report.md").read_text()
        self.assertIn("café\n\tmore " + escaped, report)
        self.assertIn(r"run-\x9bname", result.stdout)
        for output in (result.stderr, (folder / "run.log").read_text(), report):
            self.assertIn("first failure: failed " + escaped, output)
            self.assertTrue(all(c.isprintable() or c in "\n\t" for c in output))

    def test_setup_errors_escape_terminal_controls(self):
        result, run = self.evidence_run("--context", "absent\x1b[2J\x9b")
        self.assertEqual((result.returncode, run), (2, None))
        self.assertIn(r"absent\x1b[2J\x9b", result.stderr)

    def test_proof_of_read_cases(self):
        (self.repo / "docs/DESIGN.md").write_text("Access errors include permission denied.\n")
        self.commit_files()
        diff = self.change_output()
        errors = [
            ("cat missing", "No such file or directory", 1),
            ("git show main:new", "fatal: path 'new' does not exist in 'main'", 128),
            ("git log missing", "fatal: unknown revision", 128),
            ("./helper", "Permission denied", 126),
            ("rg average", "rg: command not found", 127),
            ("cat /outside", "cat: /outside: Permission denied", 1),
        ]
        for name, successes, failures, status in (
            ("sandbox launch", [], [("git diff", "bwrap: execvp codex: No such file", 1)], "unconfirmed"),
            ("ordinary command errors", [("git diff", diff)], errors, "ok"),
            ("denied compound command then diff", [("git diff", diff)], [
                ("git diff && cat calc.py", "tool call denied", 1)], "ok"),
            ("pipeline exits zero", [("git diff | head", "fatal: cannot read git data")], [], "unconfirmed"),
            ("git global options", [("git -C . diff", diff), ("git --no-pager show", diff)], [], "ok"),
            ("git global options without output from the change", [], [
                ("git -C . diff", "fatal: not a git repository", 128),
                ("git --no-pager show", "error: unable to read file", 1)], "unconfirmed"),
            ("bad objects and alternates", [], [("git diff", "error: unable to normalize alternate object path", 1),
                                                ("git diff", "fatal: bad object HEAD", 128)], "unconfirmed"),
            ("no tool events", [], [], "unconfirmed"),
            ("error words in diff", [("git diff", diff)], [], "ok"),
        ):
            with self.subTest(case=name):
                self.tool_results(successes, failures)
                if name == "sandbox launch":
                    self.env["FAKE_CLAUDE_TOOL_FAILURE"] = self.env["FAKE_CLAUDE_TOOL_RESULTS"]
                    self.env["FAKE_REVIEW_CODEX_EMPTY"] = "1"
                if name == "denied compound command then diff":
                    self.env["FAKE_CLAUDE_DENIALS"] = json.dumps([{"tool_name": "Bash"}])
                    # The denial happens first, then the agent reads successfully.
                    self.env["FAKE_CLAUDE_TOOL_RESULTS"] = json.dumps(
                        list(reversed(json.loads(self.env["FAKE_CLAUDE_TOOL_RESULTS"]))))
                result, run = self.evidence_run(folder=self.base / name.replace(" ", "-"))
                self.env.pop("FAKE_CLAUDE_DENIALS", None)
                self.env.pop("FAKE_CLAUDE_TOOL_FAILURE", None)
                self.env.pop("FAKE_REVIEW_CODEX_EMPTY", None)
                self.assertEqual((result.returncode, run["status"]), (0, "complete") if status == "ok" else (1, "partial"))
                self.assertEqual([f["status"] for f in run["finders"]], [status, status])
                if name == "sandbox launch":
                    self.assertEqual([f["findings"] for f in run["finders"]], [0, 0])
                if name == "denied compound command then diff":
                    self.assertEqual(run["finders"][1]["permission_denials"], 2)  # includes the JSON retry
                if name == "no tool events":
                    self.assertTrue(all(f["error"] == "the agent ran no tool that returned output" for f in run["finders"]))

    def test_large_first_file_and_small_source_can_each_prove_a_read(self):
        generated = [f"dependency-{i} = version-{i}" for i in range(650)]
        code = [f"feature_flag_{i} = True" for i in range(3)]
        (self.repo / "a.lock").write_text("\n".join(generated))
        (self.repo / "z.py").write_text("\n".join(code))
        self.commit_files()
        for name, output in (("z.py", code), ("a.lock", generated)):
            with self.subTest(name=name):
                self.tool_results([("cat " + name, "\n".join(output))])
                result, run = self.evidence_run(folder=self.base / name)
                self.assertEqual((result.returncode, run["status"]), (0, "complete"))
                expected = 3 if name == "z.py" else 494  # three other lines in calc.py and DESIGN.md
                self.assertEqual([f["read_evidence"]["hits"] for f in run["finders"]], [expected] * 2)

    def test_verifier_prioritizes_each_range_and_its_neighbors(self):
        files = {path: [f"{path} entry number {n}" for n in range(1, 1501)] for path in ("a.py", "b.py")}
        for path, lines in files.items():
            (self.repo / path).write_text("\n".join(lines))
        self.commit_files()
        plan = dict(git_common_dir=self.repo, head="HEAD", witnesses=set(), witness_exclusions=[])
        locations = ["a.py:850-853", "a.py:1234", "b.py:1010-1020", "b.py:1-950"]
        witnesses = rv.verifier_witnesses(plan, {"locations": [rv.normalize_location(s) for s in locations]})
        self.assertEqual(len(witnesses), 500)
        for path, start, end in (("a.py", 849, 854), ("a.py", 1233, 1235), ("b.py", 1009, 1021)):
            self.assertTrue(set(files[path][start - 1:end]) <= witnesses)
        self.assertIn(files["b.py"][949], witnesses)

    def test_claim_can_only_exclude_reads_after_it_was_sent(self):
        code = (self.repo / "config.py").read_text()
        self.env.update(FAKE_FINDER_ANSWER='{"findings": []}', FAKE_CLAUDE_FAILURE_ROLE="verifier")
        for family in ("codex", "claude"):
            for first in (True, False):
                with self.subTest(family=family, first=first):
                    reads = [[dict(command="cat config.py", name="Read", output=code, exit_code=0)], []]
                    turns = json.dumps(reads if first else reads[::-1])
                    self.env.update(FAKE_REVIEW_CODEX_COMMANDS_BY_TURN=turns, FAKE_CLAUDE_TOOL_RESULTS_BY_TURN=turns)
                    folder = self.base / f"{family}-{first}"
                    extra = self.extra(code, title="Empty configuration")
                    result, run = self.run_tool("--finder", "claude:fake", "--no-open-finder", "--verifier-family",
                                                family, "--extra-findings", str(extra), "--out", str(folder))
                    self.assertEqual(run["finders"][0]["status"], "ok")
                    check = run["groups"][0]["verification"]
                    self.assertEqual((result.returncode, check["status"], check["read_evidence"]["hits"]),
                                     (0, "ok", 3) if first else (1, "unconfirmed", 0))
                    if not first:
                        self.assertEqual(check["unconfirmed_verdict"]["verdict"], "CONFIRMED")
                        report = (folder / "report.md").read_text()
                        self.assertIn("**Unconfirmed verdict:** CONFIRMED", report)
                        self.assertNotIn("## Confirmed", report)

    def test_committed_context_works_without_cat_file_z(self):
        quoted = self.change_output()
        (self.repo / "docs/notes\nfile.md").write_text(quoted)
        (self.repo / "docs/link").symlink_to("./notes\nfile.md")
        self.commit_files()
        original = rv.git_result

        def older_git(repo, *args, **kwargs):
            if "cat-file" in args and "-z" in args:
                return subprocess.CompletedProcess(args, 129, b"", b"unknown option z")
            return original(repo, *args, **kwargs)

        with patch.object(rv, "git_result", older_git):
            for path in ("docs/notes\nfile.md", "docs/link"):
                self.assertEqual(rv.committed_blob(self.repo, "HEAD", path), quoted)
            plan = dict(git_common_dir=self.repo, base="main", head="HEAD", scope_text="", history_text="",
                        finders=[], context=[dict(path="docs/link", copy=None)])
            rv.prepare_witnesses(plan)
            tools = rv.ToolResults()
            tools.add(quoted)
            self.assertEqual(tools.evidence(plan["witnesses"])["hits"], 0)

    def test_committed_context_read_error_stops_setup(self):
        (self.repo / "docs/dead").symlink_to("missing")
        self.commit_files()
        result, run = self.evidence_run("--context", "docs/dead")
        self.assertEqual((result.returncode, run), (2, None))
        self.assertIn("docs/dead", result.stderr)

    def test_context_globs_skip_links_and_submodules_once_but_explicit_paths_fail(self):
        vendor = self.repo / "vendor"
        vendor.mkdir()
        (vendor / "notes.md").write_text("Vendor notes\n")
        (vendor / "folder").symlink_to("../docs")
        (vendor / "outside").symlink_to(self.brief)
        (vendor / "link").symlink_to("notes.md")
        self.git("-C", str(self.repo), "add", "vendor")
        self.git("-C", str(self.repo), "update-index", "--add", "--cacheinfo", "160000",
                 rv.git(self.repo, "rev-parse", "HEAD"), "vendor/module")
        self.git("-C", str(self.repo), "commit", "-qm", "vendor context")
        result, run = self.evidence_run("--context", "vendor/*", "--context", "vendor/?*")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["path"] for item in run["context"]], ["vendor/notes.md"])
        for name in ("folder", "outside", "link", "module"):
            path = "vendor/" + name
            with self.subTest(path=path):
                notes = [line for line in result.stderr.splitlines() if path in line]
                self.assertEqual(len(notes), 1, notes)
                self.assertIn("submodule" if name == "module" else "symlink", notes[0])
                with patch("sys.stderr"), self.assertRaisesRegex(rv.SetupError, path):
                    rv.resolve_context(self.repo, "HEAD", ["vendor/*", path])

    def test_context_glob_does_not_hide_unreadable_blobs(self):
        original = rv.git_result

        def broken_blob(repo, *args, **kwargs):
            if args[:2] == ("cat-file", "blob"):
                return subprocess.CompletedProcess(args, 1, b"", b"cannot read object")
            return original(repo, *args, **kwargs)

        with patch.object(rv, "git_result", broken_blob):
            args = rv.arguments(self.command("--context", "docs/*")[2:])
            with self.assertRaisesRegex(rv.SetupError, "cannot read object"):
                rv.prepare(args)

    def test_external_context_glob_skips_symlinks(self):
        link = self.base / "linked.md"
        link.symlink_to(self.brief)
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            items = rv.resolve_context(self.repo, "HEAD", [str(self.base / "*.md")])
        self.assertNotIn(str(link), [item["source"] for item in items])
        self.assertIn(str(self.brief), [item["source"] for item in items])
        self.assertIn("linked.md", err.getvalue())
        with self.assertRaisesRegex(rv.SetupError, "linked.md"):
            rv.resolve_context(self.repo, "HEAD", [str(link)])

    def test_undecodable_lines_do_not_raise_the_threshold(self):
        (self.repo / "calc.py").write_bytes(b"valid_source_line = True\n" + b"x" * 550 + b"\xff\n")
        self.commit_files()
        plan = dict(git_common_dir=self.repo, base="HEAD^", head="HEAD", scope_text="", history_text="",
                    finders=[], context=[])
        rv.prepare_witnesses(plan)
        candidates = rv.verifier_witnesses(plan, finding("f1", "calc.py", 2))
        self.assertIn("valid_source_line = True", candidates)
        self.assertNotIn("x" * 500, plan["witnesses"])
        self.assertNotIn("x" * 500, candidates)

    def test_prompted_binary_path_needs_an_independent_diff_header(self):
        self.git("-C", str(self.repo), "branch", "-f", "main", "HEAD")
        (self.repo / "live").write_bytes(b"\0\x01")
        self.commit_files()
        self.tool_results([("git branch", "* feature\n  live\n")])
        result, run = self.evidence_run(folder=self.base / "branches")
        self.assertEqual((result.returncode, run["status"]), (1, "partial"))
        self.tool_results([("git diff", self.change_output())])
        result, run = self.evidence_run("--context", "live", folder=self.base / "diff")
        self.assertEqual((result.returncode, run["status"]), (0, "complete"))

    def test_a_context_file_quoting_the_diff_does_not_prove_a_read(self):
        self.brief.write_text(self.change_output())
        self.tool_results([("cat .review-context/1-brief.md", self.brief.read_text())])
        result, run = self.evidence_run("--context", str(self.brief))
        self.assertEqual((result.returncode, run["status"]), (1, "partial"))
        self.assertEqual(run["witness_kind"], "paths")
        for finder in run["finders"]:
            self.assertEqual((finder["status"], finder["read_evidence"]["hits"]), ("unconfirmed", 0))
            self.assertIn("no usable witnesses", finder["error"])

    def test_long_lines_with_the_same_prefix_count_as_one_witness(self):
        prefix = "values = " + "x" * (500 - len("values = "))
        (self.repo / "generated.txt").write_text(f"{prefix}a\n{prefix}b\n")
        self.commit_files()
        self.tool_results([("cut -c1-500 generated.txt", f"{prefix}\n")])
        result, run = self.evidence_run()
        self.assertEqual((result.returncode, run["status"]), (1, "partial"))
        for finder in run["finders"]:
            evidence = finder["read_evidence"]
            self.assertEqual((finder["status"], evidence["hits"], evidence["needed"]), ("unconfirmed", 1, 3))

    def test_binary_only_change_uses_path_witnesses(self):
        self.git("-C", str(self.repo), "checkout", "-q", "main")
        (self.repo / "payload.bin").write_bytes(b"\0binary payload")
        self.commit_files()
        self.git("-C", str(self.repo), "branch", "-f", "feature", "HEAD")
        # Use the original commit as the base.
        self.git("-C", str(self.repo), "checkout", "-q", "feature")
        self.git("-C", str(self.repo), "branch", "-f", "main", "HEAD^")
        self.tool_results([("git diff --name-only main HEAD", "payload.bin\n")])
        result, run = self.evidence_run()
        self.assertEqual((result.returncode, run["status"], run["witness_kind"]), (0, "complete", "paths"))
        for finder in run["finders"]:
            self.assertEqual((finder["status"], finder["read_evidence"]["hits"], finder["read_evidence"]["needed"]),
                             ("ok", 1, 1))

    def test_read_proof_can_arrive_in_the_retry_turn(self):
        self.env["FAKE_PROOF_ON_RETRY"] = "1"
        result, run = self.evidence_run()
        self.assertEqual((result.returncode, run["status"]), (0, "complete"))
        self.assertEqual([f["status"] for f in run["finders"]], ["ok", "ok"])
        self.assertEqual([f["read_evidence"]["tool_results"] for f in run["finders"]], [1, 1])
        self.assertEqual([a["turns"] for a in run["agents"]], [2, 2])

    def test_unconfirmed_verifier_cannot_dismiss_a_finding(self):
        self.env.update(FAKE_CLAUDE_TOOL_RESULTS="[]", FAKE_CLAUDE_FAILURE_ROLE="verifier")
        result, run = self.run_tool("--finder", "codex:fake", "--verifier-family", "claude", "--verify-max", "2",
                                    "--verify-min", "high", "--single-turn",
                                    "--extra-findings", str(self.extra("Recalculate the result")))
        check = next(g["verification"] for g in run["groups"] if g["members"][0]["finder"] == "x1")
        self.assertEqual((result.returncode, run["status"], check["status"]), (1, "partial", "unconfirmed"))
        self.assertNotIn("verdict", check)
        report = (self.base / "run/report.md").read_text()
        self.assertIn("**Check failed:** unconfirmed", report)
        answer = check["unconfirmed_verdict"]
        self.assertEqual(answer["verdict"], "NOT-AN-ISSUE")
        self.assertIn("**Unconfirmed verdict:** NOT-AN-ISSUE", report)
        self.assertIn(answer["summary"], report)
        self.assertIn(answer["evidence"], report)
        self.assertIn("· high · planted:", report)
        self.assertIn("0 not an issue", report)
        self.assertNotIn("## Not an issue", report)
        self.assertIn('"verdict": "NOT-AN-ISSUE"',
                      (self.base / f"run/outputs/{check['verifier']}-2-claim.txt").read_text())

    def test_verifier_combines_location_file_evidence_from_both_turns(self):
        config = (self.repo / "config.py").read_text().splitlines()
        self.env.update(FAKE_CLAUDE_FAILURE_ROLE="verifier", FAKE_REVIEW_CODEX_EMPTY="1",
                        FAKE_CLAUDE_FIRST_PASS_TOOLS=json.dumps([dict(name="Read", output=config[0])]),
                        FAKE_CLAUDE_TOOL_RESULTS=json.dumps([dict(name="Read", output="\n".join(config[1:]))]))
        result, run = self.run_tool("--finder", "codex:fake", "--verifier-family", "claude", "--verify-max", "1",
                                    "--extra-findings", str(self.extra("Recalculate the result")))
        group, = run["groups"]
        check = group["verification"]
        self.assertEqual((result.returncode, run["status"], check["status"], check["verdict"]),
                         (0, "complete", "ok", "NOT-AN-ISSUE"))
        self.assertEqual(check["read_evidence"], {"hits": 3, "needed": 3, "tool_results": 2, "hint": None})

    def test_error_text_alone_cannot_change_status(self):
        diff = self.change_output()
        for proven in (False, True):
            statuses = []
            for n, error in enumerate(("", "bwrap: execvp git: No such file", "Permission denied", diff)):
                self.tool_results([("git diff", diff)] if proven else [], [("git show", error, 1)])
                self.env["FAKE_CLAUDE_STDERR"] = error
                result, run = self.evidence_run(folder=self.base / f"error-{proven}-{n}")
                statuses.append((result.returncode, run["status"], [f["status"] for f in run["finders"]]))
            expected = (0, "complete", ["ok", "ok"]) if proven else (1, "partial", ["unconfirmed", "unconfirmed"])
            self.assertEqual(statuses, [expected] * len(statuses))

    def test_codex_head_of_capped_output_is_still_evidence(self):
        (self.repo / "wide.txt").write_text("".join(f"line {n:04}: " + "x" * 170 + "\n" for n in range(1000)))
        self.commit_files()
        output = self.change_output()
        head, tail = 48 * 1024, 8 * 1024
        self.assertGreater(len(output), head + tail)
        self.env.pop("REVIEW_VERIFY_CODEX_JOB")
        self.env.update(CODEX_BIN=str(ROOT / "tests/fake-codex.py"), FAKE_CODEX=str(self.state),
                        CODEX_HOME=str(self.base / "codex-home"), ARESX_JOBS_DIR=str(self.base / "jobs"),
                        FAKE_CODEX_REVIEW="1")
        result, run = self.run_tool("--finder", "codex:luna", "--finder", "claude:sonnet", "--verify-max", "0")
        self.assertEqual((result.returncode, run["status"]), (0, "complete"))
        self.assertEqual([f["status"] for f in run["finders"]], ["ok", "ok"])
        events, = (self.base / "jobs").glob("*/events.jsonl")
        command, = [row for line in events.read_text().splitlines() if (row := json.loads(line))["type"] == "command"]
        self.assertEqual(command["output"], [output[:head], output[-tail:]])
        self.assertNotIn("witnesses", run)
        self.assertNotIn("line 0000:", (self.base / "run/report.json").read_text())

    def test_findings_from_an_unconfirmed_finder_are_still_verified(self):
        for family in ("codex", "claude"):
            with self.subTest(family=family):
                if family == "codex":
                    reason = "bwrap: setting up uid map: Permission denied"
                    self.env.pop("REVIEW_VERIFY_CODEX_JOB")
                    self.env.update(CODEX_BIN=str(ROOT / "tests/fake-codex.py"), FAKE_CODEX=str(self.state),
                                    CODEX_HOME=str(self.base / "codex-home"), ARESX_JOBS_DIR=str(self.base / "jobs"),
                                    FAKE_CODEX_REVIEW="1", FAKE_CODEX_COMMAND_ROLE="finder",
                                    FAKE_CODEX_COMMAND=json.dumps(dict(
                                        command="git diff", exitCode=1, status="failed", aggregatedOutput=reason)),
                                    FAKE_CODEX_FINDINGS=json.dumps({"findings": [
                                        {"kind": "bug", "title": "Average uses the wrong divisor",
                                         "claim": "The divisor is one too small.",
                                         "severity": "high", "locations": ["calc.py:3"]}]}))
                else:
                    reason = "Read tool call denied"
                    self.env.update(FAKE_BAD_SIBLING="1", FAKE_CLAUDE_FAILURE_ROLE="finder", FAKE_CLAUDE_TOOL_RESULTS="[]",
                                    FAKE_CLAUDE_DENIALS=json.dumps([
                                        {"tool_name": "Read", "tool_use_id": "read",
                                         "tool_input": {"file_path": "calc.py"}}]))
                model = "luna" if family == "codex" else "sonnet"
                folder = self.base / f"report-{family}"
                result, _ = self.run_tool("--finder", f"{family}:{model}", "--verifier-family", "claude",
                                          "--verify-max", "1", "--single-turn", "--out", str(folder))
                run = json.loads((folder / "report.json").read_text())
                finder, = run["finders"]
                self.assertEqual((result.returncode, run["status"], finder["status"]), (1, "partial", "unconfirmed"))
                self.assertIn(reason, finder["error"])
                self.assertEqual(finder["findings"], 1)
                group, = run["groups"]
                self.assertEqual(group["members"][0]["finder"], finder["name"])
                self.assertEqual(group["verification"]["verdict"], "CONFIRMED")

    def test_codex_sandbox_reexec_failure_suggests_the_native_binary(self):
        wrapper = self.base / "bin/codex wrapper"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests/fake-codex.py"}" "$@"\n')
        wrapper.chmod(0o755)
        reason = f"bwrap: execvp {wrapper}: No such file or directory"
        del self.env["REVIEW_VERIFY_CODEX_JOB"]
        self.env.update(CODEX_BIN=str(wrapper), FAKE_CODEX=str(self.state), CODEX_HOME=str(self.base / "codex-home"),
                        ARESX_JOBS_DIR=str(self.base / "jobs"), FAKE_CODEX_REVIEW="1",
                        FAKE_CODEX_COMMAND=json.dumps(dict(command="git diff", exitCode=1, status="failed",
                                                           aggregatedOutput=reason)))
        result, run = self.run_tool("--finder", "codex:luna", "--verify-max", "0")
        self.assertEqual((result.returncode, run["status"]), (1, "partial"))
        message = run["finders"][0]["error"]
        self.assertIn(reason, message)
        self.assertIn("point CODEX_BIN or PATH at the native Codex binary", message)
        self.assertIn(message, (self.base / "run/report.md").read_text())

    def test_claude_and_unrelated_bwrap_failures_keep_the_hint_without_codex_advice(self):
        executable = self.base / "bin/codex-job"
        self.env["CODEX_BIN"] = str(executable)
        git_reason = "bwrap: execvp /usr/bin/git: No such file or directory"
        self.tool_results(errors=[("git diff", git_reason, 1)])
        claude_reason = f"bwrap: execvp {executable}: No such file or directory"
        self.env["FAKE_CLAUDE_TOOL_RESULTS"] = json.dumps([
            dict(name="Bash", input={"command": "git diff"}, error=claude_reason)])
        result, run = self.evidence_run()
        self.assertEqual((result.returncode, run["status"]), (1, "partial"))
        for finder in run["finders"]:
            with self.subTest(family=finder["family"]):
                reason = git_reason if finder["family"] == "codex" else claude_reason
                self.assertEqual(finder["status"], "unconfirmed")
                self.assertIn(reason, finder["error"])
                self.assertIn("no successful tool result contained any of the change", finder["error"])
                self.assertGreater(finder["read_evidence"]["tool_results"], 0)
                self.assertNotIn("point CODEX_BIN", finder["error"])

    def test_review_agents_use_the_callers_umask(self):
        self.env["FAKE_AGENT_UMASK_PROBE"] = "1"
        result = subprocess.run(
            self.command("--finder", "codex:fake", "--finder", "claude:sonnet", "--verify-max", "0"),
            env=self.env, umask=0o027, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        prompts = self.prompts()
        self.assertEqual({p["family"] for p in prompts}, {"codex", "claude"})
        for prompt in prompts:
            with self.subTest(family=prompt["family"], turn=prompt["turn"]):
                self.assertEqual(prompt["probe_mode"], 0o640)
        self.assertEqual(stat.S_IMODE((self.base / "run/report.json").stat().st_mode), 0o600)

    def test_claude_denials_keep_findings_and_verdicts(self):
        # The finder retries, so its two stderr-only denials add up. The verifier
        # reports one call in both stderr and JSON, so it only counts once.
        warning = "Edit tool call denied by policy."
        self.env["FAKE_CLAUDE_STDERR"] = warning
        result, run = self.run_tool(
            "--finder", "claude:sonnet", "--verifier-family", "claude", "--single-turn", "--verify-max", "2",
            "--extra-findings", str(self.extra("FAKE-DENIED-TOOL", title="Check permission diagnostics")),
            "--verify-min", "high")
        self.assertEqual(result.returncode, 0, result.stderr)
        finder = run["finders"][0]
        self.assertEqual((finder["status"], finder["findings"], finder["permission_denials"]), ("ok", 1, 2))
        checks = [g["verification"] for g in run["groups"]]
        self.assertEqual([(v["status"], v["verdict"], v["permission_denials"]) for v in checks],
                         [("ok", "CONFIRMED", 1), ("ok", "CONFIRMED", 1)])
        report = (self.base / "run/report.md").read_text()
        self.assertIn("1 finding · 2 tool calls denied", report)
        self.assertEqual(report.count("- 1 tool call denied\n"), 2)

    def test_an_answer_before_a_turn_of_claudes_own_counts(self):
        for name, own in (("speaks", {"result": "The command has finished."}),
                          ("fails", {"result": "API Error: overloaded", "is_error": True})):
            with self.subTest(name):
                self.env["FAKE_CLAUDE_OWN_TURN"] = json.dumps(own)
                folder = self.base / name
                result, run = self.run_tool(
                    "--finder", "claude:sonnet", "--verifier-family", "claude", "--single-turn", "--verify-max", "1",
                    "--verify-min", "high", "--out", str(folder))
                self.assertEqual((result.returncode, run["status"]), (0, "complete"), result.stderr)
                self.assertEqual((run["finders"][0]["status"], run["finders"][0]["findings"]), ("ok", 1))
                [check] = [g["verification"] for g in run["groups"]]
                self.assertEqual((check["status"], check["verdict"]), ("ok", "CONFIRMED"))
                # The finder is asked twice (its first answer has no JSON), the verifier once; each has two results.
                self.assertEqual([(a["turns"], a["tokens"], a["cost_usd"]) for a in run["agents"]],
                                 [(2, {"input": 5022, "cached": 4000, "output": 604}, 1.0),
                                  (1, {"input": 2511, "cached": 2000, "output": 302}, 0.5)])
                self.assertEqual((folder / "outputs/f1-1-retry.txt").read_text().split("\n\n")[-1], own["result"])
                self.assertEqual(result.stderr.count("then failed on a turn of its own: API Error: overloaded")
                                 + result.stdout.count("then failed on a turn of its own: API Error: overloaded"),
                                 3 if name == "fails" else 0)

    def test_claude_finder_stderr_is_saved_and_permission_warning_fails(self):
        warning = "Permission mode forced to default"
        self.env["FAKE_CLAUDE_STDERR"] = warning
        result, run = self.run_tool("--finder", "claude:sonnet", "--verify-max", "0")
        self.assertEqual(result.returncode, 1, result.stderr)
        finder = run["finders"][0]
        self.assertEqual((finder["status"], finder["error"]), ("failed", warning))
        self.assertEqual((self.base / "run/outputs/f1-1.stderr.txt").read_text(), warning + "\n")

    def test_api_credential_scrubbing_session_names_and_serial_turns(self):
        self.env["FAKE_ASSERT_API_SERIAL"] = "1"
        result, run = self.run_tool(
            "--claude-api", "--finder", "claude:sonnet", "--verifier-family", "claude", "--verify-max", "2",
            "--extra-findings", str(self.extra("parsed correctly", title="Port parsing")),
            "--extra-findings", str(self.extra("reads too far", title="Parser boundaries")))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len([g for g in run["groups"] if g["selected"]]), 2)
        self.assertEqual([g["skipped"] for g in run["groups"] if not g["selected"]], ["over the cap"])
        agents = {a["id"]: a["name"] for a in run["agents"]}
        for p in self.prompts():
            self.assertTrue(p["api_key"])  # the wrapper adds the key for Claude itself
            self.assertEqual(p["credentials"], [])
            self.assertEqual(p["scrub"], "1")  # subprocess scrubbing is enforced by Claude Code
            scratch = Path(p["claude_tmpdir"])
            self.assertEqual(scratch.parent.resolve(), Path("/tmp").resolve())
            self.assertNotEqual(scratch, Path(p["cwd"]))
            self.assertFalse(scratch.exists())
        for line in (self.state / "claude-argv.jsonl").read_text().splitlines():
            call = json.loads(line)
            argv = call["argv"]
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")
            allowed = argv[argv.index("--allowedTools") + 1:argv.index("--settings")]
            worktree = str(Path(call["cwd"]).resolve())
            if Path(call["cwd"]).name.startswith("v"):
                self.assertEqual(allowed, ["Bash", f"Read(/{worktree}/**)", f"Edit(/{worktree}/**)"])
            else:
                self.assertEqual(allowed, [f"Read(/{worktree}/**)", *rv.GIT_READ])
            session_flag = "--session-id" if "--session-id" in argv else "--resume"
            agent = agents[argv[argv.index(session_flag) + 1]]
            self.assertEqual(argv[argv.index("--name") + 1], f"review-verify run/{agent}")
            self.assertNotIn("--no-session-persistence", argv)

    def test_context_accepts_committed_non_ascii_paths(self):
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs/Überblick.md").write_text("notes")
        self.git("-C", str(self.repo), "add", "docs")
        self.git("-C", str(self.repo), "commit", "-qm", "docs")
        for pattern in ("docs/Überblick.md", "docs/Ü*.md"):
            items = rv.resolve_context(self.repo, "HEAD", [pattern])
            self.assertEqual([(i["path"], i["source"]) for i in items], [("docs/Überblick.md",) * 2])

    def test_context_keeps_unusual_names_as_they_are(self):
        names = [" leading space.md", "trailing space ", "carriage\rreturn.md", "new\nline.md"]
        for name in names:
            (self.repo / name).write_text("notes")
        self.git("-C", str(self.repo), "add", ".")
        self.git("-C", str(self.repo), "commit", "-qm", "names")
        for name in names:
            self.assertEqual([i["path"] for i in rv.resolve_context(self.repo, "HEAD", [name])], [name])

    def test_permission_table_is_toml_for_any_path(self):
        path = '/tmp/\U0001f600 "quoted" back\\slash \x7f\t\u00dc'
        self.assertEqual(rv.toml_string(path), '"/tmp/\U0001f600 \\"quoted\\" back\\\\slash \\u007f\\t\u00dc"')
        config = rv.codex_permissions("finder", path, "/tmp/t", ["/tmp/git"])
        if sys.version_info >= (3, 11):
            import tomllib
            table = tomllib.loads("\n".join(config[1::2]))["permissions"][rv.CODEX_PROFILE]["filesystem"]
            self.assertEqual(table[str(Path(path).resolve())], "read")

    def test_context_refuses_tracked_copy_directory(self):
        victim = self.base / "outside"
        victim.mkdir()
        original = victim / "1-brief.md"
        original.write_text("original")
        context = self.repo / rv.CONTEXT_DIR
        for kind in ("directory symlink", "destination symlink", "tracked destination"):
            with self.subTest(kind=kind):
                if kind == "directory symlink":
                    context.symlink_to(victim, target_is_directory=True)
                else:
                    context.mkdir()
                    target = context / original.name
                    if kind == "destination symlink":
                        target.symlink_to(original)
                    else:
                        target.write_text("tracked")
                self.git("-C", str(self.repo), "add", rv.CONTEXT_DIR)
                self.git("-C", str(self.repo), "commit", "-qm", kind)
                result, _ = self.run_tool("--context", str(self.brief))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(".review-context already exists", result.stderr)
                self.assertEqual(original.read_text(), "original")
                self.git("-C", str(self.repo), "rm", "-r", rv.CONTEXT_DIR)

    def test_claude_cleans_up_descendants_on_exit_or_timeout(self):
        for suffix, code in (("", 0), (" SLOWME", 1)):
            with self.subTest(suffix=suffix):
                (self.state / "child-pid").unlink(missing_ok=True)
                result, run = self.run_tool(
                    "--finder", "claude:sonnet", "--verifier-family", "claude", "--single-turn", "--timeout", "2",
                    "--out", str(self.base / f"child-run{suffix}"),
                    "--extra-findings", str(self.extra(f"FAKE-CHILD{suffix}", title="Check background process")),
                    timeout=10)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assert_claude_child_gone()

    def assert_claude_child_gone(self):
        pid = (self.state / "child-pid").read_text()
        state = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True)
        self.assertTrue(not state.stdout.strip() or state.stdout.strip().startswith("Z"), state.stdout)

    def test_bad_finder_retry_keeps_valid_siblings(self):
        for mode in ("empty", "fail"):
            with self.subTest(mode=mode):
                self.env["FAKE_BAD_SIBLING"] = mode
                folder = self.base / mode
                result, _ = self.run_tool("--finder", "claude:sonnet", "--verify-max", "0", "--out", str(folder))
                self.assertEqual(result.returncode, 1, result.stderr)
                run = json.loads((folder / "report.json").read_text())
                self.assertEqual(len(run["groups"]), 1)
                self.assertEqual(run["groups"][0]["members"][0]["title"], "Average uses the wrong divisor")
                self.assertTrue(run["finders"][0]["problems"])

    def test_codex_cleanup_is_attempted_and_stop_failure_is_logged(self):
        self.env.update(FAKE_BAD_WAIT="1", FAKE_STOP_FAIL="1")
        result, run = self.run_tool("--finder", "codex:fake", "--verify-max", "0")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(run["agents"][0]["status"], "failed")
        self.assertIn("codex-job wait", run["agents"][0]["error"])
        self.assertIn("stop unconfirmed: Stop pending", result.stderr)
        self.assertTrue(list((self.state / "jobs").glob("*.stopped")))
        self.assert_clean()

    def test_rejected_codex_label_does_not_stop_existing_job(self):
        self.env["FAKE_LABEL_TAKEN"] = "1"
        result, _ = self.run_tool("--finder", "codex:fake", "--verify-max", "0")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("is taken", result.stderr)
        self.assertNotIn("stop unconfirmed", result.stderr)
        self.assert_clean()

    def test_a_codex_start_that_never_created_its_job_sends_no_stop(self):
        self.env["FAKE_START_FAIL"] = "Codex app-server exited"
        result, run = self.run_tool("--finder", "codex:fake", "--verify-max", "0")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(run["finders"][0]["status"], "failed")
        self.assertNotIn("stop unconfirmed", result.stderr)
        self.assertFalse(list((self.state / "jobs").glob("*.stopped")))
        self.assert_clean()

    def test_a_start_interrupted_with_the_runner_counts_as_cancelled(self):
        self.env.update(FAKE_START_FAIL="interrupted", FAKE_START_CODE="130")
        with patch.dict(os.environ, self.env):  # the fake codex-job, never the real one
            args = rv.arguments(self.command("--finder", "codex:fake")[2:])
            runner = rv.Runner(rv.prepare(args), args)
            self.assertEqual(runner.codex_job, [self.env["REVIEW_VERIFY_CODEX_JOB"]])
            agent = rv.CodexAgent(runner, "f1", "finder", self.repo, {"model": "fake"})
            with self.assertRaises(rv.Cancelled):
                agent.ask("x", "1")
            agent.finish("cancelled")
        self.assertFalse(agent.temp.exists())
        self.assertFalse(list((self.state / "jobs").glob("*.stopped")))

    def test_rebuttal_retry_and_invalid_unicode_reach_reports(self):
        result, run = self.run_tool(
            "--finder", "claude:sonnet", "--verifier-family", "claude", "--single-turn",
            "--extra-findings", str(self.extra("FAKE-REBUTTAL", title="Check rebuttal")),
            "--extra-findings", str(self.extra("FAKE-SURROGATE", title="Check Unicode", where="other.py")))
        self.assertEqual(result.returncode, 0, result.stderr)
        rebuttal, malformed = [g for g in run["groups"] if g["members"][0]["finder"].startswith("x")]
        self.assertEqual(rebuttal["verification"]["verdict"], "UNSURE")
        self.assertEqual(rv.effective_severity(rebuttal), "high")
        self.assertEqual(malformed["verification"]["evidence"], "Broken Unicode: \ud800")
        report = (self.base / "run/report.md").read_text()
        self.assertIn("finder high · verifier unrated", report)
        self.assertIn(r"Broken Unicode: \ud800", report)

    def test_worktree_cleanup_failure_is_recorded(self):
        args = rv.arguments(self.command("--keep-worktrees")[2:])
        plan = rv.prepare(args)
        runner = rv.Runner(plan, args)
        tree = runner.add_worktree("test")
        args.keep_worktrees = False
        with patch.object(runner, "log") as log, patch.object(rv, "git", side_effect=rv.SetupError("git failed")), \
                patch.object(rv.shutil, "rmtree", side_effect=PermissionError("tree busy")):
            runner.remove_worktree(tree)
        log.assert_called_once()
        self.assertEqual(runner.leftovers, [str(tree)])
        self.assertEqual(runner.worktrees, [tree])
        runner.remove_worktree(tree)
        self.assertEqual(runner.leftovers, [])
        self.assert_clean()

    def test_interrupt_during_finders_keeps_completed_and_extra_findings(self):
        extra = self.extra("Check this separately", title="Extra issue")
        args = ["--finder", "codex:fake", "--finder", "claude:sonnet:low:SLOWFINDER",
                "--extra-findings", str(extra)]
        proc = subprocess.Popen(self.command(*args), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                log = self.state / "prompts.jsonl"
                if (self.base / "run/agents/f1.json").exists() and log.exists() and "SLOWFINDER" in log.read_text():
                    break
                time.sleep(.05)
            else:
                self.fail("finders did not reach the expected states")
            proc.send_signal(signal.SIGTERM)
            _, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 130, err)
        run = json.loads((self.base / "run/report.json").read_text())
        self.assertEqual(len(run["groups"]), 4)
        self.assertTrue(all(g["skipped"] == "run stopped before checks" for g in run["groups"]))
        self.assert_clean()

    def test_stop_by_id_ends_a_running_review_with_its_report(self):
        proc = subprocess.Popen(self.command("--finder", "codex:fake", "--finder", "claude:sonnet:low:SLOWFINDER"),
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        records = self.base / "st/aresx-jobs/.reviews"
        try:
            deadline = time.monotonic() + 10
            record = None
            while time.monotonic() < deadline:
                files = list(records.glob("rv-*.json")) if records.is_dir() else []
                record = json.loads(files[0].read_text()) if files else None
                if record and record["finders"]["done"] == 1:
                    break
                time.sleep(.05)
            else:
                self.fail(f"the review did not reach its finders: {record}")
            self.assertEqual((record["state"], record["phase"], record["finders"]["total"]), ("running", "finders", 2))
            stop = subprocess.run([sys.executable, str(ROOT / "scripts/review-verify"), "--stop", record["id"]],
                                  env=self.env, capture_output=True, text=True, timeout=30)
            self.assertEqual(stop.returncode, 0, stop.stderr)
            _, err = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 130, err)
        record = json.loads((records / f"{record['id']}.json").read_text())
        self.assertEqual((record["state"], record["phase"]), ("interrupted", "done"))
        self.assertEqual(record["report"], str(self.base / "run/report.md"))
        again = subprocess.run([sys.executable, str(ROOT / "scripts/review-verify"), "--stop", record["id"]],
                               env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(again.returncode, 1)
        self.assertIn("is not running", again.stderr)
        self.assert_clean()

    def run_patched(self, patch, out, *args):
        """review-verify in a child whose modules `patch` (Python, with `rv`, `processes` and `reviews` at hand)
        changes first; its report, if it wrote one."""
        code = (f"import sys\nsys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                "import importlib.machinery, importlib.util\n"
                f"loader = importlib.machinery.SourceFileLoader('review_verify', {str(ROOT / 'scripts/review-verify')!r})\n"
                "rv = importlib.util.module_from_spec(importlib.util.spec_from_loader('review_verify', loader))\n"
                "loader.exec_module(rv)\n"
                "from aresx import processes, reviews\n"
                f"{patch}\n"
                "sys.exit(rv.main(sys.argv[1:]))\n")
        result = subprocess.run([sys.executable, "-c", code, "-C", str(self.repo), "--range", "main..feature",
                                 "--out", str(self.base / out), "--lead", "test-lead", *args],
                                env=self.env, capture_output=True, text=True, timeout=120)
        report = self.base / out / "report.json"
        return result, json.loads(report.read_text()) if report.exists() else None

    def test_a_stop_as_the_record_first_shows_still_ends_in_the_report(self):
        # The stop lands the moment a display can first see the review: right after its record is written.
        patch = ("first = reviews.Progress.update\n"
                 "def update(self, *args, **changes):\n"
                 "    first(self, *args, **changes)\n"
                 "    if self.file is not None and not getattr(update, 'fired', False):\n"
                 "        update.fired = True\n"
                 "        raise KeyboardInterrupt\n"
                 "reviews.Progress.update = update\n")
        result, run = self.run_patched(patch, "run", "--finder", "codex:gpt-6.2-sol:high")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(run["status"], "interrupted")
        self.assertTrue((self.base / "run/report.md").exists())
        record = json.loads(next((self.base / "st/aresx-jobs/.reviews").glob("rv-*.json")).read_text())
        self.assertEqual((record["state"], record["phase"]), ("interrupted", "done"))
        # Stopped before any worktree was made: none is left either.
        listing = subprocess.run(["git", "-C", str(self.repo), "worktree", "list", "--porcelain"],
                                 capture_output=True, text=True).stdout
        self.assertEqual(listing.count("worktree "), 1, listing)
        self.assertFalse((self.base / "run/worktrees").exists() and any((self.base / "run/worktrees").iterdir()))

    def test_a_record_that_cannot_be_made_never_stops_the_review(self):
        faults = {
            "sysctl": "def identity(pid=None):\n    raise __import__('subprocess').CalledProcessError(1, ['sysctl'])\n"
                      "processes.identity = identity\n",
            "no-info": "def identity(pid=None):\n    raise TypeError(\"'NoneType' object is not subscriptable\")\n"
                       "processes.identity = identity\n",
            "write": "def folder():\n    raise RuntimeError('odd disk')\nreviews.folder = folder\n",
        }
        for name, patch in faults.items():
            with self.subTest(name):
                result, run = self.run_patched(patch, f"run-{name}", "--finder", "codex:gpt-6.2-sol:high")
                self.assertIsNotNone(run, result.stderr)
                self.assertIn(run["status"], ("complete", "partial"))
                self.assertIn(result.returncode, (0, 1))
                self.assertEqual(result.stderr.count("job displays won't show this review"), 1, result.stderr)

    def test_interrupt_leaves_a_report_and_no_worktrees(self):
        proc = subprocess.Popen(self.command("--finder", "claude:sonnet", "--no-open-finder", "--extra-findings",
                                             str(self.extra("FAKE-CHILD SLOWME claude hangs", family="codex"))),
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not (self.state / "child-pid").is_file() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue((self.state / "child-pid").is_file())
            proc.send_signal(signal.SIGHUP)  # its terminal closed
            _, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 130, err)
        run = json.loads((self.base / "run/report.json").read_text())
        self.assertEqual(run["status"], "interrupted")
        slow = [p for p in self.prompts() if "SLOWME" in p["prompt"]]
        with self.assertRaises(ProcessLookupError):
            os.kill(slow[0]["pid"], 0)
        self.assert_claude_child_gone()
        self.assert_clean()

    def test_local_reports_without_a_ledger(self):
        for label, flags in (("default", ()), ("legacy", ("--no-log",))):
            with self.subTest(label=label):
                folder = self.base / label
                builders = ("--builder", "codex:gpt-6.2-sol:high", "--builder", "Claude:Opus")
                result, _ = self.run_tool("--finder", "claude:sonnet", "--verify-max", "0",
                                          "--out", str(folder), *builders, *flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("review-log", result.stderr)
                report = json.loads((folder / "report.json").read_text())
                self.assertEqual(report["builders"], [{"family": "codex", "model": "gpt-6.2-sol", "effort": "high"},
                                                       {"family": "claude", "model": "opus", "effort": None}])
                self.assertIn("- Builder: codex gpt-6.2-sol (effort high), claude opus\n",
                              (folder / "report.md").read_text())
                self.assertIn(f"Report: {folder / 'report.md'}", result.stdout)

    def test_setup_errors(self):
        cases = [
            (["--context", "nothing/*.md"], "matches no file"),
            (["--finder", "gemini:pro"], "Bad agent spec"),
            (["--builder", "gemini:pro"], "Bad --builder"),
            (["--extra-findings", str(self.scope)], "--extra-findings"),
        ]
        for args, message in cases:
            with self.subTest(message):
                result, _ = self.run_tool(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
        result = subprocess.run(self.command("--range", "feature..feature"), env=self.env, capture_output=True,
                                text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Nothing to review", result.stderr)

    def test_checked_out_hook_and_configured_drivers_do_not_run(self):
        hook = self.repo / "hooks/post-checkout"
        hook.parent.mkdir()
        hook.write_text('#!/bin/sh\ntouch "$REVIEW_GIT_PROBE"\ncat\n')
        hook.chmod(0o755)
        (self.repo / ".gitattributes").write_text("calc.py filter=probe diff=probe\n")
        git = ("-C", str(self.repo))
        self.git(*git, "add", ".")
        self.git(*git, "commit", "-qm", "add hook and attributes")
        self.git(*git, "config", "core.hooksPath", "hooks")
        self.git(*git, "config", "core.fsmonitor", str(hook))
        self.git(*git, "config", "filter.probe.smudge", "hooks/post-checkout")
        self.git(*git, "config", "filter.probe.required", "true")
        self.git(*git, "config", "diff.probe.textconv", "hooks/post-checkout")
        marker = self.base / "review-git-probe"
        self.env["REVIEW_GIT_PROBE"] = str(marker)
        result, _ = self.run_tool("--finder", "claude:sonnet", "--verify-max", "0", "--keep-worktrees")
        self.assertEqual(result.returncode, 0, result.stderr)
        tree = self.base / "run/worktrees/finders"
        self.assertTrue((tree / "hooks/post-checkout").is_file())
        self.assertEqual((tree / "calc.py").read_text(), (self.repo / "calc.py").read_text())
        self.assertFalse(marker.exists())

    def test_concurrent_reviews_claim_distinct_report_folders(self):
        ready = threading.Barrier(2)

        def prepare(out=None):
            args = rv.arguments(["-C", str(self.repo), "--range", "main..HEAD"] + (["--out", str(out)] if out else []))
            ready.wait(timeout=5)
            try:
                return Path(rv.prepare(args)["folder"])
            except rv.SetupError as error:
                return str(error)

        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.base / "st")}), \
                patch.object(rv.dt, "datetime", wraps=datetime) as clock, ThreadPoolExecutor(2) as pool:
            clock.now.return_value = datetime(2026, 1, 1, 12, 0)
            paths = list(pool.map(lambda _: prepare(), range(2)))
            self.assertEqual(len(set(paths)), 2)
            self.assertTrue(all(path.is_dir() for path in paths), paths)
            explicit = self.base / "requested"
            outcomes = list(pool.map(prepare, [explicit, explicit]))
            self.assertIn(explicit, outcomes)
            self.assertTrue(any("already exists" in str(outcome) for outcome in outcomes), outcomes)

    def test_pr_fetch_uses_repository_resolved_by_gh(self):
        self.git("-C", str(self.repo), "remote", "add", "origin", "https://github.com/fork/project.git")
        base, head = "b" * 40, "a" * 40
        response = json.dumps({"url": "https://github.com/upstream/project/pull/42", "baseRefName": "main",
                               "baseRefOid": base, "headRefOid": head})
        checkout = self.base / "review-git"
        missing = subprocess.CompletedProcess([], 1)
        with patch.object(rv.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, response, "")) as gh, \
                patch.object(rv, "git_result", return_value=missing), patch.object(rv, "git") as git:
            self.assertEqual(rv.resolve_pr(self.repo, checkout, 42)[:2], (base, head))
        self.assertEqual(gh.call_args.args[0][:4], ["gh", "pr", "view", "42"])
        self.assertEqual(Path(gh.call_args.kwargs["cwd"]), self.repo)
        fetches = [call.args[-2:] for call in git.call_args_list if "fetch" in call.args]
        self.assertEqual(fetches, [("https://github.com/upstream/project.git", "refs/pull/42/head"),
                                   ("https://github.com/upstream/project.git", "refs/heads/main")])

    def test_pr_fetch_failure_names_both_repositories(self):
        response = json.dumps({"url": "https://github.com/upstream/project/pull/42", "baseRefName": "main",
                               "baseRefOid": "b" * 40, "headRefOid": "a" * 40})

        def git(checkout, *args, **kwargs):
            if "fetch" in args:
                raise rv.SetupError("git fetch: repository not found")
            return ""

        with patch.object(rv.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, response, "")), \
                patch.object(rv, "git_result", return_value=subprocess.CompletedProcess([], 1)), \
                patch.object(rv, "git", side_effect=git), \
                self.assertRaises(rv.SetupError) as raised:
            rv.resolve_pr(self.repo, self.base / "review-git", 42)
        self.assertIn("https://github.com/upstream/project.git", str(raised.exception))
        self.assertIn(str(self.repo), str(raised.exception))

    def test_pr_number_must_be_positive(self):
        for number in ("0", "-1"):
            result = subprocess.run(self.command()[:4] + ["--pr", number], env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("--pr must be a positive pull request number", result.stderr)
            self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
