"""How claude.py follows Claude's turns: the recorded output of the real CLI (claude-traces.json), in the order it came
and in every other order that still makes sense, and whether the stand-in (fake-claude.py) prints the same."""
import asyncio
from itertools import count
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from aresx import claude, store  # noqa: E402
from aresx.worker import Worker  # noqa: E402

TRACES = json.loads((ROOT / "tests/claude-traces.json").read_text())["scenarios"]


def outputs(name):
    return [row["out"] for row in TRACES[name] if "out" in row]


def sent(name):
    return [row["in"] for row in TRACES[name] if row.get("in") in tuple("ABCD")]


def shape(event):
    """The part of an event that says what happened to a message or a turn, or None."""
    kind = event["type"]
    if kind == "command_lifecycle":
        return event["command_uuid"], event["state"]
    if kind == "control_response":
        return "receipt", tuple(event["response"]["response"]["cancelled"])
    if kind == "system" and event["subtype"] in ("init", "task_notification"):
        return (event["subtype"],)
    if kind == "result":
        origin = event.get("origin")
        return ("result", tuple(event.get("user_message_uuids", ())), event["is_error"], event.get("terminal_reason"),
                origin["kind"] if isinstance(origin, dict) else origin)
    return None


def raw(event):
    """A printed event as Session.translate gets it from the reader."""
    if event["type"] == "control_response":
        return {"type": "_cancelled", "clients": event["response"]["response"]["cancelled"]}
    return event


async def new_session():
    return claude.Session()


def session(messages):
    result = asyncio.run(new_session())  # in a loop, as the worker creates it: Python 3.9 ties its queue to one
    result.total = store.tokens()
    result.running = ("haiku", None, "danger-full-access")
    result.messages = dict.fromkeys(messages, "held")
    return result


def orders(events):
    """Every order of these events in which a message is started before its own turn's result and before its own end,
    and the turns end in the order they did."""
    before = {i: set() for i in range(len(events))}
    results = [i for i, e in enumerate(events) if e["type"] == "result"]
    started = {e["command_uuid"]: i for i, e in enumerate(events) if shape(e)[1:] == ("started",)}
    for earlier, later in zip(results, results[1:]):
        before[later].add(earlier)
    for i in results:
        before[i] |= {started[m] for m in events[i].get("user_message_uuids", ())}
    for i, event in enumerate(events):
        if event["type"] == "command_lifecycle" and event["state"] != "started" and event["command_uuid"] in started:
            before[i].add(started[event["command_uuid"]])

    def extend(done, chosen):
        if len(chosen) == len(events):
            yield [events[i] for i in chosen]
        for i in range(len(events)):
            if i not in done and before[i] <= done:
                yield from extend(done | {i}, [*chosen, i])
    return extend(frozenset(), [])


