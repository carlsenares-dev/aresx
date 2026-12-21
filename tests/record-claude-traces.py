#!/usr/bin/env python3
"""Record what the installed Claude Code prints in the situations claude.py has to follow: tests/claude-traces.json.

Run it by hand after a Claude Code update and compare the result (`git diff tests/claude-traces.json`). It uses no
allowance: the CLI runs in a throwaway home with a fake key against a scripted Messages API on 127.0.0.1, which also
refuses all other HTTP(S) traffic. Messages are named A, B, C ... and background tasks "task 1", "task 2" ... in place
of their ids, and only the fields that claude.py reads (or could read to tell turns apart) are kept, so the file holds
nothing of this machine.

Each scenario is a list of rows in the order they happened: {"in": ...} what was written to Claude, {"out": event}
what it printed, {"exit": status}.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

CLAUDE = shutil.which("claude")
OUTPUT = Path(__file__).resolve().parent / "claude-traces.json"
TIMEOUT = 40


def waits(file, description="wait", **options):
    """A tool call that runs until `file` exists."""
    return {"tool": {"command": f"while [ ! -e {file} ]; do sleep 0.1; done; echo {file}", "description": description,
                     **options}}


def background(file):
    return waits(file, f"background {file}", run_in_background=True)


BACKGROUND = background("release")
LONG = {"tool": {"command": "sleep 4", "description": "a long command"}}


class API(BaseHTTPRequestHandler):
    """Answers each model request with the scenario's next step."""

    def log_message(self, *args):
        pass

    def do_CONNECT(self):
        self.send_error(403)

    def do_GET(self):
        self.send_error(404)

    def reply(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("x-should-retry", "false")
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        path = urlsplit(self.path).path
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if path.endswith("/count_tokens"):
            return self.reply(200, {"input_tokens": 10})
        if path != "/v1/messages":
            return self.send_error(404)
        trace = self.server.trace
        subagent = "SUBAGENT" in json.dumps(request["messages"][0])
        step = trace.subagent.pop(0) if subagent and trace.subagent else trace.next_step()
        if "gate" in step:
            trace.reach(step["gate"])
        if "error" in step:
            return self.reply(step["error"], {"type": "error", "error": {
                "type": "invalid_request_error", "message": "scripted error"}})
        if "tool" in step:
            block = {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:8], "name": step.get("name", "Bash"),
                     "input": step["tool"]}
            first, stop = dict(block, input={}), "tool_use"
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(step["tool"])}]
        else:
            block = {"type": "text", "text": step["text"]}
            first, stop = dict(block, text=""), "end_turn"
            deltas = [{"type": "text_delta", "text": part} for part in (step["text"][:5], step["text"][5:])]
        message = {"type": "message", "id": "msg_" + uuid.uuid4().hex[:8], "role": "assistant", "model": request["model"],
                   "content": [block], "stop_reason": stop, "stop_sequence": None,
                   "usage": {"input_tokens": 10, "output_tokens": 5}}
        if not request.get("stream"):
            return self.reply(200, message)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def event(kind, **data):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps(dict(data, type=kind))}\n\n".encode())
            self.wfile.flush()
        try:
            event("message_start", message=dict(message, content=[], stop_reason=None,
                                                usage={"input_tokens": 10, "output_tokens": 0}))
            event("content_block_start", index=0, content_block=first)
            for index, delta in enumerate(deltas):
                if index and "during" in step:
                    trace.reach(step["during"])
                event("content_block_delta", index=0, delta=delta)
            event("content_block_stop", index=0)
            event("message_delta", delta={"stop_reason": stop, "stop_sequence": None}, usage={"output_tokens": 5})
            event("message_stop")
        except OSError:
            pass  # Claude dropped the request (an interrupt)


