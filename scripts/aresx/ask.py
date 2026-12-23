"""The `ask` tool of a running job: a small MCP server that the job's agent starts and calls.

A call puts the question into the job's record, where `wait`, `list` and the displays find it, and blocks until the
question is settled. `answer` settles it as answered, this server as expired once its time is up or as withdrawn when
the agent cancels the call or closes the connection, and the end of the run as withdrawn. All of them do it under the
job's record lock and leave a settled question alone (store.end_question), so the first one decides, and this server
only tells the agent what the record says.

The agent runs one server for each of its processes, outside the job's own sandbox, and each call may come from another
subagent. So several questions of a run can be open at once, and a server ends only those it asked itself.

It speaks newline-delimited JSON-RPC. The main thread reads, so that a cancellation is seen while calls wait; each call
has a thread, which looks at the record twice a second. Nothing else may be printed on stdout.
"""
from contextlib import suppress
import json
import math
import os
from pathlib import Path
import shutil
import signal
import sys
import threading
import time

from . import processes, store
from .processes import JobError

NAME = "aresx_job"
TOOL = "ask"
POLL = .5  # seconds between two looks at the record
CLOSE_TIMEOUT = 5  # how long the calls get to withdraw their questions once the agent has closed the connection
CALL_MARGIN = 60  # seconds that a call may take longer than its question waits, before the agent gives it up
QUESTION_LIMIT = 8_000  # characters
RUN_LIMIT = 20  # questions
PROTOCOL = "2025-06-18"  # for a client that names no version
DESCRIPTION = """\
Ask the session that started this job, and wait for its answer. The call returns the answer, or says that none came. It \
can take up to {wait}.

Use it when
- the answer changes what you do next and you can't find it out yourself;
- your sandbox refuses a step that the session could do for you, such as running the tests, committing or fetching a page;
- a message from the session asks you for an answer before your final report.

Put everything into one question: what you need and why, with the exact command to run or the options to choose from. The \
session doesn't see your work, and it may say no. Don't use it for progress notes, or for what you can decide yourself."""
# Codex's models call tools from a script, which hands control back to the model after 30 seconds unless its first line
# says otherwise. Each time, the model takes a turn over its whole history to wait again, and gives up after a while.
CODEX_DESCRIPTION = """

When you call it from an `exec` script, the first line of that script must be exactly
{line}
Without that line the script yields after 30 seconds, and every further wait costs you a whole turn. If it yields all the \
same, go on waiting: call `wait` with the same yield_time_ms, and don't end your turn while the question is open."""
INSTRUCTIONS = (f"`{TOOL}` puts a question to the session that started this job and waits for the answer: for a decision, or "
                "a step that your sandbox refuses.")
# At first Codex shows its model no more of a server than 250 characters of its instructions. A model that knows the
# tool's name from there may call it without having read the description, so they hold the whole script.
CODEX_INSTRUCTIONS = f"""\
`{TOOL}` puts a question to the session that started this job and waits for the answer. Call it with exactly this script:
{{line}}
text(await tools.mcp__{NAME}__{TOOL}({{{{question: "..."}}}}))"""
OVER = "This run is over, so nobody will answer. Finish without an answer."


class Refused(Exception):
    """The question was not asked. The text tells the agent what to do instead."""


def interpreter(job):
    """The real path of the Python that runs this program. The server runs outside the job's sandbox, so neither a name that
    is looked up from the job's folder nor a file in a folder that the job may change can stand in for it."""
    found = sys.executable or "python3"
    if not os.path.isabs(found):
        folders = [folder for folder in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(folder)]
        found = shutil.which(os.path.basename(found), path=os.pathsep.join(folders))
    if not found:
        raise JobError("--ask finds no Python with an absolute path")
    found = os.path.realpath(found)
    for folder in filter(os.path.exists, [job["worktree"], *job["add_dirs"]]):
        if any(os.path.samefile(folder, parent) for parent in Path(found).parents):
            raise JobError(f"--ask needs a Python outside the job's folders, and {found} is in {folder}")
    return found