class Turns(unittest.TestCase):
    def follow(self, messages, events):
        """Apply the translated events to a strict model of the job and return what became of everything."""
        claude_session = session(messages)
        turns, dropped, own, total, opened = {}, {}, 0, None, None
        for event in events:
            for out in claude_session.translate(raw(event)):
                kind = out["type"]
                if kind == "opened":
                    # Only a turn that began with a later turn's message makes way for another (no real order does).
                    self.assertTrue(opened is None or out["turn"] in turns[opened]["members"], "two turns open at once")
                    opened = out["turn"]
                    self.assertEqual(out["clients"][0], opened)
                    self.assertIsNone(turns.get(opened, {}).get("status"), "opened again after it ended")
                    turns.setdefault(opened, {"members": set(), "status": None, "tokens": 0})
                if kind in ("opened", "joined"):
                    self.assertEqual(out["turn"], opened)
                    self.assertFalse(dropped.keys() & set(out["clients"]), "started after it was dropped")
                    for other in turns.values():
                        other["members"] -= set(out["clients"])
                    turns[opened]["members"] |= set(out["clients"])
                elif kind == "dropped":
                    for message in out["clients"]:
                        self.assertNotIn(message, dropped)
                        dropped[message] = out["state"]
                elif kind == "own_turn":
                    own, total = own + 1, out["total"]
                elif kind in ("usage", "report", "agent", "command", "completed"):
                    self.assertEqual(out["turn"], opened, "output of a turn that is not open")
                    if kind == "usage":
                        turns[opened]["tokens"] += out["tokens"]["input"]
                        total = out["total"]
                    if kind == "completed":
                        turns[opened]["status"], opened = out["status"], None
        self.assertIsNone(opened, "a turn stayed open")
        return {"turns": sorted((sorted(t["members"]), t["status"]) for t in turns.values()), "dropped": dropped,
                "own": own, "input": total["input"] if total else 0, "held": claude_session.held()}

    def expected(self, events):
        results = [shape(e) for e in events if e["type"] == "result"]
        started = {e["command_uuid"] for e in events if shape(e) and shape(e)[1:] == ("started",)}
        status = {"completed": "completed", "api_error": "failed", "aborted_tools": "interrupted",
                  "aborted_streaming": "interrupted"}
        return {"turns": sorted((sorted(ids), status[reason]) for _, ids, _, reason, _ in results if ids),
                "dropped": {e["command_uuid"]: "cancelled" for e in events
                            if e["type"] == "command_lifecycle" and e["state"] == "cancelled"
                            and e["command_uuid"] not in started},
                "own": sum(not ids for _, ids, *_ in results),
                "input": sum(e["usage"]["input_tokens"] for e in events if e["type"] == "result"), "held": []}

    def test_recorded_output(self):
        for name in TRACES:
            with self.subTest(name):
                if name == "killed_with_held_message":
                    continue  # its turn has no end: see test_a_process_that_ends
                self.assertEqual(self.follow(sent(name), outputs(name)), self.expected(outputs(name)))

    def test_every_order_gives_the_same_turns(self):
        total = 0
        for name in TRACES:
            # Only what moves messages and turns. `completed` says nothing new and would multiply the orders.
            events = [e for e in outputs(name) if e["type"] in ("result", "control_response") or
                      (e["type"] == "command_lifecycle" and e["state"] in ("started", "cancelled"))]
            if name == "killed_with_held_message":
                continue
            expected = self.expected(events)
            for number, order in enumerate(orders(events)):
                try:
                    self.assertEqual(self.follow(sent(name), order), expected)
                except AssertionError as error:
                    self.fail(f"{name}, order {number} {[shape(e) for e in order]}: {error}")
                total += 1
        self.assertGreater(total, 1000)

    def test_a_result_twice_or_out_of_place_changes_no_turn(self):
        first = {"type": "result", "subtype": "success", "is_error": False, "result": "ok", "terminal_reason": "completed",
                 "user_message_uuids": ["A"], "usage": {"input_tokens": 1, "output_tokens": 1}}
        start = {"type": "command_lifecycle", "command_uuid": "A", "state": "started"}
        # The same result again counts nothing; one that names no message of ours is Claude's own turn.
        for extra, own in ((first, 0), (dict(first, user_message_uuids=["unknown"]), 1),
                           (dict(first, user_message_uuids=None), 1)):
            result = self.follow(["A"], [start, start, first, extra])
            self.assertEqual((result["turns"], result["own"], result["input"]), ([(["A"], "completed")], own, 1 + own))

    def test_an_error_without_message_ids(self):
        """Claude writes the result of a turn that crashes by another path; a background turn's names its origin."""
        error = {"type": "result", "subtype": "error_during_execution", "is_error": True, "errors": ["crashed"],
                 "usage": {"input_tokens": 1, "output_tokens": 1}}
        start = {"type": "command_lifecycle", "command_uuid": "A", "state": "started"}
        self.assertEqual(self.follow(["A"], [start, error])["turns"], [(["A"], "failed")])
        with self.assertRaisesRegex(AssertionError, "stayed open"):
            self.follow(["A"], [start, dict(error, origin={"kind": "task-notification"})])
        result = self.follow(["A"], [error])  # before A started: not A's
        self.assertEqual((result["turns"], result["held"], result["own"]), ([], ["A"], 1))

    def test_a_process_that_ends(self):
        for complete in (True, False):
            one = session("ABC")
            one.messages["C"] = "sent"  # never acknowledged
            one.translate({"type": "command_lifecycle", "command_uuid": "A", "state": "started"})
            events = one.translate({"type": "_exit", "generation": 0, "error": "gone", "complete": complete})
            self.assertEqual([e["type"] for e in events], ["dropped", "closed"])
            self.assertEqual((events[0]["clients"], events[0]["state"], events[0]["never_started"]),
                             (["B", "C"] if complete else ["B"], "failed", complete))


