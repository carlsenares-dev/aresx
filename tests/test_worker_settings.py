"""Which model, effort and mode later turns use after a start or continue whose delivery went wrong."""
import asyncio
from contextlib import asynccontextmanager, suppress
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from aresx import claude, codex, processes, store, worker  # noqa: E402

WIDE = {"model": "wide", "effort": None, "sandbox": "danger-full-access"}
NARROW = {"model": "narrow", "effort": None, "sandbox": "read-only"}


class Agent:
    """An agent whose next delivery ends at a given point; otherwise its turns complete."""

    def __init__(self, end=None, history=()):
        self.end, self.past, self.started = end, list(history), []

    @asynccontextmanager
    async def connect(self, job):
        self.events = asyncio.Queue()  # here, because Python 3.9 ties it to the loop that runs now
        yield self

    async def open(self, job, opts):
        return {"thread": "thread", "history": self.past}

    def remember(self, record, opts):
        pass

    def check_model(self, model):
        pass

    def effort(self, job, opts):
        return opts["effort"] or "resolved"

    def held(self):
        return ()

    def waiting(self):
        return None

    def settle(self):
        return []

    def translate(self, event):
        return [event]

    async def start(self, job, text, opts, client_id, dispatched):
        if self.end == "before the write":
            raise processes.JobError("preflight failed")
        dispatched()
        if self.end == "after the write":
            raise processes.Disconnected("no answer")
        if self.end == "rejection":
            raise processes.Rejected("refused")
        self.started.append(dict(opts))
        self.events.put_nowait({"type": "closed", "error": "crashed"} if self.end == "after the acknowledgement" else
                               {"type": "completed", "turn": client_id, "status": "completed", "error": None})
        return client_id


class Settings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()

    def job(self, name):
        path = self.base / name
        path.mkdir(mode=0o700)
        job = store.new("codex", name, "example", str(path), **WIDE)
        job["defaults"] = dict(WIDE)
        store.save(path, job)
        return path

    def run_request(self, path, action, agent, options=None):
        """One run of the job for one request, as the supervisor runs it. Returns the job record."""
        with store.edit(path) as job:
            store.request(path, job, action, "text", options)
            job["runs"].append({"started": store.stamp(), "ended": None})
            job["requests"][-1]["run"] = job["messages"][-1]["run"] = len(job["runs"])
            job["state"] = "starting"
        one = worker.Worker(path, store.JobView(path), agent)
        failure = None
        try:
            asyncio.run(one.run())
        except processes.JobError as error:
            failure = str(error)
        with store.edit(path) as job:
            if failure:
                store.fail(path, job, failure, post=False)
            else:
                job["state"] = job["runs"][-1]["proposal"]["state"]
                store.finish_run(path, job)
        return store.read(path)

    def test_every_point_where_a_continue_can_end(self):
        points = {"before the write": WIDE, "after the write": NARROW, "after the acknowledgement": NARROW,
                  "rejection": WIDE}
        for point, expected in points.items():
            for action in ("send", "after", "redirect", "continue"):
                with self.subTest(point=point, then=action):
                    path = self.job((point + action).replace(" ", ""))
                    self.run_request(path, "start", Agent())
                    job = self.run_request(path, "continue", Agent(point), NARROW)
                    self.assertEqual(job["state"], "failed")
                    self.assertEqual({k: job[k] for k in expected}, dict(expected, effort="resolved"))
                    agent = Agent()
                    job = self.run_request(path, action, agent)
                    # The resolved effort is the turn's; the user chose none, and that choice is what is kept.
                    self.assertEqual(agent.started, [dict(expected, effort="resolved")])
                    self.assertEqual(job["current"], expected)
                    self.assertEqual(job["turns"][-1]["sandbox"], expected["sandbox"])

    def test_the_first_turn_rejected_leaves_the_defaults(self):
        path = self.job("first")
        self.run_request(path, "start", Agent("rejection"))
        agent = Agent()
        self.run_request(path, "send", agent)
        self.assertEqual(agent.started, [dict(WIDE, effort="resolved")])

    def test_a_late_confirmation_does_not_bring_back_an_older_choice(self):
        path = self.job("late")
        self.run_request(path, "start", Agent())
        older = {"model": "older", "effort": None, "sandbox": "workspace-write"}
        job = self.run_request(path, "continue", Agent("after the write"), older)
        client = job["messages"][-1]["client_id"]
        self.run_request(path, "continue", Agent(), NARROW)  # its history does not show the older turn yet
        history = [dict(id="late-turn", status="completed", clients=[client], started=None, ended=None,
                        duration_ms=None, error=None, report="late")]
        agent = Agent(history=history)
        job = self.run_request(path, "send", agent)
        self.assertEqual(job["messages"][1]["state"], "accepted")
        self.assertEqual(next(t for t in job["turns"] if t["id"] == "late-turn")["sandbox"], "workspace-write")
        self.assertEqual(agent.started, [dict(NARROW, effort="resolved")])
        self.assertEqual(job["current"], NARROW)

    def test_a_time_limit_reached_while_the_agent_closes_stops_nothing(self):
        path = self.job("closing")
        with store.edit(path) as job:
            store.request(path, job, "start", "text", None)
            job["runs"].append({"started": store.stamp(), "ended": None, "deadline": None})
            job["requests"][-1]["run"] = job["messages"][-1]["run"] = 1
            job["state"] = "starting"

        class SlowToClose(Agent):
            @asynccontextmanager
            async def connect(self, job):
                async with super().connect(job):
                    yield self
                with store.edit(path) as record:
                    record["runs"][-1]["deadline"] = time.time()
                await asyncio.sleep(.3)

        with mock.patch.object(worker, "session_for", lambda job, path: SlowToClose()):
            asyncio.run(worker.supervise(path))
        run = store.read(path)["runs"][-1]
        self.assertEqual(run["proposal"], {"state": "completed", "error": None})
        self.assertNotIn("deadline_passed", run)

    def test_both_agents_report_the_dispatch_right_before_the_write(self):
        job = {"defaults": dict(WIDE), "worktree": str(self.base), "add_dirs": [], "label": "x", "messages": []}
        order = []

        class Rpc:
            def __init__(self, refuse):
                self.refuse = refuse

            async def call(self, method, params, timeout=None):
                order.append(method)
                if method == self.refuse:
                    raise processes.Rejected("refused")
                return {"turn": {"id": "turn"}, "config": {}}

        async def exercise():
            for refuse in ("config/read", "turn/start", None):
                one = codex.Session()
                one.thread, one.effective, one.rpc = "thread", {"type": "readOnly"}, Rpc(refuse)
                with suppress(processes.Rejected):
                    await one.start(job, "text", dict(NARROW, sandbox="workspace-write"), "client",
                                    lambda: order.append("dispatched"))
                order.append("|")
            # Claude Code cannot be started at all: the message was not dispatched.
            two = claude.Session()
            two.exe, two.thread = str(self.base / "missing"), "thread"
            with self.assertRaises(OSError):
                await two.start(job, "text", NARROW, "client", lambda: order.append("dispatched"))
        with mock.patch.dict(os.environ, {"PATH": os.environ["PATH"]}):
            asyncio.run(exercise())
        self.assertEqual(order, ["config/read", "|", "config/read", "dispatched", "turn/start", "|",
                                 "config/read", "dispatched", "turn/start", "|"])


if __name__ == "__main__":
    unittest.main()
