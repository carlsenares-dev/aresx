"""When the worker ends a run: only once the agent has nothing left to do and nobody has asked for more."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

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

    def supervise(self, *then, agent=None):
        """As run_job, with the supervisor that also ends a run that was stopped or broke off."""
        self.agent = agent or Agent(*then)
        with store.edit(self.path) as job:
            job["owner"] = {"pid": os.getpid()}
        with mock.patch.object(worker, "session_for", lambda job, path: self.agent):
            asyncio.run(asyncio.wait_for(worker.supervise(self.path), 10))
        return store.read(self.path)

    def log(self, kind):
        lines = (self.path / "events.jsonl").read_text().splitlines()
        return [event for event in map(json.loads, lines) if event["type"] == kind]

    def stop(self):
        store.stop_file(self.path, store.read(self.path)).touch(mode=0o600)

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
            self.run_job(self.stop, timeout=1)
        self.assertNotIn("proposal", store.read(self.path)["runs"][-1])

    def test_a_stopped_run_does_not_say_that_tasks_were_cut_off(self):
        at_limit = worker.Waiting("one runs", ["one"], 5)

        def stopped_at_the_limit():
            self.stop()
            return at_limit

        def message_at_the_limit():
            with store.edit(self.path) as job:
                store.request(self.path, job, "after", "late")
            return at_limit

        class StoppedInTheSecondTurn(Agent):
            async def start(agent, job, text, *args):
                if text == "late":
                    self.stop()
                    args[-1]()
                    return "second"
                return await super().start(job, text, *args)

        for name, agent in (("at the limit", Agent(stopped_at_the_limit)),
                            ("in a later turn", StoppedInTheSecondTurn(message_at_the_limit, at_limit))):
            with self.subTest(name):
                self.setUp()
                job = self.supervise(agent=agent)
                self.assertEqual(agent.then, [])
                self.assertIn("proposal", job["runs"][-1])
                self.assertNotIn("unfinished", job["runs"][-1])
                self.assertEqual(self.log("background_unfinished"), [])
                self.assertEqual(self.report(), "answer to first\n")
                self.assertFalse((self.path / "report-2.md").exists())

    def test_the_report_is_extended_once_when_the_end_cannot_be_saved(self):
        save, failed = store.save, []

        def broken_once(path, job):
            if job["state"] == "finishing" and not failed:
                failed.append(True)
                raise OSError("disk full")
            save(path, job)
        with mock.patch.object(store, "save", broken_once):
            job = self.supervise(lambda: self.agent.events.put_nowait(own_turn("noticed")),
                                 worker.Waiting("one runs", ["one"], 5))
        self.assertTrue(failed)
        self.assertEqual(job["runs"][-1]["proposal"], {"state": "failed", "error": "disk full"})
        self.assertEqual(job["runs"][-1]["unfinished"], ["one"])
        self.assertEqual([self.report().count(text) for text in ("answer to first", "noticed", "- one\n")], [1, 1, 1])
        self.assertEqual(len(self.log("background_unfinished")), 1)

    LONG = worker.Waiting("one runs", ["one"], 99)  # without work for longer than the run waits

    def question(self, change=None):
        """Ask a question, or change the last one, as the server and `answer` do."""
        with store.edit(self.path) as job:
            if change is None:
                job["runs"][-1]["ask"] = 60
                store.add_question(self.path, job, "Which?")
            else:
                change(job["questions"][-1])

    def test_a_question_that_comes_just_before_the_end_holds_the_run(self):
        """The worker decided on the record from before the question; the record at the seal is what counts."""
        looks = []

        def asked():
            self.question()
            return self.LONG

        def look():
            looks.append(store.read(self.path)["runs"][-1].get("proposal"))
            return self.LONG

        def gone():
            self.question(lambda q: q.update(state="answered", ended=store.timestamp(time.time() - 6)))
            return self.LONG
        job = self.run_job(asked, look, look, gone, self.LONG)
        self.assertEqual(looks, [None, None])
        self.assertEqual(job["runs"][-1]["unfinished"], ["one"])

    def test_the_wait_for_a_subagent_counts_from_the_end_of_its_question(self):
        looks = []

        def asked():
            self.question()
            return self.LONG

        def end(seconds):
            def step():
                looks.append(store.read(self.path)["runs"][-1].get("proposal"))
                self.question(lambda q: q.update(state="expired", ended=store.timestamp(time.time() - seconds)))
                return self.LONG
            return step
        # Without work for 99 seconds, but the question ended 0 seconds ago, then 3, then 6 of the 5 the run waits.
        job = self.run_job(asked, end(0), end(3), end(6), self.LONG)
        self.assertEqual(looks, [None] * 3)
        self.assertEqual(job["runs"][-1]["unfinished"], ["one"])

    def test_an_open_question_holds_nothing_when_the_agent_is_done(self):
        def asked():
            self.question()
        job = self.run_job(asked)
        self.assertEqual([(q["state"], q["reason"]) for q in job["questions"]], [("withdrawn", "The run ended")])
        self.assertEqual([e["state"] for e in self.log("question_ended")], ["withdrawn"])

    def test_a_question_whose_server_died_holds_the_run_no_longer_than_it_waits(self):
        def asked():
            self.question()
            return self.LONG

        def late():
            self.question(lambda q: q.update(expires=store.timestamp(time.time() - store.QUESTION_GRACE - .1)))
            return self.LONG
        job = self.run_job(asked, late, self.LONG)
        self.assertEqual([q["state"] for q in job["questions"]], ["withdrawn"])
        self.assertEqual(job["runs"][-1]["unfinished"], ["one"])  # it ended although the subagent still ran

    def test_an_event_that_comes_just_before_the_end_counts(self):
        job = self.run_job(lambda: self.agent.events.put_nowait(own_turn("noticed")))
        self.assertEqual(self.report(), "answer to first\n\nnoticed\n")
        self.assertEqual(job["token_total"], TOKENS)

    def test_the_last_turn_of_its_own_decides(self):
        gone = "The agent then began a turn by itself, which failed: first"
        cases = {("completed", "failed"): ("failed", "second", ["first"]),
                 ("failed", "completed"): ("completed", None, [gone, "second"]),
                 ("failed", "failed"): ("failed", "second", [gone]),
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
                # Whatever became of them, their tokens count, in one row and in no turn of ours.
                counted = {k: len(statuses) for k in TOKENS}
                [row] = map(json.loads, (self.path.parent / "ledger.jsonl").read_text().splitlines())
                self.assertEqual({k: row[k] for k in TOKENS}, counted)
                self.assertEqual((store.summary(job)["tokens"], store.run_tokens(job)), (counted, counted))
                self.assertEqual(job["turns"][0]["tokens"], store.tokens())

    def test_the_reason_of_an_earlier_failure_takes_one_line(self):
        self.run_job(lambda: self.agent.events.put_nowait(own_turn("API Error:\n  overloaded\n", "failed")),
                     lambda: self.agent.events.put_nowait(own_turn("noticed")))
        self.assertEqual(self.report(), "answer to first\n\nThe agent then began a turn by itself, which failed: "
                                        "API Error: overloaded\n\nnoticed\n")


if __name__ == "__main__":
    unittest.main()