class Bookkeeping(unittest.TestCase):
    """The worker's job record after the recorded output, and after the order that moves a message between turns."""

    def job(self, messages):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name).resolve() / "sample"
        path.mkdir(mode=0o700)
        job = store.new("claude", "sample", "example", str(path), "haiku", None, "read-only")
        job["runs"].append({"started": store.stamp(), "ended": None})
        for number, name in enumerate(messages):
            store.request(path, job, "send" if number else "start", f"message {name}")
            message = job["messages"][-1]
            message.update(client_id=name, delivery="steer" if number else "turn", dispatched_at=store.stamp(), run=1,
                           settings={k: job[k] for k in ("model", "effort", "sandbox")}, token_baseline=store.tokens())
            store.message_state(path, job, message, "held")
            job["requests"][-1]["state"] = "accepted" if number else "queued"
        store.save(path, job)
        worker = Worker(path, store.JobView(path), session(messages))
        worker.thread = "thread"
        return path, worker

    def run_events(self, name, events=None):
        path, worker = self.job(sent(name))
        for event in events or outputs(name):
            for out in worker.agent.translate(raw(event)):
                worker.notification(out)
        job = store.read(path)
        self.assertIsNone(worker.active)
        self.assertNotIn("queued", [r["state"] for r in job["requests"]])
        self.assertTrue(all(t["outcome"] and t["report"] for t in job["turns"]))
        return path, worker, job

    def test_messages_turns_reports_and_tokens(self):
        expected = {
            "steer_joins": ([1, 1], ["completed"], ["answer A and B"]),
            "held_message": ([1, 2], ["completed"] * 2, ["answer A", "answer B"]),
            "held_messages": ([1, 2, 2, 2], ["completed"] * 2, ["answer A", "answer B, C and D"]),
            "error_with_held_message": ([1, 2], ["failed", "completed"], ["", "answer B"]),
            "error_after_steer": ([1, 1, 2], ["failed", "completed"], ["", "answer C"]),
            "interrupt_after_steer": ([1, 1, None], ["interrupted"], [""]),
            "interrupt_races_held_messages": ([1, 2, 2], ["completed", "interrupted"], ["answer A", ""]),
            "interrupt_before_start": ([None, 1], ["completed"], ["answer B"]),
            "background_turn": ([1, 2], ["completed"] * 2, ["answer A", "answer B"]),
            "background_error": ([1, 2], ["completed"] * 2, ["answer A", "answer B"]),
            "steer_into_background_turn": ([1, 2], ["completed"] * 2, ["answer A", "task noticed, answer B"]),
            "redirect_during_background_turn": ([1, None, 2], ["completed"] * 2, ["answer A", "answer D"]),
        }
        for name, (turns, outcomes, reports) in expected.items():
            with self.subTest(name):
                path, worker, job = self.run_events(name)
                self.assertEqual([m["turn"] for m in job["messages"]], turns)
                self.assertEqual([m["state"] for m in job["messages"]],
                                 ["accepted" if t else "cancelled" for t in turns])
                self.assertEqual([bool(m.get("never_started")) for m in job["messages"]], [False] * len(turns))
                self.assertEqual([t["outcome"] for t in job["turns"]], outcomes)
                self.assertEqual([Path(t["report"]).read_text().strip() for t in job["turns"]], reports)
                results = [e for e in outputs(name) if e["type"] == "result"]
                self.assertEqual(job["token_total"]["input"], sum(e["usage"]["input_tokens"] for e in results))
                own = [e["usage"]["input_tokens"] for e in results if "user_message_uuids" not in e]
                rows = [json.loads(line) for line in (path.parent / "ledger.jsonl").read_text().splitlines()]
                self.assertEqual(sum(r["input"] for r in rows), job["token_total"]["input"] - sum(own))
                log = [json.loads(line) for line in (path / "events.jsonl").read_text().splitlines()]
                self.assertEqual(sum(e["type"] == "own_turn" for e in log), len(own))

    def test_a_repeated_result_adds_no_tokens_and_no_turn(self):
        events = outputs("held_message")
        first = next(e for e in events if e["type"] == "result")
        events.insert(events.index(first) + 1, first)
        path, _, job = self.run_events("held_message", events)
        results = [e for e in outputs("held_message") if e["type"] == "result"]
        self.assertEqual(job["token_total"]["input"], sum(e["usage"]["input_tokens"] for e in results))
        log = [json.loads(line) for line in (path / "events.jsonl").read_text().splitlines()]
        self.assertFalse(any(e["type"] == "own_turn" for e in log))
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 2])

    def test_a_steer_into_claudes_own_turn_gets_its_earlier_commands(self):
        path, _, _ = self.run_events("steer_into_background_turn")
        log = [json.loads(line) for line in (path / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["turn"] for e in log if e["type"] == "command"], [1, 2])

    def test_a_failed_run_stays_failed_whatever_order_a_cancellation_comes_in(self):
        start = {"type": "command_lifecycle", "command_uuid": "A", "state": "started"}
        failed = {"type": "result", "subtype": "error_during_execution", "is_error": True, "errors": ["overloaded"],
                  "terminal_reason": "api_error", "user_message_uuids": ["A"],
                  "usage": {"input_tokens": 1, "output_tokens": 1}}
        cancelled = {"type": "command_lifecycle", "command_uuid": "B", "state": "cancelled"}
        follow_up = {"type": "send --after B"}  # the worker starts B as a new turn, which Claude only holds
        for events in ([start, failed, cancelled], [start, cancelled, failed], [start, failed, follow_up, cancelled]):
            with self.subTest([e.get("state") or e["type"] for e in events]):
                path, worker = self.job(["A"] if follow_up in events else ["A", "B"])
                for event in events:
                    if event is follow_up:
                        self.begin_held(path, worker, "B")
                        continue
                    for out in worker.agent.translate(raw(event)):
                        worker.notification(out)
                job = store.read(path)
                self.assertEqual((worker.outcome, worker.failure), ("failed", "overloaded"))
                self.assertEqual([m["state"] for m in job["messages"]], ["accepted", "cancelled"])
                with store.edit(path) as record:
                    worker.seal(record)
                self.assertEqual(store.read(path)["runs"][-1]["proposal"], {"state": "failed", "error": "overloaded"})

    def begin_held(self, path, worker, name):
        """Queue `name` as a follow-up and let the worker start it as a new turn; Claude holds it, as its start does."""
        async def start(job, text, opts, client_id, dispatched):
            dispatched()
            worker.agent.messages[client_id] = "held"

        worker.agent.start = start
        with store.edit(path) as job:
            job["current"] = {k: job[k] for k in ("model", "effort", "sandbox")}
            req = store.request(path, job, "after", f"message {name}")
            job["messages"][-1]["client_id"] = name
        asyncio.run(worker.begin(store.read(path), req))
        self.assertEqual(store.read(path)["messages"][-1]["state"], "held")

    def test_a_message_counted_to_the_wrong_turn_first_is_moved(self):
        events = outputs("held_message")
        start = next(e for e in events if shape(e) == ("B", "started"))
        events.remove(start)
        events.insert(2, start)
        _, _, job = self.run_events("held_message", events)
        self.assertEqual([m["turn"] for m in job["messages"]], [1, 2])
        self.assertEqual([t["outcome"] for t in job["turns"]], ["completed", "completed"])

    def test_a_run_whose_only_message_is_cancelled_creates_no_turn(self):
        events = outputs("interrupt_before_start")[:3]
        path, worker = self.job(["A"])
        for event in events:
            for out in worker.agent.translate(raw(event)):
                worker.notification(out)
        job = store.read(path)
        self.assertEqual((job["turns"], job["messages"][0]["state"], job["requests"][0]["state"], worker.outcome),
                         ([], "cancelled", "failed", "interrupted"))


