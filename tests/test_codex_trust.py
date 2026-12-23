"""What codex-job and review-verify send Codex so that a repository isn't trusted without its user, and what the job's
log says about it. test_codex_trust_integration.py checks what the installed Codex makes of it."""
import asyncio
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from aresx import codex, protocol, store, worker  # noqa: E402

loader = importlib.machinery.SourceFileLoader("review_verify_trust", str(ROOT / "scripts/review-verify"))
rv = importlib.util.module_from_spec(importlib.util.spec_from_loader("review_verify_trust", loader))
loader.exec_module(rv)

MODES = ("read-only", "workspace-write", "danger-full-access", "profile:edit")
REASON = "To load project-local config, add /repo as a trusted project in /home/config.toml."
LAYERS = [{"name": {"type": "sessionFlags"}, "config": {}},
          {"name": {"type": "project", "dotCodexFolder": "/repo/sub/.codex"}, "config": {}},
          {"name": {"type": "project", "dotCodexFolder": "/repo/.codex"}, "config": {}, "disabledReason": REASON},
          {"name": {"type": "user"}, "config": {}}]


class Codex:
    """The app-server's replies to what opening a thread asks."""

    def __init__(self, layers=LAYERS):
        self.layers, self.calls = layers, []

    async def models(self, provider):
        return ["luna"]

    async def call(self, method, params, timeout=None):
        self.calls.append((method, params))
        if method == "config/read":
            if self.layers is None:
                raise protocol.Rejected("unreadable configuration")
            return {"config": {}, "layers": self.layers}
        return {"thread": {"id": "thread"}, "approvalPolicy": "never", "sandbox": {"type": "workspaceWrite"},
                "activePermissionProfile": None if "sandbox" in params else {"id": "edit"}}


def opened(mode="workspace-write", thread=None, rpc=None, config=None):
    """(what open() reports, the thread call's method, its parameters)"""
    session = codex.Session()
    session.rpc, session.config = rpc or Codex(), config or {}
    job = {"worktree": "/repo/sub", "thread_id": thread, "messages": [], "turns": []}
    result = asyncio.run(session.open(job, {"model": "luna", "sandbox": mode}))
    return (result, *session.rpc.calls[-1])


class Trust(unittest.TestCase):
    def test_a_new_thread_names_no_folder(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                _, method, params = opened(mode)
                self.assertEqual(method, "thread/start")
                self.assertNotIn("cwd", params)

    def test_a_resumed_thread_keeps_the_jobs_folder(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                _, method, params = opened(mode, thread="thread")
                self.assertEqual((method, params["cwd"]), ("thread/resume", "/repo/sub"))

    def test_the_app_server_starts_in_the_jobs_folder(self):
        # Without a cwd in the request, this is what puts the thread there.
        async def run():
            with mock.patch.object(protocol, "binary", return_value="/bin/codex"), \
                    mock.patch.object(asyncio, "create_subprocess_exec", side_effect=OSError) as start:
                with self.assertRaises(OSError):
                    async with codex.Session().connect({"profile": None, "worktree": "/repo/sub", "config": []}):
                        pass
            return start.call_args
        self.assertEqual(asyncio.run(run()).kwargs["cwd"], "/repo/sub")

    def test_the_job_gets_an_absolute_codex_home(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(protocol, "binary", return_value="/bin/codex"):
            here = os.getcwd()
            self.addCleanup(os.chdir, here)
            os.chdir(temp)
            for given, expected in ((".codex", str(Path(temp).resolve() / ".codex")), ("/abs/home", "/abs/home"),
                                    ("", "")):
                with self.subTest(given=given), mock.patch.dict(os.environ, CODEX_HOME=given):
                    self.assertEqual(codex.environment()["CODEX_HOME"], expected)
            with mock.patch.dict(os.environ):
                os.environ.pop("CODEX_HOME", None)
                self.assertNotIn("CODEX_HOME", codex.environment())
            os.chdir(here)

    def test_ignored_folders_are_reported(self):
        for thread in (None, "thread"):
            self.assertEqual(opened(thread=thread)[0]["ignored_folders"], [{"folder": "/repo/.codex", "reason": REASON}])
        # Neither a refused reply nor one without layers stops the job.
        for layers in (None, []):
            self.assertEqual(opened(rpc=Codex(layers))[0]["ignored_folders"], [])
        # config/read doesn't know the settings of the job's -p profile, which can trust the project.
        projects = {"projects": {"/repo": {"trust_level": "trusted"}}}
        self.assertEqual(opened(config=projects)[0]["ignored_folders"], [])

    def test_the_log_names_each_ignored_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "job"
            path.mkdir(mode=0o700)
            job = store.new("codex", "trust", "lead", temp, "luna", None, "workspace-write")
            job["defaults"] = {k: job[k] for k in ("model", "effort", "sandbox")}
            request = store.request(path, job, "start", "prompt")
            store.save(path, job)
            agent = codex.Session()
            agent.rpc = Codex()
            asyncio.run(worker.Worker(path, store.JobView(path), agent).open(job, request))
            events = [json.loads(line) for line in (path / "events.jsonl").read_text().splitlines()]
            told = [(e["folder"], e["reason"]) for e in events if e["type"] == "project_config_ignored"]
            self.assertEqual(told, [("/repo/.codex", REASON)])

    def test_reviewers_treat_the_worktree_as_untrusted(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve() / 'dots.and "quotes"'
            folder.mkdir()
            (Path(temp) / "link").symlink_to(folder)
            for role in ("finder", "verifier"):
                args = rv.codex_permissions(role, Path(temp) / "link", temp, [])
                self.assertEqual(set(args[::2]), {"-c"})
                # One override of the whole table: a dotted key would not reach a path with dots or quotes.
                self.assertIn(f'projects={{{rv.toml_string(str(folder))}={{trust_level="untrusted"}}}}', args)
                if sys.version_info >= (3, 11):
                    import tomllib
                    self.assertEqual(tomllib.loads("\n".join(args[1::2]))["projects"],
                                     {str(folder): {"trust_level": "untrusted"}})

    def test_codex_reviewers_are_told_about_instructions_once(self):
        with tempfile.TemporaryDirectory() as temp:
            runner = mock.Mock(folder=Path(temp), agents=[], plan={"label_prefix": "rv", "git_common_dir": "/g",
                                                                   "source_objects": "/o"})
            runner.args = mock.Mock(timeout=1, lead=None)
            runner.cancel.is_set.return_value = False
            replies = mock.Mock(returncode=0, stdout='{"exit_code": 0}')
            for role in ("finder", "verifier"):
                with self.subTest(role=role), mock.patch.object(rv, "codex_review_install", return_value=(None, None)), \
                        mock.patch.object(rv.CodexAgent, "call", return_value=replies):
                    agent = rv.CodexAgent(runner, role, role, Path(temp), {"model": "m"})
                    agent.ask("First.", "1")
                    agent.ask("Second.", "2")
                    self.assertEqual(agent.tools.prompts, [f"{rv.AGENTS_NOTE}\n\nFirst.", "Second."])

    def test_the_run_folder_is_spelled_as_stored(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve() / "Folder"
            folder.mkdir()
            self.assertEqual(rv.as_stored(folder), folder)
            if (folder.parent / "fOLDER").exists():  # a file system that ignores case, as macOS has by default
                self.assertEqual(rv.as_stored(folder.parent / "fOLDER"), folder)


if __name__ == "__main__":
    unittest.main()
