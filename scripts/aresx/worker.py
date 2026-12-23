"""One supervisor serializes agent work. CLI commands append to its locked mailbox.

The mailbox, receipts, turns, reports and token accounting live here and are the same for every agent. What differs
per agent (how a turn starts, how a message reaches a running turn, how a turn is interrupted, and how its output and
token use are read) sits behind the small session interface that codex.py and claude.py implement:

    connect(job)            async context manager that owns the agent's process for this run
    open(job, opts)         check the model, start or resume the conversation: {"thread", "history"} and, for Codex,
                            "ignored_folders": the repository's .codex folders it leaves out, as {folder, reason}
    remember(record, opts)  keep what the opened conversation reported in the job record
    check_model(model)      refuse a model the agent does not offer
    effort(job, opts)       the effort a turn runs with (None when the agent picks its own)
    start(job, text, opts, client_id, dispatched)    start a turn with one message
    steer(turn_id, text, client_id, dispatched)      add a message to the running turn; raises TurnEnded when it is over
    interrupt(turn_id, timeout)         interrupt it; raises Retry when the agent cannot interrupt it yet
    held()                  the client ids of messages the agent has and has not started on
    waiting()               what the agent still does by itself between our turns (a Waiting), or None
    events, translate(raw)  a queue of raw agent output and its translation into the events below
    settle()                after the agent's process ended: the translated events that were still unread

start and steer call dispatched() right before they write the message: from then on the agent may act on it. They
return the id of the turn that has the message, or None when the agent only holds it (Claude decides by itself when a
message starts). An opened, joined or dropped event then says what became of it; until then the message is "held".
start raises Reopen, before dispatched(), when the conversation is open in a state the turn's settings can't change:
the worker then closes the agent's process and opens the conversation afresh with those settings.

Translated events are dicts with a "type": closed(error, and unfinished: background tasks, as in Waiting.tasks),
rate_limits(rate_limits), opened(turn, clients) and joined(turn, clients) when the agent starts on held messages, in a
new turn or in the open one, dropped(clients, state, reason, never_started) for messages it will not answer,
own_turn(total, tokens, status, text) for work the agent did without a message, and per turn: usage(total, and tokens
when the agent reports the turn's own use), agent(text), report(text), command(command, ...), files(paths),
error(error) and completed(status, error).
History entries are dicts: id, status, clients, started, ended, duration_ms, error, report.

A job's `current` holds the settings the user last chose and we tried to send: they are saved in the same write that
records the dispatch, so a lost acknowledgement or a crash cannot bring back an earlier, wider mode.

A run ends once no turn runs, no message is held or queued, and the agent does nothing by itself any more. While only
the last of these keeps it open, the job takes messages as an idle one does: they start a new turn. What the agent said
in turns of its own after the run's last turn is added to that turn's report when the run ends, and the background work
that it ends without is named there. seal() alone decides both.

A run that may ask (its record has `ask`) gets the `ask` tool: the sessions start ask.py's server with the agent, and
that server writes the questions into the job's record itself. The worker sees them there. An open question keeps a run
going as long as the agent still does something by itself, since the agent shows no sign of work while it waits for the
answer; the end of the run withdraws what is still open.
"""
import asyncio
from contextlib import suppress
import os
import time
from typing import List, NamedTuple
import uuid

from . import private, store
from .processes import Disconnected, JobError, Rejected


class TurnEnded(Rejected):
    """The turn a message was meant for has ended. The message was not delivered."""


class Retry(JobError):
    """The agent cannot act on the turn yet. Retrying may succeed."""


# How many seconds a run goes on for the agent's background tasks alone, unless its start or continue says otherwise.
BACKGROUND_WAIT = 600


class Waiting(NamedTuple):
    """What the agent still does by itself between our turns."""
    reason: str  # in words, for `status`
    tasks: List[str]  # its background tasks that still run, or that ended and it has not reported on yet
    idle: float  # seconds since one of them started, ended or showed work, or a turn ended; 0 while it works on a turn


class Reopen(JobError):
    """The open conversation keeps settings that the next turn must not run with. Nothing was sent; the request stays
    queued, and the conversation opens afresh for it."""
    request = None