class StandIn(unittest.TestCase):
    """fake-claude.py prints what the real CLI printed."""

    def play(self, script):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        rows, changed, numbers = [], threading.Condition(), count()
        proc = subprocess.Popen([sys.executable, str(ROOT / "tests/fake-claude.py"), "--session-id", "session",
                                 "--dangerously-skip-permissions"], env=dict(os.environ, FAKE_CLAUDE=str(base)), text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)

        def read():
            for line in proc.stdout:
                with changed:
                    rows.append(shape(json.loads(line)))
                    changed.notify_all()

        def wait(check):
            with changed:
                self.assertTrue(changed.wait_for(check, 20), rows)

        reader = threading.Thread(target=read)
        reader.start()
        try:
            for step in script:
                action, _, value = step.partition(" ")
                if action == "send":
                    name, _, text = value.partition(" ")
                    packet = {"type": "user", "uuid": name, "message": {"content": text}}
                elif action == "interrupt":
                    packet = {"type": "control_request", "request_id": str(next(numbers)),
                              "request": {"subtype": "interrupt", "cancel_queued": True}}
                elif action == "reached":
                    while not (base / f"{value}.reached").exists():
                        wait(lambda: proc.poll() is None)
                    continue
                elif action == "open":
                    (base / value).touch()
                    continue
                elif action == "results":
                    wait(lambda: sum(bool(r) and r[0] == "result" for r in rows) >= int(value))
                    continue
                proc.stdin.write(json.dumps(packet) + "\n")
                proc.stdin.flush()
                if action == "send" and not value.endswith("unseen"):
                    wait(lambda: (name, "queued") in rows)
        finally:
            proc.stdin.close()
            proc.wait(20)
            reader.join()
            proc.stdout.close()
        return [r for r in rows if r]

    def test_same_events_as_the_recorded_ones(self):
        scripts = {
            "steer_joins": ["send A hold", "reached release", "send B also", "open release", "results 1"],
            "held_message": ["send A slow", "reached final", "send B next", "open final", "results 2"],
            "held_messages": ["send A slow", "reached final", "send B x", "send C x", "send D x", "open final", "results 2"],
            "error_with_held_message": ["send A slow fail", "reached final", "send B x", "open final", "results 2"],
            "interrupt_during_tool": ["send A hold", "reached release", "send B x", "send C x", "interrupt", "results 1",
                                      "send D x", "results 2"],
            "interrupt_after_steer": ["send A hold slow", "reached release", "send B x", "open release", "reached final",
                                      "send C x", "interrupt", "results 1"],
            "interrupt_during_final_text": ["send A slow", "reached final", "send B x", "interrupt", "results 1"],
            "background_done_during_turn": None,
            "steer_into_background_turn": ["send A background", "reached own", "send B x", "open own", "results 2"],
            "redirect_during_background_turn": ["send A background", "reached own", "send B x", "interrupt", "send D x",
                                                "results 3"],
        }
        for name, script in scripts.items():
            if script is None:
                continue
            with self.subTest(name):
                # When D's acknowledgement or A's own end come is a race in both.
                def settled(rows):
                    return [r for r in rows if r not in (("A", "cancelled"), ("D", "queued"))]
                self.assertEqual(settled(self.play(script)), settled([s for s in map(shape, outputs(name)) if s]))


if __name__ == "__main__":
    unittest.main()
