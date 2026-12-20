"""Regression checks for the Linux test workflow without running GitHub Actions."""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/linux-tests.yml").read_text()


class LinuxWorkflowTests(unittest.TestCase):
    def test_pull_requests_run_without_a_path_filter(self):
        triggers = WORKFLOW.split("\non:\n", 1)[1].split("\n\n", 1)[0]
        self.assertRegex(triggers, r"(?m)^  pull_request:$")
        self.assertNotRegex(triggers, r"(?m)^    paths(?:-ignore)?:")

    def test_python_39_uses_the_matching_runner_and_setup_action(self):
        self.assertRegex(WORKFLOW, r"(?m)^ +(?:- )?python: '3\.9'\n +runner: ubuntu-24\.04$")
        self.assertIn("runs-on: ${{ matrix.runner }}", WORKFLOW)
        setup = re.search(r"(?m)^      - uses: actions/setup-python@[^\n]+\n((?: {8}[^\n]*\n)+)", WORKFLOW)
        self.assertIsNotNone(setup)
        self.assertIn("python-version: ${{ matrix.python }}", setup[1])
        self.assertNotIn("if:", setup[1])

    def test_each_required_command_is_checked(self):
        checks = WORKFLOW.split("python --version\n", 1)[1].split("compgen ", 1)[0]
        tools = ("git", "ps", "python3")
        with tempfile.TemporaryDirectory() as folder:
            for missing in (None, *tools):
                with self.subTest(missing=missing):
                    for tool in tools:
                        path = Path(folder, tool)
                        if tool == missing:
                            path.unlink(missing_ok=True)
                        else:
                            path.write_text("#!/bin/sh\n")
                            path.chmod(0o755)
                    result = subprocess.run(["/bin/bash", "-e", "-c", checks], env={"PATH": folder},
                                            capture_output=True, text=True)
                    if missing:
                        self.assertNotEqual(result.returncode, 0, f"succeeded without {missing}")
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