def settings(job, req):
    """A turn's model, effort and sandbox: those of the latest start or continue, which may override them."""
    return dict(job.get("current") or job["defaults"], **req["options"])


def own_text(event):
    """What the report says about a turn that the agent took by itself, or None."""
    if event["status"] == "failed":
        return f"The agent then began a turn by itself, which failed: {' '.join(event['text'].split())[:300]}"
    return event["text"] if event["status"] == "completed" else None


def session_for(job, path):
    if job["agent"] == "claude":
        from .claude import Session
    else:
        from .codex import Session
    return Session(path)


class Worker:
    def __init__(self, path, view, agent=None):
        self.path = path
        self.view = view
        self.agent = agent
        self.stopping = False
        self.active = None
        self.thread = None
        self.outcome = "completed"
        self.failure = None
        self.own = []  # the agent's own turns since the last of ours
        self.unfinished = []  # background tasks the agent had not finished with when the run or the agent ended
        self.interrupted = False  # an interrupt was accepted, and no message sent since
        self.reported = False  # the last turn's report has what seal() adds to it

    async def open(self, job, req):
        opts = settings(job, req)
        opened = await self.agent.open(job, opts)
        self.thread = opened["thread"]
        with store.edit(self.path) as record:
            record["thread_id"] = self.thread
            active = self.confirm_history(record, opened["history"])
            self.agent.remember(record, opts)
            for ignored in opened.get("ignored_folders", []):
                store.event(self.path, record, "project_config_ignored", **ignored)
        if active:
            raise JobError("The resumed thread still has an active turn. Try again after it ends.")

    def upsert_turn(self, job, msg, turn_id):
        existing = next((t for t in job["turns"] if t["id"] == turn_id), None)
        if existing:
            return existing
        # A message sent into a running turn and then held back starts its own turn later than it was sent.
        started = store.stamp() if msg["delivery"] == "steer" else msg["dispatched_at"]
        turn = dict(msg["settings"], id=turn_id, thread_id=self.thread,
                    number=len(job["turns"]) + 1, started=started, ended=None,
                    run=msg["run"], dispatch_number=msg["number"], outcome=None, duration=None,
                    tokens=store.tokens(), tokens_known=False, report=None, error=None, posted=False,
                    token_baseline=msg["token_baseline"].copy())
        job["turns"].append(turn)
        return turn

    def confirm_history(self, job, turns):
        by_id = {t["id"]: t for t in turns}
        matches = {}
        for history in turns:
            for client in history["clients"]:
                matches.setdefault(client, set()).add(history["id"])
        for req in job["requests"]:
            if not req["message"]:
                continue
            msg = job["messages"][req["message"] - 1]
            if not msg.get("ack_pending") or msg["thread_id"] != self.thread:
                continue
            ids = matches.get(msg.get("client_id"), set())
            if not ids:
                continue
            if len(ids) != 1:
                msg["history_error"] = "Conflicting history for client message"
                continue
            turn_id = next(iter(ids))
            if msg.get("delivery") == "steer" and (
                    msg["expected_turn_id"] != turn_id or not any(t["id"] == turn_id for t in job["turns"])):
                msg["history_error"] = "History does not confirm the expected steer turn"
                continue
            turn = self.upsert_turn(job, msg, turn_id)
            turn["history_pending"] = True
            msg.update(ack_pending=False, turn=turn["number"], turn_id=turn_id)
            store.message_state(self.path, job, msg, "accepted")
            store.receipt(self.path, job, req, True, "Delivery confirmed by thread history")
        active = any(t["status"] == "active" for t in turns)
        for turn in job["turns"]:
            history = by_id.get(turn["id"])
            if not turn.get("history_pending") or not history:
                continue
            status = history["status"]
            if status not in ("completed", "interrupted", "failed"):
                continue
            if history["started"] is not None:
                turn["started"] = store.timestamp(history["started"])
            else:
                turn.setdefault("start_time_source", "dispatch")
            ended = turn["ended"]
            if history["ended"] is not None:
                ended = store.timestamp(history["ended"])
            elif not ended:
                turn["end_time_source"] = "observation"
            duration = history["duration_ms"]
            if history["report"] is not None:
                store.atomic(self.path / f"report-{turn['number']}.md", (history["report"] + "\n").encode())
            store.end_turn(self.path, job, turn, status, history["error"],
                           ended, duration / 1000 if duration is not None else None)
            turn["history_pending"] = False
            batch = job["runs"][turn["run"] - 1]
            batch["report"] = store.run_report(job, batch)
        store.ledger(self.path, job)
        return active

    def busy(self):
        """Whether a turn runs or the agent still has messages it will start on by itself."""
        return bool(self.active or self.agent.held())

    def goes_on(self, job, waiting):
        """Whether a run that is not busy goes on for what the agent still does by itself. An interrupt ends it:
        whoever sent it is not waiting for more, also when the last turn had failed and that stays the outcome.

        A subagent that waits for an answer shows no work, so its open question holds the run, and the time without
        work counts again from the moment the question ended."""
        if not waiting or self.interrupted or self.outcome == "interrupted":
            return False
        if store.open_questions(job):
            return True
        now = time.time()
        since = [max(0, now - store.epoch(q["ended"])) for q in job.get("questions") or []
                 if q["ended"] and q["run"] == len(job["runs"])]
        return min([waiting.idle, *since]) < job["runs"][-1].get("background_wait", BACKGROUND_WAIT)

    def reason(self, job, waiting):
        """What a run that is not busy waits for, in words for `status`, or None when it ends."""
        if not self.goes_on(job, waiting):
            return None
        asked = [f"question {q['number']}" for q in store.open_questions(job)]
        return f"Waiting for an answer to {', '.join(asked)}. {waiting.reason}" if asked else waiting.reason

    async def deliver(self, req, delivery, send, opts=None, chosen=None):
        """Give the agent a message. `opts` are a new turn's resolved settings, `chosen` the ones the user set with
        this start or continue."""
        client_id = self.view.read()["messages"][req["message"] - 1].get("client_id") or str(uuid.uuid4())
        before = {}

        def dispatched():
            if before:
                return  # a second attempt at the same delivery
            self.interrupted = False
            with store.edit(self.path) as job:
                before.update({k: job.get(k) for k in ("current", "model", "effort", "sandbox")})
                if opts:
                    job.update(opts)
                if chosen:
                    job["current"] = chosen  # later sends, follow-ups and redirects keep these
                job["messages"][req["message"] - 1].update(
                    client_id=client_id, ack_pending=True, dispatched_at=store.stamp(), job_id=job["id"],
                    run=len(job["runs"]), request=req["number"],
                    expected_turn_id=self.active if delivery == "steer" else None,
                    settings={k: job[k] for k in ("model", "effort", "sandbox")},
                    thread_id=self.thread, token_baseline=job["token_total"].copy(), delivery=delivery)
        try:
            return await send(client_id, dispatched)
        except Rejected:
            if before:
                with store.edit(self.path) as job:
                    job["messages"][req["message"] - 1]["ack_pending"] = False
                    if opts:
                        job.update(before)
            raise

    async def begin(self, job, req):
        msg = job["messages"][req["message"] - 1]
        opts = settings(job, req)
        chosen = dict(opts) if req["action"] in ("start", "continue") else None
        self.agent.check_model(opts["model"])
        opts["effort"] = self.agent.effort(job, opts)
        turn_id = await self.deliver(
            req, "turn", lambda client_id, dispatched: self.agent.start(job, msg["text"], opts, client_id, dispatched),
            opts, chosen)
        # The outcome and its error stay as they are until this turn ends: a message the agent only holds can still
        # be cancelled, and then the run ends as before it, a failed run with its error.
        with store.edit(self.path) as record:
            record.update(state="running", error=None)
            message = record["messages"][msg["number"] - 1]
            if turn_id is None:
                self.hold(record, message)  # the request is answered once the turn opens
            else:
                self.open_turn(record, turn_id, [message])

    def hold(self, job, message):
        message.update(ack_pending=False, turn=None, turn_id=None)
        store.message_state(self.path, job, message, "held")

    def open_turn(self, job, turn_id, messages):
        turn = self.upsert_turn(job, messages[0], turn_id)
        self.active = turn_id
        self.own, self.unfinished = [], []  # not the run's last word any more
        self.place(job, turn, messages, f"Started turn {turn['number']}")
        store.event(self.path, job, "turn_started", turn=turn["number"],
                    **{k: turn[k] for k in ("model", "effort", "sandbox")})

    def place(self, job, turn, messages, result):
        for message in messages:
            message.update(turn=turn["number"], turn_id=turn["id"], ack_pending=False)
            store.message_state(self.path, job, message, "accepted")
            self.answer(job, message, True, result)

    def answer(self, job, message, success, result):
        """Settle the request that brought the message, unless it was answered when the message was sent."""
        for req in job["requests"]:
            if req["message"] == message["number"] and req["state"] == "queued":
                store.receipt(self.path, job, req, success, result)

    def drain(self, limit=None):
        count = 0
        while not self.agent.events.empty() and (limit is None or count < limit):
            for event in self.agent.translate(self.agent.events.get_nowait()):
                self.notification(event)
            count += 1

    async def interrupt(self, timeout=3):
        turn_id = self.active
        deadline = time.monotonic() + timeout
        while True:
            try:
                await self.agent.interrupt(turn_id, max(.05, deadline - time.monotonic()))
                return
            except Retry:
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(.1)
                self.drain()
                if self.active != turn_id:
                    if self.outcome == "interrupted":
                        return
                    raise JobError(f"Turn already ended: {self.outcome}") from None

    async def command(self, job, req):
        action = req["action"]
        if req["message"] and not self.busy():
            await self.begin(job, req)
            return
        if action == "continue":
            raise JobError("A turn is running. Use send or redirect.")
        if action == "interrupt" and not self.busy():
            raise JobError("No turn is running")
        if action in ("interrupt", "redirect"):
            await self.interrupt()
        if action == "interrupt":
            self.interrupted = True
        if action == "send":
            msg = job["messages"][req["message"] - 1]
            try:
                turn_id = await self.deliver(req, "steer", lambda client_id, dispatched: self.agent.steer(
                    self.active, msg["text"], client_id, dispatched))
            except TurnEnded:
                # Leave the same message queued. The loop starts it exactly once
                # after the matching completion, in either wire order.
                with store.edit(self.path) as record:
                    store.receipt(self.path, record, record["requests"][req["number"] - 1],
                                  True, "Turn ended. Message queued for a new turn")
                return
        with store.edit(self.path) as record:
            current = record["requests"][req["number"] - 1]
            if action == "send":
                message = record["messages"][req["message"] - 1]
                if turn_id is None:
                    self.hold(record, message)
                else:
                    self.place(record, next(t for t in record["turns"] if t["id"] == turn_id), [message],
                               "Steer accepted")
            result = {"after": "Follow-up queued", "redirect": "Redirect queued after interrupt",
                      "interrupt": "Interrupt accepted", "send": "Steer accepted"}[action]
            store.receipt(self.path, record, current, True, result)

    def notification(self, event):
        kind = event["type"]
        if self.stopping and kind == "completed" and event["status"] == "interrupted":
            return  # The guardian records the unfinished turn as stopped after cleanup.
        if kind == "closed":
            self.unfinished = event.get("unfinished", [])
            raise JobError(event["error"])
        if kind == "rate_limits":
            with store.edit(self.path) as job:
                store.event(self.path, job, "rate_limits", rate_limits=event["rate_limits"])
            return
        if kind in ("opened", "joined", "dropped"):
            with store.edit(self.path) as job:
                messages = [m for m in job["messages"] if m.get("client_id") in event["clients"]]
                if kind == "opened":
                    self.open_turn(job, event["turn"], messages)
                elif kind == "joined":
                    turn = next(t for t in job["turns"] if t["id"] == event["turn"])
                    self.place(job, turn, messages, f"Joined turn {turn['number']}")
                else:
                    self.drop(job, messages, event)
            return
        if kind == "own_turn":
            if not self.active:
                self.own.append(event)
            with store.edit(self.path) as job:
                # Part of the job's use, but of no turn's own: it answers none of our messages.
                job["token_total"] = event["total"]
                store.event(self.path, job, "own_turn", outcome=event["status"], tokens=event["tokens"],
                            text=event["text"])
                store.add_own_tokens(self.path, job, event["tokens"])
            return
        if not self.active or event.get("turn") != self.active:
            return
        with store.edit(self.path) as job:
            turn = next(t for t in job["turns"] if t["id"] == self.active)
            number = turn["number"]
            if kind == "usage" and "tokens" in event:
                # The agent measured this turn by itself, so a gap before it changes nothing.
                job.pop("token_gap", False)
                turn.update(tokens=dict(event["tokens"]), usage_observed=True, tokens_known=True)
                job["token_total"] = event["total"]
                job["last_activity"] = store.stamp()
            elif kind == "usage":
                total = event["total"]
                if job.pop("token_gap", False):
                    turn.update(token_baseline=total, incomplete_interval=True)
                turn["usage_observed"] = True
                turn["tokens_known"] = not turn.get("incomplete_interval", False)
                base = turn["token_baseline"]
                if total["input"] < base["input"] or total["output"] < base["output"]:
                    base = turn["token_baseline"] = store.tokens()
                turn["tokens"] = {k: max(0, total[k] - base[k]) for k in total}
                job["token_total"] = total
                job["last_activity"] = store.stamp()
            elif kind == "agent":
                store.event(self.path, job, "agent", turn=number, text=event["text"])
            elif kind == "report":
                store.atomic(self.path / f"report-{number}.md", (event["text"] + "\n").encode())
            elif kind == "command":
                store.event(self.path, job, "command", turn=number,
                            **{k: v for k, v in event.items() if k not in ("type", "turn")})
            elif kind == "files":
                store.event(self.path, job, "files", turn=number, paths=event["paths"])
            elif kind == "error":
                store.event(self.path, job, "error", turn=number, error=event["error"])
            elif kind == "completed":
                self.outcome = event["status"]
                if self.outcome not in ("completed", "failed", "interrupted"):
                    raise JobError(f"Unknown turn outcome: {self.outcome}")
                self.failure = event.get("error")
                if not turn.get("usage_observed"):
                    job["token_gap"] = True
                store.end_turn(self.path, job, turn, self.outcome, self.failure)
                store.ledger(self.path, job)
                self.active = None

    def drop(self, job, messages, event):
        for message in messages:
            message.update(turn=None, turn_id=None, ack_pending=False)
            if event["never_started"]:
                message["never_started"] = True  # the agent did nothing for it, so its conversation may not exist
            store.message_state(self.path, job, message, event["state"], event["reason"])
            self.answer(job, message, False, event["reason"])
        if event["state"] == "cancelled" and not self.active and self.outcome != "failed":
            # A failure stays the run's outcome, also when the cancellation comes after the failed turn's result.
            self.outcome, self.failure = "interrupted", None

    def settle(self):
        """The agent's process has ended: record what it still said. How the run ended is already decided."""
        for event in self.agent.settle():
            if event["type"] == "closed":
                self.unfinished = event.get("unfinished", [])
            else:
                self.notification(event)

    async def run(self):
        job = self.view.read()
        self.agent = self.agent or session_for(job, self.path)
        req = next(r for r in job["requests"] if r["state"] == "queued")
        try:
            while True:
                async with self.agent.connect(job):
                    await self.open(job, req)
                    try:
                        return await self.serve()
                    except Reopen as reopen:
                        req = reopen.request
                job = self.view.read()
        finally:
            self.settle()

    @staticmethod
    def message_is(job, req, state):
        return bool(req["message"]) and job["messages"][req["message"] - 1]["state"] == state

    async def serve(self):
        while True:
            # Preserve the agent's ordering while still servicing the mailbox
            # during sustained progress. Streaming deltas never enter this queue.
            self.drain(32)
            job = self.view.read()
            if store.stopping(self.path, job):
                await asyncio.sleep(.05)
                continue
            # The request of a held message waits for the agent to start on it.
            req = next((r for r in job["requests"] if r["state"] == "queued" and not self.message_is(job, r, "held")), None)
            busy = self.busy()
            left = None if busy else self.agent.waiting()
            waiting = self.reason(job, left)
            if job["runs"][-1].get("waiting") != waiting:
                with store.edit(self.path) as record:
                    record["runs"][-1]["waiting"] = waiting
            if not busy:
                queued = [r for r in job["requests"] if self.message_is(job, r, "queued")]
                if queued and (not req or req["action"] not in ("interrupt", "start", "continue")):
                    req = min(queued, key=lambda r: (r["action"] != "redirect", r["number"]))
            if req:
                starting_turn = not busy and req["message"] is not None
                try:
                    await self.command(job, req)
                except (Disconnected, OSError):
                    raise
                except Reopen as reopen:
                    reopen.request = req
                    raise
                except JobError as error:
                    with store.edit(self.path) as record:
                        store.receipt(self.path, record, record["requests"][req["number"] - 1],
                                      False, str(error))
                    if starting_turn:
                        self.outcome, self.failure = "failed", str(error)
                continue
            if not busy and not waiting and self.agent.events.empty():
                with store.edit(self.path) as current:
                    # The record as it is now: a question or its answer may have come since it was read above.
                    if (store.stopping(self.path, current) or any(r["state"] == "queued" for r in current["requests"])
                            or self.goes_on(current, left)):
                        continue
                    self.unfinished = left.tasks if left else []
                    self.seal(current)
                return True
            try:
                raw = await asyncio.wait_for(self.agent.events.get(), .08)
            except asyncio.TimeoutError:
                continue
            for event in self.agent.translate(raw):
                self.notification(event)

    def seal(self, job):
        """Settle how the run ends: its outcome, what its last turn's report gains from after that turn, and which
        background work it ends without. Called again when the job could not be saved: the report gains it once."""
        run = job["runs"][-1]
        turn = store.run_turn(job, run)
        own = list(self.own) if turn else []
        if own and own[-1]["status"] == "failed" and self.outcome == "completed":
            self.outcome, self.failure = "failed", own.pop()["text"]  # told by the run's error
        more = [text for text in map(own_text, own) if text]
        stopped = store.stopping(self.path, job)
        unfinished = [] if stopped else self.unfinished  # a stopped run says that instead
        if unfinished:
            run["unfinished"] = unfinished
            more.append("Not in this report: background work that was still running when the run ended, or that had "
                        "ended but was not reported on yet:\n" + "\n".join(f"- {name}" for name in unfinished))
        if not self.reported:
            if turn and more:
                store.extend_report(self.path, turn, more)
            self.reported = True
            if unfinished:
                store.event(self.path, job, "background_unfinished", tasks=unfinished)
        store.withdraw_questions(self.path, job, stopped)
        run["proposal"] = dict(state=self.outcome, error=self.failure)
        job["state"] = "finishing"