def server(job, path):
    """How the agent starts this server for the job's current run, and the seconds it must allow a call. None for a run
    without the tool."""
    seconds = path and job["runs"][-1].get("ask")
    if not seconds:
        return None
    # The agent starts it in the job's folder but outside the sandbox, with an environment that can name files of that
    # folder. So it starts with an empty one, and Python reads no variables, no packages of the user and no .pth files.
    return {"command": "/usr/bin/env", "timeout": call_time(seconds),
            "args": ["-i", interpreter(job), "-E", "-s", "-S", "-u", processes.ENTRY, "_ask", str(path), store.run_key(job)]}


def call_time(seconds):
    """How long a call may take whose question waits this long."""
    return math.ceil(seconds) + CALL_MARGIN


def texts(agent, seconds):
    """The server's instructions and the tool's description for the model of a run whose questions wait this long."""
    description = DESCRIPTION.format(wait=spoken(seconds))
    if agent != "codex":
        return INSTRUCTIONS, description
    line = f'// @exec: {{"yield_time_ms": {call_time(seconds) * 1000}}}'
    return CODEX_INSTRUCTIONS.format(line=line), description + CODEX_DESCRIPTION.format(line=line)


def spoken(seconds):
    return f"{round(seconds / 60, 1):g} minutes" if seconds >= 120 else f"{round(seconds, 1):g} seconds"


def check(path, job, key, text):
    """Refuse a question that nobody could answer, or that is not one."""
    if not store.is_current_run(job, key):
        raise Refused(OVER)
    run = job["runs"][-1]
    if run.get("proposal") or run["ended"] or store.stopping(path, job):
        raise Refused(OVER)
    if not isinstance(text, str) or not text.strip():
        raise Refused("Put your question into `question`, as text.")
    if len(text) > QUESTION_LIMIT:
        raise Refused(f"A question may have up to {QUESTION_LIMIT:,} characters, and this one has {len(text):,}. Ask a "
                      "shorter one, for example with the name of a file in place of its text.")
    if sum(q["run"] == len(job["runs"]) for q in job.get("questions") or []) >= RUN_LIMIT:
        raise Refused(f"This run has asked {RUN_LIMIT} questions, the most it may. Go on with your best judgment, and name "
                      "each assumption in your final report.")


class Call(threading.Thread):
    """One `ask` call, from its question to the answer."""

    def __init__(self, server, request, text):
        super().__init__(daemon=True)
        self.server, self.request, self.text = server, request, text
        self.asked = None  # the question, once the record has it
        self.gone = threading.Event()  # the agent no longer waits for this call
        self.reason = None

    def cancel(self, reason):
        if not self.gone.is_set():
            self.reason = reason
            self.gone.set()

    def run(self):
        try:
            text, failed = self.settled(self.question()), False
        except Refused as refused:
            text, failed = str(refused), True
        except Exception as error:  # whatever it is, the agent would otherwise wait for this call until it times out
            text, failed = self.broken(error)
        if not self.gone.is_set():
            self.server.reply(self.request, {"content": [{"type": "text", "text": text}], "isError": failed})
        self.server.calls.pop(self.request, None)

    def broken(self, error):
        """What the agent is told when the call can't go on. Its question must not stay open, since nobody would read the
        answer. One that is there already still reaches the agent."""
        with suppress(Exception):
            if self.asked:
                question = self.end(self.asked, "withdrawn", "The ask tool failed")
                if question["state"] == "answered":
                    return question["answer"], False
        return f"The question can't be put to the session: {error}. Go on without an answer.", True

    def question(self):
        """Ask, and wait until the question is settled."""
        path = self.server.path
        with store.edit(path) as job:
            check(path, job, self.server.key, self.text)
            if self.gone.is_set():
                raise Refused(self.reason)
            # A lone surrogate, which JSON can carry, can't be written to the record.
            text = self.text.encode("utf-8", "replace").decode("utf-8")
            question = store.add_question(path, job, text)
        self.asked = question
        view = store.JobView(path)
        while question["state"] == "open":
            if self.gone.wait(POLL):
                question = self.end(question, "withdrawn", self.reason)
                continue
            question = view.read()["questions"][question["number"] - 1]
            if question["state"] == "open" and time.time() >= store.epoch(question["expires"]):
                question = self.end(question, "expired")
        return question

    def end(self, question, state, reason=None):
        """The question as the record has it once this, or whatever came first, has settled it."""
        with store.edit(self.server.path) as job:
            if job["id"] != self.server.job_id:
                raise Refused(OVER)  # another job has the label by now, with questions of its own
            question = job["questions"][question["number"] - 1]
            store.end_question(self.server.path, job, question, state, reason=reason)
        return question

    @staticmethod
    def settled(question):
        """What the agent is told."""
        if question["state"] == "answered":
            return question["answer"]
        if question["state"] == "expired":
            waited = store.epoch(question["expires"]) - store.epoch(question["time"])
            return (f"No answer came in {spoken(waited)}. Go on with your best judgment, and name the assumption you "
                    "made in your final report.")
        raise Refused(f"{question['reason']}, so nobody will answer this question.")


