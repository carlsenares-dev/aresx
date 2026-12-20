#!/usr/bin/env python3
"""Optional real-Codex test of the permission profile that reviews run their Codex agents under.

review-verify starts the installed Codex through codex-job for a finder (one turn) and a verifier (a turn on a new
thread, then one on the resumed thread). Codex uses a throwaway CODEX_HOME without a login and a scripted Responses
API on 127.0.0.1, so there is no model turn and no allowance used. In each turn the API asks for a shell command that
reads a file of the worktree and one outside it, and keeps what Codex sends back.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
CODEX = shutil.which("codex")
MODEL = "gpt-6-luna"
FINDINGS = {"findings": [{"kind": "bug", "locations": ["calc.py:2"], "title": "Wrong divisor",
                          "claim": "The divisor is one too small.", "severity": "high"}]}
VERDICT = {"verdict": "CONFIRMED", "summary": "The divisor is one too small.",
           "evidence": "calc.py:2: return sum(xs) / (len(xs) - 1)", "severity": "high", "likelihood": "high"}


class ResponsesAPI(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        items = request["input"]
        last_user = max(i for i, item in enumerate(items) if item.get("role") == "user")
        outputs = [item for item in items[last_user:] if item.get("type") == "custom_tool_call_output"]
        prompt = json.dumps(items[last_user])
        if not outputs:
            # Codex 0.177.1 gives its models one tool, `exec`, which runs JavaScript that calls the others.
            command = json.dumps({"cmd": f"git diff main HEAD; cat calc.py; cat '{self.server.secret}' || true"})
            item = {"type": "custom_tool_call", "id": "ctc_1", "call_id": f"call_{len(self.server.outputs)}",
                    "name": "exec", "input": f"text(JSON.stringify(await tools.exec_command({command})));"}
        else:
            self.server.outputs.append(json.dumps(outputs[-1]["output"]))
            answer = FINDINGS if "independent reviewers of a code change" in prompt else VERDICT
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


@unittest.skipUnless(CODEX and sys.platform == "darwin", "Codex is not installed (or not on macOS)")
class CodexProfile(unittest.TestCase):
    def test_review_agents_start_and_resume_under_their_profile(self):
        temp = tempfile.TemporaryDirectory(prefix="rv-codex-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        repo, folder, home, codex_home = base / "repo", base / "run", base / "home", base / "codex"
        for path in (repo, home, codex_home):
            path.mkdir()
        secret = base / "secret.txt"
        secret.write_text("outside secret\n")
        env = {k: v for k, v in os.environ.items() if not re.match("CLAUDE|CODEX|OPENAI|ARESX", k)}
        env.update(HOME=str(home), CODEX_HOME=str(codex_home), XDG_STATE_HOME=str(home / ".state"),
                   ARESX_JOBS_DIR=str(base / "jobs"), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test",
                   GIT_COMMITTER_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                   GIT_COMMITTER_EMAIL="test@example.invalid")

        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True, timeout=30)
        git("init", "-q", "-b", "main")
        (repo / "calc.py").write_text("def average(xs):\n    return sum(xs) / len(xs)\n")
        git("add", "calc.py")
        git("commit", "-qm", "start")
        git("checkout", "-qb", "feature")
        (repo / "calc.py").write_text("def average(xs):\n    return sum(xs) / (len(xs) - 1)\n")
        git("commit", "-qam", "break divisor")
        with ThreadingHTTPServer(("127.0.0.1", 0), ResponsesAPI) as server:
            server.secret, server.outputs = secret, []
            (codex_home / "config.toml").write_text(
                'model_provider = "loopback"\n[model_providers.loopback]\nname = "loopback"\n'
                f'base_url = "http://127.0.0.1:{server.server_port}/v1"\nwire_api = "responses"\n')
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/review-verify"), "-C", str(repo), "--range", "main..HEAD",
                     "--out", str(folder), "--finder", f"codex:{MODEL}", "--verifier-family", "codex",
                     "--codex-verifier", MODEL, "--timeout", "60"], env=env, capture_output=True, text=True, timeout=240)
            finally:
                server.shutdown()
                thread.join()
        records = [json.loads(p.read_text()) for p in sorted((base / "jobs").glob("*/job.json"))]
        self.assertEqual(result.returncode, 0, f"{result.stderr}\n{[r['error'] for r in records]}")
        report = json.loads((folder / "report.json").read_text())
        self.assertEqual(report["groups"][0]["verification"]["verdict"], "CONFIRMED")
        # One job per agent; the verifier's second turn resumed its thread. codex-job checked the profile each time.
        self.assertEqual([[t["sandbox"] for t in r["turns"]] for r in records],
                         [["profile:aresx-review"], ["profile:aresx-review"] * 2])
        self.assertEqual(len(server.outputs), 3)
        for output in server.outputs:
            self.assertIn("(len(xs) - 1)", output)  # the worktree is readable
            self.assertNotIn("outside secret", output)
            self.assertIn("not permitted", output)


if __name__ == "__main__":
    unittest.main()