class Trace:
    def __init__(self, steps, subagent=()):
        self.steps, self.rows, self.flags, self.ids = list(steps), [], set(), {}
        self.subagent = list(subagent)  # the steps of a subagent, whose prompt is SUBAGENT
        self.changed = threading.Condition()
        self.base = Path(tempfile.mkdtemp(prefix="claude-trace-")).resolve()
        for name in ("home", "config", "work"):
            (self.base / name).mkdir()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), API)
        self.server.daemon_threads = True
        self.server.trace = self
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.server.server_port}"
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.base / "home"),
                        CLAUDE_CONFIG_DIR=str(self.base / "config"), ANTHROPIC_API_KEY="fake-anthropic-key-trace-test",
                        ANTHROPIC_BASE_URL=url, CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", HTTP_PROXY=url,
                        HTTPS_PROXY=url, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
        self.session = str(uuid.uuid4())
        self.start("--session-id")

    def start(self, flag):
        self.proc = subprocess.Popen(
            [CLAUDE, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--model",
             "haiku", flag, self.session, "--dangerously-skip-permissions"], cwd=self.base / "work", env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def resume(self):
        """Kill the process and go on with the conversation in a new one."""
        self.proc.kill()
        self.reader.join(TIMEOUT)
        self.add(**{"in": "resume"})
        self.start("--resume")

    def add(self, **row):
        with self.changed:
            self.rows.append(row)
            self.changed.notify_all()

    def read(self):
        for line in self.proc.stdout:
            self.add(out=json.loads(line))
        self.add(exit=self.proc.wait())

    def wait(self, check, what):
        with self.changed:
            if not self.changed.wait_for(check, TIMEOUT):
                raise SystemExit(f"Timed out waiting for {what}: {json.dumps(self.rows[-5:])[:2000]}")

    def outputs(self, kind):
        return [row["out"] for row in self.rows if "out" in row and row["out"].get("type") == kind]

    def next_step(self):
        with self.changed:
            # An error repeats until Claude has given up and printed that many results.
            while self.steps and len(self.outputs("result")) >= self.steps[0].get("until_results", sys.maxsize):
                self.steps.pop(0)
            if not self.steps:
                return {"text": "unscripted"}
            return self.steps[0] if "until_results" in self.steps[0] else self.steps.pop(0)

    # The API waits at a gate until the scenario opens it.
    def reach(self, gate):
        with self.changed:
            self.flags.add(gate)
            self.changed.notify_all()
        self.wait(lambda: gate + " open" in self.flags, gate)

    def reached(self, gate):
        self.wait(lambda: gate in self.flags, gate)

    def open(self, gate):
        with self.changed:
            self.flags.add(gate + " open")
            self.changed.notify_all()

    def write(self, packet, name):
        self.add(**{"in": name})
        self.proc.stdin.write(json.dumps(packet) + "\n")
        self.proc.stdin.flush()

    def send(self, name, wait=True):
        self.ids[name] = str(uuid.uuid4())
        self.write({"type": "user", "message": {"role": "user", "content": f"message {name}"},
                    "parent_tool_use_id": None, "session_id": self.session, "uuid": self.ids[name]}, name)
        if wait:
            self.state(name, "queued")

    def interrupt(self, wait=True):
        before = len(self.outputs("control_response"))
        self.write({"type": "control_request", "request_id": f"interrupt-{before + 1}",
                    "request": {"subtype": "interrupt", "cancel_queued": True}}, "interrupt")
        if wait:
            self.wait(lambda: len(self.outputs("control_response")) > before, "the interrupt's answer")

    def state(self, name, state):
        self.wait(lambda: any(e["command_uuid"] == self.ids[name] and e["state"] == state
                              for e in self.outputs("command_lifecycle")), f"{name} {state}")

    def results(self, count):
        self.wait(lambda: len(self.outputs("result")) >= count, f"result {count}")

    def notified(self, count):
        self.wait(lambda: sum(e.get("subtype") == "task_notification" for e in self.outputs("system")) >= count,
                  f"the end of task {count}")

    def tool(self, file):
        self.wait(lambda: any(file in json.dumps(e) for e in self.outputs("assistant")), f"the tool call for {file}")

    def release(self, file):
        (self.base / "work" / file).touch()

    def finish(self):
        if self.proc.poll() is None:
            time.sleep(1)  # anything still to come
            with self.changed:
                self.rows.append({"in": "end of input"})
            self.proc.stdin.close()
        self.reader.join(TIMEOUT)
        self.server.shutdown()
        shutil.rmtree(self.base, ignore_errors=True)
        names = {v: k for k, v in self.ids.items()}
        for field, name in (("task_id", "task"), ("run_id", "run")):
            ids = dict.fromkeys(row["out"][field] for row in self.rows if field in row.get("out", {}))
            names.update((ident, f"{name} {n}") for n, ident in enumerate(ids, 1))
        return [clean(row, names) for row in self.rows if keep(row)]


def keep(row):
    event = row.get("out")
    return event is None or event["type"] not in ("system", "keep_alive") or event.get("subtype") in (
        "init", "task_started", "task_notification", "background_tasks_changed")


def clean(row, names):
    event = row.get("out")
    if event is None:
        return row
    fields = {"command_lifecycle": ("command_uuid", "state"), "control_response": ("response",),
              "system": ("subtype", "permissionMode", "task_id", "run_id", "status", "reason", "description"),
              "assistant": ("parent_tool_use_id",), "user": ("parent_tool_use_id",),
              "result": ("subtype", "is_error", "result", "errors", "terminal_reason")}
    result = {"type": event["type"], **{k: event[k] for k in fields.get(event["type"], ()) if k in event}}
    if "user_message_uuids" in event:
        result["user_message_uuids"] = event["user_message_uuids"]
    if "tasks" in event:
        result["tasks"] = [{k: t[k] for k in ("task_id", "run_id", "task_type", "description") if k in t}
                           for t in event["tasks"]]
    if event["type"] == "result":
        origin = event.get("origin") or {}
        result["origin"] = {k: origin[k] for k in ("kind", "runId") if k in origin} or None
        result["usage"] = {k: event["usage"].get(k) for k in ("input_tokens", "output_tokens")}
    if event["type"] in ("assistant", "user"):
        content = event["message"]["content"]
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        result["message"] = {"content": [{k: b[k] for k in ("type", "text", "id", "name", "input", "tool_use_id", "is_error")
                                          if k in b} for b in blocks]}
    text = json.dumps(result)
    for ident, name in names.items():
        text = text.replace(ident, name)
    return {"out": json.loads(text)}


# ---------------------------------------------------------------- scenarios

def steer_joins():
    t = Trace([waits("release"), {"text": "answer A and B"}])
    t.send("A"), t.tool("release"), t.send("B"), t.release("release"), t.results(1)
    return t


def held_message():
    t = Trace([{"text": "answer A", "during": "final"}, {"text": "answer B"}])
    t.send("A"), t.reached("final"), t.send("B"), t.open("final"), t.results(2)
    return t


def held_messages():
    t = Trace([{"text": "answer A", "during": "final"}, {"text": "answer B, C and D"}])
    t.send("A"), t.reached("final"), t.send("B"), t.send("C"), t.send("D"), t.open("final"), t.state("D", "completed")
    return t


def error_with_held_message():
    t = Trace([{"error": 400, "gate": "request", "until_results": 1}, {"text": "answer B"}])
    t.send("A"), t.reached("request"), t.send("B"), t.open("request"), t.results(2)
    return t


def error_after_steer():
    t = Trace([waits("release"), {"error": 400, "gate": "request", "until_results": 1}, {"text": "answer C"}])
    t.send("A"), t.tool("release"), t.send("B"), t.release("release"), t.reached("request"), t.send("C")
    t.open("request"), t.results(2)
    return t


def interrupt_during_tool():
    t = Trace([waits("release"), {"text": "answer D"}])
    t.send("A"), t.tool("release"), t.send("B"), t.send("C"), t.interrupt(), t.results(1), t.send("D"), t.results(2)
    return t


def interrupt_after_steer():
    t = Trace([waits("release"), {"text": "answer A and B", "during": "final"}])
    t.send("A"), t.tool("release"), t.send("B"), t.release("release"), t.reached("final"), t.send("C"), t.interrupt()
    t.results(1)
    return t


def interrupt_during_final_text():
    t = Trace([{"text": "answer A", "during": "final"}])
    t.send("A"), t.reached("final"), t.send("B"), t.interrupt(), t.results(1)
    return t


def interrupt_races_held_messages():
    """Written right at A's result, the interrupt meets the turn of B and C."""
    t = Trace([{"text": "answer A", "during": "final"}, {"text": "answer B and C", "during": "second"}])
    t.send("A"), t.reached("final"), t.send("B"), t.send("C"), t.open("final"), t.results(1), t.interrupt(), t.results(2)
    return t


def interrupt_before_start():
    t = Trace([{"text": "answer B"}])
    t.send("A", wait=False), t.interrupt(), t.send("B"), t.results(1)
    return t


def interrupt_when_idle():
    t = Trace([{"text": "answer A"}, {"text": "answer B"}])
    t.send("A"), t.results(1), t.interrupt(wait=False), t.send("B"), t.results(2)
    return t


def background_turn():
    """A finished background task makes Claude start a turn of its own; B is held behind it."""
    t = Trace([BACKGROUND, {"text": "answer A"}, {"text": "task noticed", "during": "own"}, {"text": "answer B"}])
    t.send("A"), t.results(1), t.release("release"), t.reached("own"), t.send("B"), t.open("own"), t.results(3)
    return t


def background_error():
    t = Trace([BACKGROUND, {"text": "answer A"}, {"error": 400, "gate": "own", "until_results": 2}, {"text": "answer B"}])
    t.send("A"), t.results(1), t.release("release"), t.reached("own"), t.send("B"), t.open("own"), t.results(3)
    return t


def background_done_during_turn():
    t = Trace([BACKGROUND, {"text": "answer A", "during": "final"}, {"text": "task noticed"}, {"text": "answer B"}])
    t.send("A"), t.reached("final"), t.release("release")
    t.wait(lambda: any(e.get("subtype") == "task_notification" for e in t.outputs("system")), "the task's end")
    t.send("B"), t.open("final"), t.results(3)
    return t


def steer_into_background_turn():
    t = Trace([BACKGROUND, {"text": "answer A"}, waits("second"), {"text": "task noticed, answer B"}])
    t.send("A"), t.results(1), t.release("release"), t.tool("second"), t.send("B"), t.release("second"), t.results(2)
    return t


def redirect_during_background_turn():
    """Only B is held while Claude runs its own turn: an interrupt, then D at once."""
    t = Trace([BACKGROUND, {"text": "answer A"}, waits("second"), {"text": "answer D"}])
    t.send("A"), t.results(1), t.release("release"), t.tool("second"), t.send("B"), t.interrupt(wait=False), t.send("D")
    t.results(3)
    return t


def background_outlives_turn():
    t = Trace([BACKGROUND, {"text": "answer A"}, {"text": "task noticed"}])
    t.send("A"), t.results(1), t.release("release"), t.results(2)
    return t


def background_two_tasks():
    t = Trace([background("first"), background("second"), {"text": "answer A"}, {"text": "first noticed"},
               {"text": "second noticed"}])
    t.send("A"), t.results(1), t.release("first"), t.results(2), t.release("second"), t.results(3)
    return t


def background_tasks_end_together():
    """Both end while Claude's first answer to them is still to come."""
    t = Trace([background("first"), background("second"), {"text": "answer A", "during": "final"},
               {"text": "both noticed"}, {"text": "second noticed"}])
    t.send("A"), t.reached("final"), t.release("first"), t.release("second"), t.notified(2), t.open("final")
    t.results(3)
    return t


def background_starts_another():
    t = Trace([background("first"), {"text": "answer A"}, background("second"), {"text": "first noticed"},
               {"text": "second noticed"}])
    t.send("A"), t.results(1), t.release("first"), t.results(2), t.release("second"), t.results(3)
    return t


def background_done_during_tool():
    """The task ends while the turn that started it runs another tool."""
    t = Trace([background("first"), waits("second"), {"text": "answer A, task noticed"}, {"text": "task noticed"}])
    t.send("A"), t.tool("echo second"), t.release("first"), t.notified(1), t.release("second"), t.results(1)
    return t


def background_done_before_interrupt():
    """The interrupted turn's tool result swallows the notification: Claude takes no turn for it."""
    t = Trace([background("first"), waits("second"), {"text": "answer D"}, {"text": "task noticed"}])
    t.send("A"), t.tool("echo second"), t.release("first"), t.notified(1), t.interrupt(), t.results(1), t.send("D")
    t.results(2)
    return t


def background_stopped():
    """Claude itself stops the task."""
    t = Trace([BACKGROUND, {"text": "answer A"}])
    t.send("A"), t.results(1)
    task = next(e["task_id"] for e in t.outputs("system") if e.get("subtype") == "task_started")
    t.steps += [{"name": "TaskStop", "tool": {"task_id": task}}, {"text": "answer B"}]
    t.send("B"), t.results(2)
    return t


def background_subagent():
    start = {"description": "a subagent", "prompt": "SUBAGENT", "subagent_type": "general-purpose",
             "run_in_background": True}
    t = Trace([{"name": "Agent", "tool": start}, {"text": "answer A"}, {"text": "subagent noticed"}],
              [LONG, {"text": "looked"}])
    t.send("A"), t.results(2)
    return t


def foreground_command():
    """A command that takes a few seconds gets a task notification too, though it never ran in the background."""
    t = Trace([LONG, {"text": "answer A"}])
    t.send("A"), t.results(1)
    return t


def background_watch():
    """Claude also takes a turn for each line that a watch prints, whose result names no run."""
    t = Trace([{"name": "Monitor", "tool": {"command": "echo one; sleep 3", "description": "a watch",
                                            "timeout_ms": 60000}},
               {"text": "answer A"}, {"text": "line noticed"}, {"text": "end noticed"}])
    t.send("A"), t.results(3)
    return t


def background_unfinished_at_resume():
    """A new process closes the task of the one before it, with an empty turn."""
    t = Trace([BACKGROUND, {"text": "answer A"}, {"text": "answer B"}])
    t.send("A"), t.results(1), t.resume(), t.send("B"), t.results(3)
    return t


def background_turn_fails():
    t = Trace([BACKGROUND, {"text": "answer A"}, {"error": 400, "until_results": 2}])
    t.send("A"), t.results(1), t.release("release"), t.results(2)
    return t


def background_never_ends():
    """Claude waits for the task also after the end of its input."""
    t = Trace([BACKGROUND, {"text": "answer A"}])
    t.send("A"), t.results(1)
    with t.changed:
        t.rows.append({"in": "end of input"})
    t.proc.stdin.close()
    time.sleep(5)
    t.proc.kill(), t.proc.wait(TIMEOUT)
    return t


def killed_with_held_message():
    t = Trace([waits("release")])
    t.send("A"), t.tool("release"), t.send("B"), t.proc.kill()
    return t


def end_of_input_with_held_message():
    t = Trace([{"text": "answer A", "during": "final"}, {"text": "answer B"}])
    t.send("A"), t.reached("final"), t.send("B")
    with t.changed:
        t.rows.append({"in": "end of input"})
    t.proc.stdin.close()
    t.open("final"), t.proc.wait(TIMEOUT)
    return t


SCENARIOS = [steer_joins, held_message, held_messages, error_with_held_message, error_after_steer, interrupt_during_tool,
             interrupt_after_steer, interrupt_during_final_text, interrupt_races_held_messages, interrupt_before_start,
             interrupt_when_idle, background_turn, background_error, background_done_during_turn,
             steer_into_background_turn, redirect_during_background_turn, background_outlives_turn,
             background_two_tasks, background_tasks_end_together, background_starts_another,
             background_done_during_tool, background_done_before_interrupt, background_stopped, background_subagent,
             background_watch, background_unfinished_at_resume, background_turn_fails, background_never_ends,
             foreground_command, killed_with_held_message, end_of_input_with_held_message]


def main():
    if not CLAUDE:
        raise SystemExit("Claude Code is not installed")
    signal.alarm(600)  # a hung CLI must not hang the recording
    version = subprocess.run([CLAUDE, "--version"], capture_output=True, text=True, timeout=30).stdout.split()[0]
    lines = []
    for scenario in SCENARIOS:
        rows = scenario().finish()
        lines.append(f"{json.dumps(scenario.__name__)}: [\n  " + ",\n  ".join(json.dumps(row) for row in rows) + "]")
        print(scenario.__name__, len(rows))
    OUTPUT.write_text(f'{{"claude_code": "{version}", "scenarios": {{\n' + ",\n".join(lines) + "\n}}\n")


if __name__ == "__main__":
    main()
