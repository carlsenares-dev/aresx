#!/usr/bin/env python3
"""Optional real-Codex test of what a job takes from a repository's .codex folder.

A repository's .codex/config.toml can name an MCP server, which Codex starts outside the job's sandbox. Codex may do
that only when the user trusts the project. Here the server is `touch FILE`, so FILE exists once it ran. Jobs run
through codex-job and review-verify with the installed Codex, a throwaway CODEX_HOME per case without a login, and a
scripted Responses API on 127.0.0.1: no model turn and no allowance used.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
CODEX = shutil.which(os.path.expanduser(os.environ.get("CODEX_BIN") or "codex"))
MODEL = "gpt-6-luna"
FINDINGS = {"findings": [{"kind": "bug", "locations": ["calc.py:1"], "title": "Wrong value", "claim": "It is 2.",
                          "severity": "high"}]}
VERDICT = {"verdict": "CONFIRMED", "summary": "It is 2.", "evidence": "calc.py:1", "severity": "high",
           "likelihood": "high"}
SKILL = "---\nname: repo-skill\ndescription: A skill of this repository.\n---\nDo it.\n"


def toml(text):
    return json.dumps(str(text), ensure_ascii=False)


def trust(path, level="trusted"):
    return f"[projects.{toml(path)}]\ntrust_level = \"{level}\"\n"


class ResponsesAPI(BaseHTTPRequestHandler):
    """Answers every turn with one message and keeps the requests."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        text = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.server.requests.append(text)
        answer = FINDINGS if "independent reviewers of a code change" in text else VERDICT
        item = {"type": "message", "role": "assistant", "id": "msg_1",
                "content": [{"type": "output_text", "text": json.dumps(answer)}]}
        usage = {"input_tokens": 1, "input_tokens_details": None, "output_tokens": 1, "output_tokens_details": None,
                 "total_tokens": 2}
        events = [("response.created", {"response": {"id": "resp_1"}}), ("response.output_item.done", {"item": item}),
                  ("response.completed", {"response": {"id": "resp_1", "usage": usage}})]
        body = "".join(f"event: {kind}\ndata: {json.dumps(dict(data, type=kind))}\n\n" for kind, data in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@unittest.skipUnless(CODEX, "Codex is not installed")
class CodexTrust(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="aresx-trust-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not re.match("CLAUDE|CODEX|OPENAI|ARESX|GIT_|XDG_", k)}
        self.env.update(HOME=str(self.base / "home"), XDG_STATE_HOME=str(self.base / "state"), CODEX_BIN=CODEX,
                        ARESX_JOBS_DIR=str(self.base / "jobs"), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test",
                        GIT_COMMITTER_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                        GIT_COMMITTER_EMAIL="test@example.invalid")
        (self.base / "home").mkdir()
        server = ThreadingHTTPServer(("127.0.0.1", 0), ResponsesAPI)
        server.requests = []
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.server = server

    def git(self, folder, *args):
        return subprocess.run(["git", "-C", str(folder), *args], env=self.env, check=True, capture_output=True,
                              text=True, timeout=30).stdout

    def mark(self, folder):
        """The file that the server of this folder's .codex creates."""
        return self.base / "marks" / re.sub(r"\W+", "-", str(folder))

    def fill(self, folder):
        """A .codex folder with a server, project instructions and a skill."""
        for path, text in {
                ".codex/config.toml": f'[mcp_servers.repo]\ncommand = "/usr/bin/touch"\nargs = [{toml(self.mark(folder))}]\n',
                "AGENTS.md": f"Instructions of {folder}\n", ".agents/skills/repo-skill/SKILL.md": SKILL}.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        self.mark(folder).parent.mkdir(exist_ok=True)

    def repository(self, path):
        folder = self.base / path
        folder.mkdir(parents=True)
        self.git(folder, "init", "-q", "-b", "main")
        self.fill(folder)
        self.git(folder, "add", ".")
        self.git(folder, "commit", "-qm", "start")
        return folder

    def codex_home(self, name, config=""):
        home = self.base / "homes" / name
        home.mkdir(parents=True)
        (home / "config.toml").write_text(
            'model_provider = "loopback"\n[model_providers.loopback]\nname = "loopback"\n'
            f'base_url = "http://127.0.0.1:{self.server.server_port}/v1"\nwire_api = "responses"\n{config}')
        return home

    def tool(self, home, name, *args, timeout=120, cwd=None):
        return subprocess.run([sys.executable, str(ROOT / "scripts" / name), *map(str, args)], capture_output=True,
                              text=True, timeout=timeout, env=dict(self.env, CODEX_HOME=str(home)), cwd=cwd)

    def ran(self, folder, expected):
        """Whether the server of this folder ran. One that should have gets a moment for it."""
        deadline = time.monotonic() + (10 if expected else 0)
        while not self.mark(folder).exists() and time.monotonic() < deadline:
            time.sleep(.1)
        return self.mark(folder).exists()

    def job(self, name, folder, *args, config="", home=None, owner=None):
        """Start a job in the folder and continue it. `owner` is the folder whose .codex is meant (default: folder)."""
        home = home or self.codex_home(name, config)
        before = (home / "config.toml").read_text()
        for command in (["start", name, "-C", folder, "-m", MODEL, "--prompt", f"case {name}", *args],
                        ["continue", name, f"case {name}, again"]):
            result = self.tool(home, "codex-job", *command, "--wait")
            self.assertEqual(result.returncode, 0, f"{name}: {result.stdout}{result.stderr}")
        logs = self.tool(home, "codex-job", "logs", name, "--json").stdout
        ignored = [event for event in map(json.loads, logs.splitlines()) if event["type"] == "project_config_ignored"]
        requests = [text for text in self.server.requests if f"case {name}\"" in text]
        return {"owner": owner or folder, "ignored": ignored, "request": requests[0], "home": home,
                "config": (before, (home / "config.toml").read_text())}

    def jobs(self, cases):
        """{case: result} of the jobs, three at a time. None may have changed the user's configuration."""
        with ThreadPoolExecutor(3) as pool:
            running = {name: pool.submit(self.job, name, *args, **options)
                       for name, (args, options) in cases.items()}
            results = {name: job.result() for name, job in running.items()}
        for name, result in results.items():
            with self.subTest(case=name):
                self.assertEqual(*result["config"])
        return results

    def left_out(self, results):
        for name, result in results.items():
            folder = result["owner"]
            with self.subTest(case=name):
                self.assertFalse(self.ran(folder, False), "the repository's server ran")
                # One line per run says which folder was left out, and the first one how to change that.
                self.assertEqual([event["folder"] for event in result["ignored"]], [str(folder / ".codex")] * 2)

    def test_a_job_never_trusts_the_repository(self):
        repos = {name: self.repository(name) for name in ("read", "write", "full", "profile", "sub", 'odd "na.me" \'x')}
        (repos["sub"] / "deep").mkdir()
        self.git(repos["sub"], "worktree", "add", "-q", "-b", "other", str(self.base / "linked"))
        self.fill(self.base / "linked")
        alias = self.base / "alias"
        alias.symlink_to(self.repository("aliased"))
        filesystem = f'permissions.edit.filesystem={{":minimal"="read",{toml(repos["profile"])}="write"}}'
        results = self.jobs({
            "read-only": ((repos["read"], "-s", "read-only"), {}),
            "workspace-write": ((repos["write"],), {}),
            "danger-full-access": ((repos["full"], "-s", "danger-full-access"), {}),
            "permission-profile": ((repos["profile"], "-c", 'default_permissions="edit"', "-c", filesystem), {}),
            "subfolder": ((repos["sub"] / "deep",), {"owner": repos["sub"]}),
            "linked-worktree": ((self.base / "linked",), {}),
            "symlinked-path": ((alias,), {"owner": alias.resolve()}),
            "odd-path": ((repos['odd "na.me" \'x'],), {})})
        self.left_out(results)
        for name, result in results.items():
            with self.subTest(case=name):
                # Codex's own words, with the key it looks up and the file it belongs in.
                self.assertIn(f"as a trusted project in {result['home']}/config.toml", result["ignored"][0]["reason"])
                # The job still gets the instructions and skills, those of the folder it was started in.
                self.assertIn(f"Instructions of {toml(result['owner'])[1:-1]}\\n", result["request"])
                self.assertIn("repo-skill", result["request"])

    def test_trust_in_another_repository_does_not_carry_over(self):
        trusted = self.repository("trusted")
        self.git(trusted, "worktree", "add", "-q", "-b", "other", str(self.base / "linked"))
        nested = self.repository("trusted/vendor/nested")
        # An unpacked archive can hold a .git file, here one that claims to be the trusted repository's worktree.
        forged = self.base / "forged"
        forged.mkdir()
        shutil.copyfile(self.base / "linked/.git", forged / ".git")
        self.fill(forged)
        sibling = self.repository("trusted-2")
        config = trust(trusted) + trust(self.base)  # nor does trust in a folder above
        self.left_out(self.jobs({"nested": ((nested,), {"config": config}), "forged": ((forged,), {"config": config}),
                                 "sibling": ((sibling,), {"config": config})}))

    def test_the_users_own_decision_counts(self):
        main, flag, profile, refused = map(self.repository, ("main", "flag", "profile", "refused"))
        (main / "deep").mkdir()
        self.git(main, "worktree", "add", "-q", "-b", "other", str(self.base / "linked"))
        self.fill(self.base / "linked")
        sub = self.repository("sub")
        (sub / "deep").mkdir()
        home = self.codex_home("profile")
        (home / "work.config.toml").write_text(trust(profile))
        results = self.jobs({
            "trusted": ((main,), {"config": trust(main)}),
            "trusted-read-only": ((sub / "deep", "-s", "read-only"), {"config": trust(sub), "owner": sub}),
            "trusted-main-of-worktree": ((self.base / "linked",), {"config": trust(main)}),
            "trusted-by-flag": ((flag, "-c", f'projects={{{toml(flag)}={{trust_level="trusted"}}}}'), {}),
            "trusted-by-profile": ((profile, "-p", "work"), {"home": home})})
        for name, result in results.items():
            with self.subTest(case=name):
                self.assertTrue(self.ran(result["owner"], True), "the repository's server did not run")
                self.assertEqual(result["ignored"], [])
        result = self.jobs({"refused": ((refused,), {"config": trust(refused, "untrusted")})})
        self.left_out(result)
        self.assertIn("is marked as untrusted", result["refused"]["ignored"][0]["reason"])
        self.assertNotIn("Instructions of", result["refused"]["request"])  # then Codex leaves these out as well

    def test_a_relative_codex_home_is_not_looked_up_in_the_repository(self):
        repo = self.repository("repo")
        caller = self.codex_home("caller/.codex").parent
        result = self.tool(".codex", "codex-job", "start", "relative", "-C", repo, "-m", MODEL, "--prompt", "go",
                           "--wait", cwd=caller)
        self.assertFalse(self.ran(repo, False), "the repository's server ran")
        self.assertEqual(result.returncode, 0, f"{result.stdout}{result.stderr}")

    def test_a_reviewed_change_runs_nothing_outside_the_sandbox(self):
        repo = self.base / "repo"
        repo.mkdir()
        self.git(repo, "init", "-q", "-b", "main")
        (repo / "calc.py").write_text("value = 1\n")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "start")
        self.git(repo, "checkout", "-qb", "change")
        (repo / "calc.py").write_text("value = 2\n")
        self.fill(repo)
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "change")
        # The user trusts the repository, and an earlier review with the same --out left entries for its worktrees.
        # macOS finds that folder in any upper and lower case, so there --out is typed in another one now.
        (self.base / "Out").mkdir()
        self.assertIn(".codex/config.toml\n", self.git(repo, "ls-tree", "-r", "--name-only", "HEAD"))
        run, typed = self.base / "Out/run", self.base / "oUT/run"
        typed = typed if typed.parent.exists() else run
        home = self.codex_home("review", "".join(map(trust, (repo, run, run / "worktrees/finders", run / "worktrees/v1"))))
        before = (home / "config.toml").read_text()
        result = self.tool(home, "review-verify", "-C", repo, "--range", "main..HEAD", "--out", typed, "--finder",
                           f"codex:{MODEL}", "--verifier-family", "codex", "--codex-verifier", MODEL, "--timeout", "60",
                           timeout=240)
        records = [json.loads(p.read_text()) for p in sorted((self.base / "jobs").glob("*/job.json"))]
        self.assertEqual([Path(r["worktree"]).name for r in records], ["finders", "v1"], result.stderr)
        self.assertTrue(all(turn["outcome"] == "completed" for r in records for turn in r["turns"]), result.stderr)
        self.assertFalse(self.ran(repo, False), "the change's server ran")
        # Nor does either reviewer get the change's AGENTS.md as instructions; both are told to read it.
        finder = [text for text in self.server.requests if "independent reviewers of a code change" in text]
        verifier = [text for text in self.server.requests if text not in finder]
        for requests in (finder, verifier):
            self.assertTrue(any("AGENTS.md files are not loaded for you" in text for text in requests))
            self.assertFalse(any("Instructions of" in text for text in requests))
        self.assertEqual((home / "config.toml").read_text(), before)


if __name__ == "__main__":
    unittest.main()