async def supervise(path):
    view = store.JobView(path)
    worker = Worker(path, view, session_for(view.read(), path))
    task = asyncio.create_task(worker.run())
    try:
        while not task.done():
            run = view.read()["runs"][-1]
            if (run.get("deadline") and time.time() >= run["deadline"] and not run.get("proposal")
                    and not store.stopping(path, view.read())):
                # Nobody may be waiting to stop this run (a reviewer's runner can die): stop it as `stop` would.
                with store.edit(path) as job:
                    if not job["runs"][-1].get("proposal"):  # a sealed run is over; only its agent still closes
                        job["runs"][-1]["deadline_passed"] = True
                        store.event(path, job, "time_limit")
                        with private.directory(path) as fd, private.open_at(fd, store.stop_file(path, job).name, "ab"):
                            pass
            if store.stopping(path, view.read()):
                worker.stopping = True
                if worker.busy():
                    with suppress(Exception):  # the worker waits while a stop is pending, so the agent is still there
                        await worker.interrupt(timeout=.7)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                break
            await asyncio.wait([task], timeout=.06)
        if not task.cancelled() and await task:
            return  # sealed and disconnected; the guardian now owns completion
    except Exception as error:
        worker.outcome, worker.failure = "failed", str(error)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    # Normal completion sealed the mailbox before closing the transport. Crashes
    # and stop requests still need a proposal, or the guardian records failure.
    with store.edit(path) as job:
        if (job["owner"] and job["owner"]["pid"] == os.getpid()
                and not job["runs"][-1]["ended"] and not job["runs"][-1].get("proposal")):
            worker.seal(job)