class Server:
    def __init__(self, path, key, output):
        self.path, self.key, self.output = path, key, output
        job = store.read(path)
        self.job_id = job["id"]
        # A server that outlived its run may find one without the tool. It refuses every question then.
        self.instructions, self.description = texts(job["agent"], job["runs"][-1].get("ask", 0))
        self.calls = {}  # request id -> its Call
        self.writing = threading.Lock()

    def run(self, lines):
        try:
            for line in lines:
                self.receive(line)
        except KeyboardInterrupt:
            pass  # the agent ends its servers with a signal
        finally:
            for name in (signal.SIGINT, signal.SIGTERM):
                signal.signal(name, signal.SIG_IGN)
            self.close()

    def close(self):
        calls = list(self.calls.values())
        for call in calls:
            call.cancel("The agent closed the connection")
        end = time.monotonic() + CLOSE_TIMEOUT
        for call in calls:
            call.join(max(0, end - time.monotonic()))

    def receive(self, line):
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict) or "method" not in message:
            return
        method, params = message["method"], message.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" not in message:
            call = self.calls.get(params.get("requestId")) if method == "notifications/cancelled" else None
            if call:
                call.cancel("The agent cancelled the call")
            return
        ident = message["id"]
        if method == "tools/call" and params.get("name") == TOOL:
            arguments = params.get("arguments")
            call = self.calls[ident] = Call(self, ident, arguments.get("question") if isinstance(arguments, dict) else None)
            call.start()
        elif method == "initialize":
            self.reply(ident, {"protocolVersion": params.get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {}},
                               "serverInfo": {"name": NAME, "version": "1"}, "instructions": self.instructions})
        elif method == "ping":
            self.reply(ident, {})
        elif method == "tools/list":
            self.reply(ident, {"tools": [{
                "name": TOOL, "description": self.description, "annotations": {"readOnlyHint": True},
                "inputSchema": {"type": "object", "additionalProperties": False, "required": ["question"], "properties": {
                    "question": {"type": "string", "description": f"The whole question, up to {QUESTION_LIMIT:,} "
                                                                  "characters."}}}}]})
        else:
            unknown = f"Unknown tool: {params.get('name')}" if method == "tools/call" else f"Method not found: {method}"
            self.write(ident, error={"code": -32602 if method == "tools/call" else -32601, "message": unknown})

    def reply(self, ident, result):
        self.write(ident, result=result)

    def write(self, ident, **body):
        line = json.dumps({"jsonrpc": "2.0", "id": ident, **body}).encode() + b"\n"
        with self.writing, suppress(OSError):  # an agent that is gone reads no answer; its closed input ends this server
            self.output.write(line)
            self.output.flush()


def serve(path, key):
    """`_ask <job folder> <run key>`, as `server` starts it."""
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    Server(path, key, sys.stdout.buffer).run(sys.stdin.buffer)
