"""When the worker ends a run: only once the agent has nothing left to do and nobody has asked for more."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from aresx import store, worker  # noqa: E402

OPTIONS = {"model": "example", "effort": None, "sandbox": "read-only"}
TOKENS = {k: 1 for k in store.FIELDS}


def own_turn(text, status="completed"):
    return {"type": "own_turn", "total": TOKENS, "tokens": TOKENS, "status": status, "text": text}


class Agent:
    """Its turns complete at once. `then` lists what each look at its background work does and answers."""

    def __init__(self, *then):
        self.then, self.started = list(then), []

    @asynccontextmanager
    async def connect(self, job):
        self.events = asyncio.Queue()  # here, because Python 3.9 ties it to the loop that runs now
        yield self

    async def open(self, job, opts):
        return {"thread": "thread", "history": []}

    def remember(self, record, opts):
        pass

    def check_model(self, model):
        pass

    def effort(self, job, opts):
        return opts["effort"]

    def held(self):
        return ()

    def waiting(self):
        step = self.then.pop(0) if self.then and self.started else None  # nothing before the first turn
        return step() if callable(step) else step

    def settle(self):
        return []

    def translate(self, event):
        return [event]

    async def start(self, job, text, opts, client_id, dispatched):
        dispatched()
        self.started.append(text)
        for event in ({"type": "report", "turn": client_id, "text": f"answer to {text}"},
                      {"type": "completed", "turn": client_id, "status": "completed", "error": None}):
            self.events.put_nowait(event)
        return client_id


class End(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "sample"
        self.path.mkdir(mode=0o700)
        job = store.new("claude", "sample", "example", str(self.path), **OPTIONS)
        job["defaults"] = dict(OPTIONS)
        store.request(self.path, job, "start", "first")
        job["runs"].append({"started": store.stamp(), "ended": None, "background_wait": 5})
        job["requests"][-1]["run"] = job["messages"][-1]["run"] = 1
        job["state"] = "starting"
        store.save(self.path, job)

    def run_job(self, *then, timeout=10):
        self.agent = Agent(*then)

        async def run():
            await asyncio.wait_for(worker.Worker(self.path, store.JobView(self.path), self.agent).run(), timeout)
        asyncio.run(run())
        self.assertEqual(self.agent.then, [])
        return store.read(self.path)

    def report(self, turn=1):
        return (self.path / f"report-{turn}.md").read_text()

    def test_it_waits_as_long_as_the_agent_works_by_itself(self):
        seen = []

        def look(waiting):
            def step():
                seen.append(store.read(self.path)["runs"][-1].get("waiting"))
                return waiting
            return step
        job = self.run_job(look(worker.Waiting("one runs", ["one"], 4.9)), look(worker.Waiting("one ends", [], 0)),
                           look(None))
        self.assertEqual(seen, [None, "one runs", "one ends"])
        self.assertEqual(job["runs"][-1]["proposal"], {"state": "completed", "error": None})
        self.assertNotIn("unfinished", job["runs"][-1])

    def test_it_ends_at_the_limit_and_names_the_tasks(self):
        job = self.run_job(worker.Waiting("one runs", ["one"], 4.9), worker.Waiting("one runs", ["one"], 5))
        self.assertEqual(job["runs"][-1]["proposal"], {"state": "completed", "error": None})
        self.assertEqual(job["runs"][-1]["unfinished"], ["one"])
        self.assertIn("- one\n", self.report())

    def test_a_message_that_comes_just_before_the_end_is_answered_in_the_same_run(self):
        for action in ("send", "after", "redirect"):
            with self.subTest(action):
                self.setUp()

                def late():
                    with store.edit(self.path) as job:
                        store.request(self.path, job, action, "late")
                job = self.run_job(late)
                self.assertEqual(self.agent.started, ["first", "late"])
                self.assertEqual([t["outcome"] for t in job["turns"]], ["completed"] * 2)
                self.assertEqual([r["state"] for r in job["requests"]], ["accepted"] * 2)

    def test_a_stop_that_comes_just_before_the_end_is_not_overtaken(self):
        # `stop` and the time limit both leave this file.
        with self.assertRaises(asyncio.TimeoutError):
            self.run_job(lambda: store.stop_file(self.path, store.read(self.path)).touch(mode=0o600), timeout=1)
        self.assertNotIn("proposal", store.read(self.path)["runs"][-1])

    def test_an_event_that_comes_just_before_the_end_counts(self):
        job = self.run_job(lambda: self.agent.events.put_nowait(own_turn("noticed")))
        self.assertEqual(self.report(), "answer to first\n\nnoticed\n")
        self.assertEqual(job["token_total"], TOKENS)

    def test_the_last_turn_of_its_own_decides(self):
        cases = {("completed", "failed"): ("failed", "second", ["first"]),
                 ("failed", "completed"): ("completed", None, ["second"]),
                 ("interrupted",): ("completed", None, [])}
        for statuses, (state, error, texts) in cases.items():
            with self.subTest(statuses):
                self.setUp()
                steps = [lambda n=name, s=status: self.agent.events.put_nowait(own_turn(n, s))
                         for name, status in zip(("first", "second"), statuses)]
                job = self.run_job(*steps)
                self.assertEqual(job["runs"][-1]["proposal"], {"state": state, "error": error})
                self.assertEqual(job["turns"][0]["outcome"], "completed")
                self.assertEqual(self.report().strip().split("\n\n"), ["answer to first", *texts])


if __name__ == "__main__":
    unittest.main()
