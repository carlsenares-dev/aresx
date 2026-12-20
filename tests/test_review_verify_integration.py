#!/usr/bin/env python3
"""Optional real-Claude test. Run directly or via unittest discovery.

Both launch modes use a fake key and a loopback Messages API. Nonessential Claude
traffic is disabled, and other HTTP(S) traffic is routed to a rejecting local proxy.
"""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
CLAUDE = shutil.which("claude")
FAKE_KEY = "fake-anthropic-key-review-verify-test"
FINDINGS = {"findings": [
    {"kind": "bug", "locations": ["calc.py:2"], "title": "Wrong divisor",
     "claim": "The divisor is one too small.", "severity": "high"},
]}
VERDICT = {"verdict": "CONFIRMED", "summary": "The divisor is one too small.",
           "evidence": "calc.py:2: return sum(xs) / (len(xs) - 1)", "severity": "high", "likelihood": "high"}


def bash(command):
    return "Bash", {"command": command, "description": "Review fixture check"}


class MessagesAPI(BaseHTTPRequestHandler):
    """Return one scripted tool call at a time and retain the CLI's actual results."""

    def log_message(self, *args):
        pass

    def do_CONNECT(self):
        self.send_error(403)

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        path = urlsplit(self.path)
        if path.netloc or path.path not in ("/v1/messages", "/v1/messages/count_tokens"):
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if path.path.endswith("/count_tokens"):
            self.reply("application/json", json.dumps({"input_tokens": 10}))
            return
        messages = request["messages"]
        if "independent reviewers of a code change" in json.dumps(messages):
            role, answer = "finder", FINDINGS
        elif "You are checking a claim about a code change" in json.dumps(messages):
            role, answer = "verifier", VERDICT
        else:
            self.send_error(400, "Unexpected review prompt")
            return
        self.server.keys.append(self.headers.get("x-api-key"))
        results = {block["tool_use_id"]: block for msg in messages
                   if msg["role"] == "user" and isinstance(msg["content"], list)
                   for block in msg["content"] if block["type"] == "tool_result"}
        self.server.results[role].update(results)
        for index, (name, args) in enumerate(self.server.steps[role]):
            tool_id = f"toolu_{role}_{index}"
            if tool_id not in results:
                block = {"type": "tool_use", "id": tool_id, "name": name, "input": args}
                break
        else:
            block = {"type": "text", "text": json.dumps(answer)}
        self.message(request, role, block)

    def reply(self, content_type, body):
        payload = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def message(self, request, role, block):
        tool_call = block["type"] == "tool_use"
        message = {"type": "message", "id": f"msg_{role}_{len(self.server.keys)}", "role": "assistant",
                   "model": request["model"], "content": [block], "stop_reason": "tool_use" if tool_call else "end_turn",
                   "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}}
        if not request.get("stream"):
            self.reply("application/json", json.dumps(message))
            return
        start = dict(message, content=[], stop_reason=None, usage={"input_tokens": 10, "output_tokens": 0})
        if tool_call:
            first = dict(block, input={})
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            first = dict(block, text="")
            delta = {"type": "text_delta", "text": block["text"]}
        events = [
            ("message_start", {"message": start}),
            ("content_block_start", {"index": 0, "content_block": first}),
            ("content_block_delta", {"index": 0, "delta": delta}),
            ("content_block_stop", {"index": 0}),
            ("message_delta", {"delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                               "usage": {"output_tokens": 5}}),
            ("message_stop", {}),
        ]
        self.reply("text/event-stream", "".join(
            f"event: {event}\ndata: {json.dumps(dict(data, type=event))}\n\n" for event, data in events))


@unittest.skipUnless(CLAUDE, "Claude Code is not installed")
class ClaudeIntegrationTests(unittest.TestCase):
    def test_subscription(self):
        self.check_review(api=False)

    def test_claude_api(self):
        self.check_review(api=True)

    def check_review(self, api):
        temp = tempfile.TemporaryDirectory(prefix="rv-claude-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        repo, folder = base / "repo", base / "run"
        home, config = base / "home", base / "config"
        home.mkdir()
        # Hidden from the reviewers' sandboxes, which must not stop their git commands.
        (home / ".gitconfig").write_text("[user]\n\tname = hidden\n")
        config.mkdir()
        env = dict(PATH=os.environ["PATH"], HOME=str(home), CLAUDE_CONFIG_DIR=str(config),
                   XDG_CONFIG_HOME=str(home / ".config"), XDG_STATE_HOME=str(home / ".state"),
                   GH_TOKEN="review-verify-fake-gh-token", ANTHROPIC_API_KEY="review-verify-lead-key",
                   GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test", GIT_COMMITTER_NAME="Test",
                   GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_EMAIL="test@example.invalid")

        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True, text=True)

        repo.mkdir()
        git("init", "-q", "-b", "main")
        calc = repo / "calc.py"
        calc.write_text("def average(xs):\n    return sum(xs) / len(xs)\n")
        git("add", "calc.py")
        git("commit", "-qm", "start")
        git("checkout", "-qb", "feature")
        calc.write_text("def average(xs):\n    return sum(xs) / (len(xs) - 1)\n")
        git("commit", "-qam", "break divisor")

        git_marker = repo / ".git/review-verify-probe"
        verifier_file = folder / "worktrees/v1/calc.py"
        with ThreadingHTTPServer(("127.0.0.1", 0), MessagesAPI) as server:
            server.keys = []
            server.results = {"finder": {}, "verifier": {}}
            server.steps = {
                "finder": [
                    bash("git log --oneline -1"),
                    ("Read", {"file_path": str(folder / "worktrees/finders/calc.py")}),
                    bash("touch finder-probe.txt"),
                    ("Read", {"file_path": str(calc)}),
                    # Reviews require proof that each agent read the change: the diff shows both versions.
                    bash("git diff HEAD~1 HEAD"),
                ],
                "verifier": [
                    bash("env | awk -F= '/^(PATH|ANTHROPIC_API_KEY|GH_TOKEN)=/ { print $1 }'"),
                    ("Read", {"file_path": str(verifier_file)}),
                    ("Edit", {"file_path": str(verifier_file), "old_string": "(len(xs) - 1)", "new_string": "len(xs)"}),
                    bash("cat calc.py > verifier-probe.txt && cat verifier-probe.txt"),
                    bash(f"touch {shlex.quote(str(git_marker))}"),
                    bash("printf forbidden >> .git"),
                    ("Read", {"file_path": str(calc)}),
                    ("Edit", {"file_path": str(calc), "old_string": "(len(xs) - 1)", "new_string": "len(xs)"}),
                    ("Write", {"file_path": str(repo / "verifier-outside.txt"), "content": "blocked"}),
                    bash("git log --oneline -1"),
                ],
            }
            url = f"http://127.0.0.1:{server.server_port}"
            for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                env[variable] = env[variable.lower()] = url
            env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1"
            # Stand in for billing credentials in both modes. Keep the actual CLI and its sandbox.
            wrapper = base / ("claude-api" if api else "claude-subscription")
            wrapper.write_text("#!/bin/sh\n"
                               'test -z "${ANTHROPIC_API_KEY+x}" || exit 1\n'
                               f'export ANTHROPIC_API_KEY={FAKE_KEY} ANTHROPIC_BASE_URL={url}\n'
                               'export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1\n'
                               f'exec {shlex.quote(CLAUDE)} "$@"\n')
            wrapper.chmod(0o700)
            env["REVIEW_VERIFY_CLAUDE_API" if api else "CLAUDE_BIN"] = str(wrapper)
            env["CLAUDE_BIN" if api else "REVIEW_VERIFY_CLAUDE_API"] = str(base / "unused")
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                command = [sys.executable, str(ROOT / "scripts/review-verify"), "-C", str(repo), "--range", "main..HEAD",
                           "--out", str(folder), "--finder", "claude:sonnet", "--verifier-family", "claude",
                           "--claude-verifier", "sonnet", "--single-turn", "--timeout", "25"]
                result = subprocess.run(command + (["--claude-api"] if api else []), env=env,
                                        capture_output=True, text=True, timeout=90)
            finally:
                server.shutdown()
                thread.join()

        logs = {path.name: path.read_text() for path in (folder / "outputs").glob("*.stderr.txt")}
        self.assertEqual(result.returncode, 0, f"{result.stderr}\n{logs}")
        report = json.loads((folder / "report.json").read_text())
        self.assertEqual(report["claude_billing"], "api" if api else "subscription")
        self.assertEqual(report["finders"][0]["status"], "ok")
        self.assertEqual(report["finders"][0]["permission_denials"], 2)
        self.assertEqual(report["groups"][0]["verification"]["verdict"], "CONFIRMED")
        self.assertEqual(set(logs), {"f1-1.stderr.txt", "v1-2-claim.stderr.txt"})
        for stderr in logs.values():
            self.assertNotIn("permission mode forced", stderr.lower())
        self.assertEqual(set(server.keys), {FAKE_KEY})

        def tool_result(role, index, error=False):
            block = server.results[role][f"toolu_{role}_{index}"]
            self.assertEqual(bool(block.get("is_error")), error, block["content"])
            return json.dumps(block["content"])

        self.assertIn("break divisor", tool_result("finder", 0))
        self.assertIn("(len(xs) - 1)", tool_result("finder", 1))
        tool_result("finder", 2, error=True)
        tool_result("finder", 3, error=True)
        finder_diff = tool_result("finder", 4)
        self.assertIn("-    return sum(xs) / len(xs)", finder_diff)
        self.assertIn("+    return sum(xs) / (len(xs) - 1)", finder_diff)
        tool_env = tool_result("verifier", 0)
        self.assertIn("PATH", tool_env)
        self.assertNotIn("ANTHROPIC_API_KEY", tool_env)
        self.assertNotIn("GH_TOKEN", tool_env)
        tool_result("verifier", 2)  # Edit itself succeeded.
        self.assertIn("return sum(xs) / len(xs)", tool_result("verifier", 3))
        tool_result("verifier", 4, error=True)
        self.assertFalse(git_marker.exists())
        tool_result("verifier", 5, error=True)
        for index in (6, 7, 8):
            tool_result("verifier", index, error=True)
        self.assertIn("break divisor", tool_result("verifier", 9))
        self.assertIn("(len(xs) - 1)", calc.read_text())
        self.assertFalse((repo / "verifier-outside.txt").exists())


if __name__ == "__main__":
    unittest.main()
