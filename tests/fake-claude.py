#!/usr/bin/env python3
"""Offline stand-in for `claude -p --input-format stream-json --output-format stream-json --verbose`.

It prints the events Claude Code 2.1.348 prints, in the order recorded in claude-traces.json (test_claude_job.py
compares the two). Messages that arrive during a turn join it at its next tool result; the others are held, and all
of them start together as the next turn. An interrupt ends the running turn at once and, with cancel_queued, cancels
the held messages.

It never sleeps to make something happen in time. Where a test needs a certain moment it waits at a gate: it creates
`NAME.reached` and goes on once the test has created `NAME`. Words in the prompt choose what a turn does:
  hold        run a tool until the gate `release` opens
  spawn       like hold, and first start a descendant in a new session, its pid in `descendant`
  slow        wait at the gate `final` in the middle of the final text
  fail        end with an API error
  background  a background task ends during the turn, so Claude then runs a turn of its own, with a tool at gate `own`
Files that exist when it starts change the process:
  claude-die-once       exit after acknowledging the first message, before starting on it, and print its text first
  claude-die-started    exit after starting on the first message, before storing the session
  claude-start-gate     wait at the gate `start` before starting on the first message (as for a slow MCP server)
  claude-next-gate      wait at the gate `next` after every result
"""
from contextlib import suppress
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading

base = Path(os.environ["FAKE_CLAUDE"])
args = sys.argv[1:]
if args == ["--version"]:
    sys.exit(print("2.1.348 (Claude Code fixture)"))
if args == ["--help"]:
    sys.exit(print("  --input-format --output-format --verbose --session-id --resume --permission-mode\n"
                   "  --permission-prompts --setting-sources --strict-mcp-config --settings --add-dir\n"
                   "  --effort --dangerously-skip-permissions -n, --name <name>"))


def flag(name):
    return args[args.index(name) + 1] if name in args else None


session = flag("--session-id") or flag("--resume")
with (base / "claude-calls").open("a") as stream:
    print(json.dumps({"argv": args, "cwd": os.getcwd(), "pid": os.getpid(),
                      "env": sorted(k for k in os.environ if k.startswith(("CLAUDE", "ANTHROPIC"))),
                      "credentials": sorted(k for k in os.environ if k.endswith(("_TOKEN", "_KEY"))),
                      "git_config_global": os.environ.get("GIT_CONFIG_GLOBAL")}), file=stream)
sessions = base / "claude-sessions"
sessions.mkdir(exist_ok=True)
transcript = sessions / f"{session}.jsonl"
if (base / "claude-stderr").exists():  # fail at startup with this message, once
    message = (base / "claude-stderr").read_text()
    (base / "claude-stderr").unlink()
    sys.exit(print(message, file=sys.stderr) or 1)
if "--resume" in args and not transcript.exists():
    sys.exit(print(f"No conversation found with session ID: {session}", file=sys.stderr) or 1)
if "--session-id" in args and transcript.exists():
    sys.exit(print(f"Error: Session ID {session} is already in use.", file=sys.stderr) or 1)
mode = "bypassPermissions" if "--dangerously-skip-permissions" in args else (flag("--permission-mode") or "default")
if (base / "claude-wrong-mode").exists():
    mode = "default"


def emit(event):
    print(json.dumps(dict(event, session_id=session)), flush=True)


def lifecycle(message, state):
    emit({"type": "command_lifecycle", "command_uuid": message, "state": state})


inbox = queue.Queue()


def read():
    for line in sys.stdin:
        inbox.put(json.loads(line))
    inbox.put(None)


threading.Thread(target=read, daemon=True).start()
held = []  # messages Claude has and has not started on
ended = False  # the end of the input: run what is held, then exit
cost = 0.0


class Interrupted(Exception):
    pass


def receive(timeout):
    """Take one packet in. Raises Interrupted for an interrupt."""
    global ended
    try:
        packet = inbox.get(timeout=timeout)
    except queue.Empty:
        return
    if packet is None:
        ended = True
    elif packet["type"] == "user":
        lifecycle(packet["uuid"], "queued")
        held.append(packet)
    elif packet.get("request", {}).get("subtype") == "interrupt":
        cancelled = [m["uuid"] for m in held] if packet["request"].get("cancel_queued") else []
        for message in cancelled:
            lifecycle(message, "cancelled")
        if cancelled:
            held.clear()
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": packet["request_id"],
                                                       "response": {"still_queued": [], "cancelled": cancelled}}})
        raise Interrupted


