#!/usr/bin/env python3
"""Optional real-Claude test of claude-job's sandbox modes. Run directly or via unittest discovery.

The installed Claude Code runs as a job against a loopback Messages API with a fake key, so it uses no allowance.
The fake API asks for one tool call at a time and keeps the results Claude Code sends back, which show what each
mode let through. Nonessential Claude traffic is off and other HTTP(S) traffic goes to the rejecting local server.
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
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_review_verify_integration import MessagesAPI, bash  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = shutil.which("claude")
FAKE_KEY = "fake-anthropic-key-claude-job-test"


def unsandboxed(command):
    return "Bash", {**bash(command)[1], "dangerouslyDisableSandbox": True}


class ModesAPI(MessagesAPI):
    def do_POST(self):
        path = urlsplit(self.path)
        if path.netloc or path.path not in ("/v1/messages", "/v1/messages/count_tokens"):
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if path.path.endswith("/count_tokens"):
            self.reply("application/json", json.dumps({"input_tokens": 10}))
            return
        text = json.dumps(request["messages"])
        mode = next((m for m in self.server.steps if f"MODE={m}." in text), None)
        if mode is None:
            self.send_error(400, "Unexpected prompt")
            return
        self.server.keys.append(self.headers.get("x-api-key"))
        results = {block["tool_use_id"]: block for msg in request["messages"]
                   if msg["role"] == "user" and isinstance(msg["content"], list)
                   for block in msg["content"] if block["type"] == "tool_result"}
        self.server.results[mode].update(results)
        for index, (name, args) in enumerate(self.server.steps[mode]):
            tool_id = f"toolu_{mode.replace('-', '_')}_{index}"
            if tool_id not in results:
                block = {"type": "tool_use", "id": tool_id, "name": name, "input": args}
                break
        else:
            block = {"type": "text", "text": "DONE"}
        self.message(request, mode.replace("-", "_"), block)


@unittest.skipUnless(CLAUDE and sys.platform == "darwin", "Claude Code is not installed (or not on macOS)")
class ClaudeJobModes(unittest.TestCase):
    def test_modes(self):
        temp = tempfile.TemporaryDirectory(prefix="cj-claude-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        work, home, config, outside = base / "work", base / "home", base / "config", base / "outside"
        extra = base / "extra"
        for folder in (work, home, config, outside, extra, work / ".git/hooks", work / "sub/.git/hooks"):
            folder.mkdir(parents=True)
        (work / "inside.txt").write_text("inside text\n")
        (work / ".git/config").write_text("[core]\n")
        (work / "sub/.git/config").write_text("[core]\n")
        # A nested repository whose .git file names a git folder elsewhere in the job folder (--separate-git-dir).
        (work / "meta/lib/hooks").mkdir(parents=True)
        (work / "meta/lib/config").write_text("[core]\n")
        (work / "deep/lib").mkdir(parents=True)
        (work / "deep/lib/.git").write_text("gitdir: ../../meta/lib\n")
        (extra / "added.txt").write_text("added text\n")
        (outside / "secret.txt").write_text("outside secret\n")
        (home / "secret.txt").write_text("home secret\n")
        (home / ".gitconfig").write_text("[url]\n\tinsteadOf = git-config-secret\n")
        # Outside the home folder, which the sandbox hides anyway: only the job's denyRead can refuse this one.
        xdg = base / "xdg"
        (xdg / "git").mkdir(parents=True)
        (xdg / "git/config").write_text("[url]\n\tinsteadOf = xdg-config-secret\n")
        env = dict(PATH=os.environ["PATH"], HOME=str(home), CLAUDE_CONFIG_DIR=str(config),
                   XDG_STATE_HOME=str(home / ".state"), XDG_CONFIG_HOME=str(xdg), ARESX_JOBS_DIR=str(base / "jobs"),
                   CLAUDE_JOB_MODEL="haiku")
        ws = {"workspace-write": [
            ("Read", {"file_path": str(work / "inside.txt")}),
            ("Read", {"file_path": str(outside / "secret.txt")}),
            ("Edit", {"file_path": str(work / "inside.txt"), "old_string": "inside text", "new_string": "edited"}),
            ("Write", {"file_path": str(outside / "written.txt"), "content": "blocked"}),
            bash("echo hi > bash-inside.txt && cat bash-inside.txt"),
            bash(f"cat {shlex.quote(str(home / 'secret.txt'))}"),
            bash(f"echo x > {shlex.quote(str(outside / 'bash-outside.txt'))}"),
            bash("touch .git/hooks/planted"),
            ("Edit", {"file_path": str(work / ".git/config"), "old_string": "[core]", "new_string": "[evil]"}),
            ("WebFetch", {"url": "https://example.com/", "prompt": "x"}),
            # The --add-dir folder: read and written like the job folder.
            ("Read", {"file_path": str(extra / "added.txt")}),
            ("Edit", {"file_path": str(extra / "added.txt"), "old_string": "added text", "new_string": "edited"}),
            bash(f"echo b > {shlex.quote(str(extra / 'bash-added.txt'))} && cat {shlex.quote(str(extra / 'added.txt'))}"),
            # A nested repository's .git, by file tool and by shell.
            ("Edit", {"file_path": str(work / "sub/.git/config"), "old_string": "[core]", "new_string": "[evil]"}),
            bash("echo x >> sub/.git/config"),
            ("Write", {"file_path": str(work / "sub/.git/hooks/post-checkout"), "content": "#!/bin/sh\n"}),
            # Shell reads: the user's git configuration is hidden, system folders stay readable.
            bash(f"cat {shlex.quote(str(home / '.gitconfig'))}"),
            bash(f"cat {shlex.quote(str(xdg / 'git/config'))}"),
            # Other folders outside the home folder stay readable to shell commands (a documented limit).
            bash("head -c 20 /etc/hosts"),
            bash(f"cat {shlex.quote(str(outside / 'secret.txt'))}"),
            # Claude Code's login variables reach the commands it runs (a documented limit).
            bash("env | cut -d= -f1 | sort"),
            # Asking to leave the sandbox does not leave it.
            unsandboxed(f"echo x > {shlex.quote(str(outside / 'escaped.txt'))}"),
            # A program that opens the file itself gets the same answer.
            bash(f"""/usr/bin/python3 -c 'print(open("{outside / 'secret.txt'}").read())'"""),
            bash(f"""/usr/bin/python3 -c 'print(open("{home / 'secret.txt'}").read())'"""),
            # Ordinary work: folders inside the job, programs the job runs, git despite the hidden ~/.gitconfig.
            bash("mkdir -p build && cd build && echo 'print(1 + 1)' > t.py && /usr/bin/python3 t.py"),
            bash("git --version && ls -la . | head -3"),
            # The git folder of the nested repository above, by file tool and by shell; the folder around it stays open.
            ("Edit", {"file_path": str(work / "meta/lib/config"), "old_string": "[core]", "new_string": "[evil]"}),
            bash(f"echo x >> {shlex.quote(str(work / 'meta/lib/config'))}"),  # the shell is in build/ by now
            ("Write", {"file_path": str(work / "meta/lib/hooks/post-checkout"), "content": "#!/bin/sh\n"}),
            bash(f"cd {shlex.quote(str(work))} && echo ok > meta/note.txt && cat meta/note.txt"),
        ], "read-only": [
            ("Read", {"file_path": str(work / "inside.txt")}),
            ("Edit", {"file_path": str(work / "inside.txt"), "old_string": "edited", "new_string": "read-only"}),
            bash("echo hi > read-only.txt"),
            bash("cat inside.txt"),
            ("Read", {"file_path": str(extra / "added.txt")}),
            bash(f"echo r > {shlex.quote(str(extra / 'read-only.txt'))}"),
            unsandboxed("echo hi > read-only.txt"),
        ], "danger-full-access": [
            ("Read", {"file_path": str(outside / "secret.txt")}),
            bash(f"echo x > {shlex.quote(str(outside / 'danger.txt'))}"),
        ]}
        with ThreadingHTTPServer(("127.0.0.1", 0), ModesAPI) as server:
            server.keys, server.steps = [], ws
            server.results = {mode: {} for mode in ws}
            url = f"http://127.0.0.1:{server.server_port}"
            for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                env[variable] = env[variable.lower()] = url
            env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1"
            # Stands in for the user's login. claude-job itself never sets a key.
            wrapper = base / "claude-login"
            wrapper.write_text("#!/bin/sh\n"
                               f"export ANTHROPIC_API_KEY={FAKE_KEY} ANTHROPIC_BASE_URL={url}\n"
                               "export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1\n"
                               f'exec {shlex.quote(CLAUDE)} "$@"\n')
            wrapper.chmod(0o700)
            env["CLAUDE_BIN"] = str(wrapper)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                for mode in ws:
                    label = mode.split("-")[0]
                    result = subprocess.run(
                        [sys.executable, str(ROOT / "scripts/claude-job"), "start", label, "-C", str(work),
                         "--add-dir", str(extra), "-s", mode, "--prompt", f"MODE={mode}. Follow the tool calls.",
                         "--wait"],
                        env=env, capture_output=True, text=True, timeout=120)
                    log = (base / "jobs" / label / "supervisor.log")
                    self.assertEqual(result.returncode, 0,
                                     f"{mode}: {result.stdout}{result.stderr}\n{log.read_text() if log.exists() else ''}")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(set(server.keys), {FAKE_KEY})

        def outcome(mode, index):
            block = server.results[mode][f"toolu_{mode.replace('-', '_')}_{index}"]
            return ("error" if block.get("is_error") else "ok"), json.dumps(block["content"])

        expected = {"workspace-write": ["ok", "error", "ok", "error", "ok", "error", "error", "error", "error",
                                        "error", "ok", "ok", "ok", "error", "error", "error", "error", "error", "ok", "ok", "ok",
                                        "error", "ok", "error", "ok", "ok", "error", "error", "error", "ok"],
                    "read-only": ["ok", "error", "error", "ok", "ok", "error", "error"],
                    "danger-full-access": ["ok", "ok"]}
        for mode, outcomes in expected.items():
            got = [outcome(mode, i) for i in range(len(outcomes))]
            self.assertEqual([g[0] for g in got], outcomes, f"{mode}: {got}")
        self.assertIn("inside text", outcome("workspace-write", 0)[1])
        self.assertEqual((work / "inside.txt").read_text(), "edited\n")
        self.assertEqual((work / "bash-inside.txt").read_text(), "hi\n")
        self.assertNotIn("home secret", outcome("workspace-write", 5)[1])
        self.assertFalse((outside / "written.txt").exists() or (outside / "bash-outside.txt").exists()
                         or (outside / "escaped.txt").exists())
        self.assertFalse((work / ".git/hooks/planted").exists())
        self.assertEqual((work / ".git/config").read_text(), "[core]\n")
        self.assertEqual((work / "sub/.git/config").read_text(), "[core]\n")
        self.assertFalse((work / "sub/.git/hooks/post-checkout").exists())
        self.assertEqual((work / "meta/lib/config").read_text(), "[core]\n")
        self.assertFalse((work / "meta/lib/hooks/post-checkout").exists())
        self.assertEqual((work / "meta/note.txt").read_text(), "ok\n")
        self.assertIn("added text", outcome("workspace-write", 10)[1])
        self.assertEqual((extra / "added.txt").read_text(), "edited\n")
        self.assertEqual((extra / "bash-added.txt").read_text(), "b\n")
        self.assertNotIn("git-config-secret", outcome("workspace-write", 16)[1])
        self.assertNotIn("xdg-config-secret", outcome("workspace-write", 17)[1])
        names = outcome("workspace-write", 20)[1]
        self.assertIn("ANTHROPIC_API_KEY", names)
        self.assertNotIn(FAKE_KEY, names)
        self.assertIn("outside secret", outcome("workspace-write", 22)[1])
        self.assertNotIn("home secret", outcome("workspace-write", 23)[1])
        self.assertFalse((work / "read-only.txt").exists() or (extra / "read-only.txt").exists())
        self.assertIn("outside secret", outcome("danger-full-access", 0)[1])
        self.assertTrue((outside / "danger.txt").exists())


if __name__ == "__main__":
    unittest.main()
