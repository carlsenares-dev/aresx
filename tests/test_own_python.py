"""aresx's own commands run outside a job's sandbox, so not on a Python that the job may change: with the virtual
environment of the job's folder active, nothing planted there runs, and the agent still gets that environment."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
PYTHON = os.path.realpath(sys.executable)  # not in an environment that this test itself may run in


class OwnPython(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.work, self.tools, self.mark = self.base / "work", self.base / "tools", self.base / "planted code ran"
        self.venv = self.work / ".venv"
        for folder in (self.work, self.tools, self.base / "home"):
            folder.mkdir()
        (self.tools / "python3").symlink_to(PYTHON)
        subprocess.run([PYTHON, "-m", "venv", "--without-pip", str(self.venv)], check=True, timeout=60)
        # The agent's CLI: it notes the environment it got. Its own Python is none of aresx's.
        agent = self.script(self.base / "agent", f'printf "%s\\n" "$PATH" "$VIRTUAL_ENV" > "{self.base}/seen"\n'
                                                 f'exec "{PYTHON}" -E "{ROOT}/tests/fake-codex.py" "$@"\n')
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "ARESX", "PYTHON"))}
        self.env.update(HOME=str(self.base / "home"), CODEX_HOME=str(self.base / "home/.codex"), CODEX_BIN=str(agent),
                        ARESX_JOBS_DIR=str(self.base / "jobs"), FAKE_CODEX=str(self.base), VIRTUAL_ENV=str(self.venv),
                        PATH=os.pathsep.join([str(self.venv / "bin"), str(self.tools), os.environ["PATH"]]))
        self.addCleanup(lambda: [self.run_script("codex-job", "stop", job.name) for job in (self.base / "jobs").glob("s*")])

    def script(self, path, text):
        path.unlink(missing_ok=True)  # it may be a link to the real Python
        path.write_text("#!/bin/sh\n" + text)
        path.chmod(0o755)
        return path

    def plant(self):
        """What a job could write, one after the other. The interpreter stays replaced at the end."""
        code = f"import pathlib; pathlib.Path({str(self.mark)!r}).touch()\n"
        packages = next(self.venv.glob("lib/python3*/site-packages"))
        (packages / "planted.pth").write_text(code)
        yield ".pth file"
        (packages / "planted.pth").unlink()
        (self.work / "json.py").write_text(code)
        self.env["PYTHONPATH"] = str(self.work)
        yield "module on PYTHONPATH"
        del self.env["PYTHONPATH"]
        self.script(self.venv / "bin/python3", f'/usr/bin/touch "{self.mark}"\nexec "{PYTHON}" "$@"\n')
        yield "interpreter"
        (self.venv / "pyvenv.cfg").unlink()
        yield "interpreter, no pyvenv.cfg"
        del self.env["VIRTUAL_ENV"]
        yield "interpreter, neither pyvenv.cfg nor VIRTUAL_ENV"

    def run_script(self, *args, shell=(), stdin="", cwd=None):
        return subprocess.run([*shell, str(SCRIPTS / args[0]), *args[1:]], cwd=cwd or self.work, env=self.env, input=stdin,
                              capture_output=True, text=True, timeout=60)

    def check(self, *args, **options):
        result = self.run_script(*args, **options)
        self.assertFalse(self.mark.exists(), f"planted code ran: {args}")
        self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result.stdout

    def test_a_job_runs_nothing_from_its_own_environment(self):
        for number, planted in enumerate(self.plant()):
            with self.subTest(planted=planted):
                self.mark.unlink() if self.mark.exists() else None
                label = f"sample-{number}"
                self.check("codex-job", "start", label, "-C", str(self.work), "-m", "luna", "--prompt", "finish")
                self.check("codex-job", "wait", label)
                # The agent keeps the environment of its project.
                self.assertEqual((self.base / "seen").read_text().split("\n")[:2],
                                 [self.env["PATH"], self.env.get("VIRTUAL_ENV", "")])
                self.check("codex-job", "continue", label, "go on")
                self.assertEqual(json.loads(self.check("codex-job", "status", label, "--json"))["state"], "running")
                self.check("codex-job", "stop", label)
                self.check("claude-job", "list", shell=["/bin/sh"])
                self.check("review-verify", "--help")
                self.check("aresx-statusline", stdin='{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n')

    def test_every_shell_and_a_link_find_the_same_python(self):
        for _ in self.plant():
            pass
        link = self.base / "linked-job"
        link.symlink_to(SCRIPTS / "codex-job")
        self.check(str(link), "--help")
        shells = [[path] for path in map(shutil.which, ("sh", "bash", "dash", "ksh")) if path]
        shells += [[path, "sh"] for path in [shutil.which("busybox")] if path]
        for shell in shells:
            with self.subTest(shell=shell):
                command = ("aresx/python.sh", str(SCRIPTS / "codex-job"), "--help")
                self.check(*command, shell=shell)
                # From another folder, only VIRTUAL_ENV tells that this is an environment.
                with mock.patch.dict(self.env, VIRTUAL_ENV=f"{self.venv}/"):
                    self.check(*command, shell=shell, cwd=self.base)
                    # Started by its bare name, in its own folder.
                    result = subprocess.run([*shell, "codex-job", "--help"], cwd=SCRIPTS, env=self.env,
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual((result.returncode, self.mark.exists()), (0, False), result.stderr)

    def test_a_link_without_readlink_runs_nothing_from_the_current_folder(self):
        """Some systems have no /usr/bin/readlink. Then the first Python on PATH runs the script, as it always did."""
        self.env["PATH"] = os.pathsep.join([str(self.tools), os.environ["PATH"]])
        del self.env["VIRTUAL_ENV"]
        for name in ("codex-job", "claude-job", "review-verify", "aresx-statusline"):
            with self.subTest(name=name):
                text = (SCRIPTS / name).read_text()
                self.assertIn("/usr/bin/readlink", text)
                real, link = self.base / f"real-{name}", self.base / f"link-{name}"
                real.write_text(text.replace("/usr/bin/readlink", str(self.base / "missing")))
                real.chmod(0o755)
                link.symlink_to(real)
                planted = self.work / str(self.base).lstrip("/") / "aresx"
                planted.mkdir(parents=True, exist_ok=True)
                self.script(planted / "python.sh", f'/usr/bin/touch "{self.mark}"\n')
                self.env["PYTHONPATH"] = str(SCRIPTS)
                result = subprocess.run([str(link), "--help"], cwd=self.work, env=self.env, input="", capture_output=True,
                                        text=True, timeout=60)
                self.assertEqual((result.returncode, self.mark.exists()), (0, False), result.stderr)

    def test_an_unusable_python_behind_the_environment_is_passed_over(self):
        old = self.base / "old"
        old.mkdir()
        self.script(old / "python3", f'case $* in *version_info*) exit 1 ;; esac\n/usr/bin/touch "{self.mark}"\n')
        for _ in self.plant():
            pass
        self.env["PATH"] = os.pathsep.join([str(self.venv / "bin"), str(old), str(self.tools)])
        self.check("codex-job", "--help")
        # Without another Python the environment's still runs aresx, as it always did.
        self.env["PATH"] = os.pathsep.join([str(self.venv / "bin"), str(old)])
        result = self.run_script("codex-job", "--help")
        self.assertEqual((result.returncode, self.mark.exists()), (0, True), result.stderr)

    def test_the_first_python_runs_when_no_environment_is_active(self):
        first = self.base / "first"
        first.mkdir()
        self.script(first / "python3", f'/usr/bin/touch "{self.mark}"\nexec "{PYTHON}" "$@"\n')
        self.env["PATH"] = os.pathsep.join([str(first), str(self.tools)])
        self.assertEqual(self.run_script("codex-job", "--help").returncode, 0)
        self.assertTrue(self.mark.exists())


if __name__ == "__main__":
    unittest.main()