def gate(name):
    (base / f"{name}.reached").touch()
    while not (base / name).exists():
        receive(.02)


def assistant(**block):
    emit({"type": "assistant", "parent_tool_use_id": None, "message": {"role": "assistant", "content": [block]}})


def user(**block):
    emit({"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [block]}})


class Turn:
    def __init__(self, own=False):
        self.own = own
        self.opened, self.joined = ([] if own else list(held)), []
        if not own:
            held.clear()

    def start(self):
        for message in self.opened:
            lifecycle(message["uuid"], "started")
        emit({"type": "system", "subtype": "init", "permissionMode": mode, "model": flag("--model"),
              "cwd": os.getcwd(), "tools": ["Bash", "Read", "Edit"]})

    def text(self):
        return " + ".join(m["message"]["content"] for m in self.opened + self.joined)

    def tool(self, name):
        assistant(type="tool_use", id="toolu_1", name="Bash", input={"command": f"wait for {name}"})
        try:
            gate(name)
        except Interrupted:
            user(type="tool_result", tool_use_id="toolu_1", is_error=True, content="The tool use was rejected")
            raise
        user(type="tool_result", tool_use_id="toolu_1", is_error=False, content="ok")
        for message in held:  # taken in with the tool's result
            lifecycle(message["uuid"], "started")
        self.joined += held
        held.clear()

    def end(self, text=None, reason="completed"):
        global cost
        cost += 0.01
        state = "completed" if reason == "completed" else "cancelled"
        for message in self.joined:
            lifecycle(message["uuid"], state)
        usage = {"input_tokens": 3, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 5,
                 "output_tokens": 4, "output_tokens_details": {"thinking_tokens": 1}}
        event = {"type": "result", "subtype": "error_during_execution" if reason.startswith("aborted") else "success",
                 "is_error": reason != "completed", "result": text, "usage": usage, "total_cost_usd": cost,
                 "num_turns": 1, "permission_denials": [], "terminal_reason": reason}
        if self.opened or self.joined:
            event["user_message_uuids"] = [m["uuid"] for m in self.opened + self.joined]
        if self.own:
            event["origin"] = {"kind": "task-notification"}
        emit(event)
        for message in self.opened:
            lifecycle(message["uuid"], state)


def run_turn():
    turn = Turn()
    turn.start()
    if (base / "claude-die-started").exists():
        (base / "claude-die-started").unlink()
        os._exit(1)
    text = turn.text()
    with transcript.open("a") as stream:
        print(json.dumps({"uuid": turn.opened[0]["uuid"], "text": text}), file=stream)
    if "spawn" in text:
        child = subprocess.Popen([sys.executable, "-c", "import time\nwhile True: time.sleep(1)"],
                                 start_new_session=True)
        (base / "descendant.new").write_text(str(child.pid))
        (base / "descendant.new").rename(base / "descendant")
    try:
        if "hold" in text or "spawn" in text:
            turn.tool("release")
        if "slow" in text:
            gate("final")
    except Interrupted:
        turn.end(reason="aborted_tools" if "slow" not in text else "aborted_streaming")
        return
    if "fail" in text:
        assistant(type="text", text="API Error: overloaded")
        turn.end("API Error: overloaded", "api_error")
    else:
        turns = len(transcript.read_text().splitlines())
        reply = f"done: {turn.text()} (message {turns} of this session)"
        assistant(type="text", text=reply)
        turn.end(reply)
    if "background" in text:
        run_own_turn()


def run_own_turn():
    turn = Turn(own=True)
    emit({"type": "system", "subtype": "task_notification", "status": "completed"})
    turn.start()
    try:
        turn.tool("own")
    except Interrupted:
        turn.end(reason="aborted_tools")
        return
    assistant(type="text", text="task noticed")
    turn.end("task noticed" + (f", done: {turn.text()}" if turn.joined else ""))


started = False
while True:
    try:
        receive(.02)
        while not inbox.empty():
            receive(.02)
        if held and not started:
            if (base / "claude-die-once").exists():
                print((base / "claude-die-once").read_text(), flush=True)
                (base / "claude-die-once").unlink()
                os._exit(1)
            if (base / "claude-start-gate").exists():
                gate("start")
    except Interrupted:
        continue
    if held:
        started = True
        run_turn()
        if (base / "claude-next-gate").exists():
            with suppress(Interrupted):
                gate("next")
    elif ended:
        break
