#!/usr/bin/env python3
"""Offline stand-in for `claude -p --input-format stream-json --output-format stream-json --verbose`.

It prints the events Claude Code 2.1.354 prints, in the order recorded in claude-traces.json (test_claude_turns.py
compares the two). Messages that arrive during a turn join it at its next tool result; the others are held, and all
of them start together as the next turn. An interrupt ends the running turn at once and, with cancel_queued, cancels
the held messages. The end of a background task joins a turn in the same way, or else gets one of Claude's own.

It never sleeps to make something happen in time. Where a test needs a certain moment it waits at a gate: it creates
`NAME.reached` and goes on once the test has created `NAME`. Words in the prompt choose what a turn does:
  hold        run a tool until the gate `release` opens
  spawn       like hold, and first start a descendant in a new session, its pid in `descendant`
  slow        wait at the gate `final` in the middle of the final text
  fail        end with an API error
  bg:NAME     leave a background task running, which ends once the gate NAME opens. Claude's own turn then answers
              "NAME noticed"; it first runs a tool at the gate `own` after bg:NAME+, leaves the task NEXT running after
              bg:NAME>NEXT, and fails without a word or a token after bg:NAME!. `NAME.noticed` appears once it ended.
  background  bg:task+ whose task ends right after the turn
Files that exist when it starts change the process:
  claude-die-once       exit after acknowledging the first message, before starting on it, and print its text first
  claude-die-started    exit after starting on the first message, before storing the session
  claude-start-gate     wait at the gate `start` before starting on the first message (as for a slow MCP server)
  claude-next-gate      wait at the gate `next` after the result of every turn for messages
  claude-exit           exit with status 1, as soon as it appears and no turn runs
  claude-no-snapshots   never print background_tasks_changed, as versions before 2.1.203
"""
from contextlib import suppress
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading

base = Path(os.environ["FAKE_CLAUDE"])
args = sys.argv[1:]
if args == ["--version"]:
    sys.exit(print("2.1.354 (Claude Code fixture)"))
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
live = {}  # background tasks that run: name -> the kind of turn Claude takes once it has ended
notices = []  # the same for ended ones that Claude has not taken in yet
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


def tasks_changed():
    if not (base / "claude-no-snapshots").exists():
        emit({"type": "system", "subtype": "background_tasks_changed", "tasks": [
            {"task_id": name, "run_id": f"run-{name}", "task_type": "local_bash", "description": f"background {name}"}
            for name in live]})


def notice_ends():
    for name in [n for n in live if (base / n).exists()]:
        notices.append((name, live.pop(name)))
        emit({"type": "system", "subtype": "task_notification", "task_id": name, "run_id": f"run-{name}",
              "status": "completed"})
        tasks_changed()
        (base / f"{name}.noticed").touch()


def gate(name):
    (base / f"{name}.reached").touch()
    while not (base / name).exists():
        receive(.02)
        notice_ends()


def assistant(**block):
    emit({"type": "assistant", "parent_tool_use_id": None, "message": {"role": "assistant", "content": [block]}})


def user(**block):
    emit({"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [block]}})


class Turn:
    def __init__(self, own=None):
        self.own = own  # the ended task that this turn of Claude's own is for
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
            notices.clear()
            raise
        self.tool_result("toolu_1")

    def tool_result(self, use):
        """What waited is taken in with it."""
        user(type="tool_result", tool_use_id=use, is_error=False, content="ok")
        for message in held:
            lifecycle(message["uuid"], "started")
        self.joined += held
        held.clear()
        notices.clear()

    def leave(self, task):
        """Start a background task, NAME and what follows it."""
        name, then = re.fullmatch(r"([a-z0-9]+)(.*)", task).groups()
        assistant(type="tool_use", id=f"toolu_{name}", name="Bash",
                  input={"command": f"wait for {name}", "run_in_background": True})
        live[name] = then
        tasks_changed()
        emit({"type": "system", "subtype": "task_started", "task_id": name, "run_id": f"run-{name}",
              "description": f"background {name}"})
        self.tool_result(f"toolu_{name}")

    def end(self, text=None, reason="completed", spent=True):
        global cost
        cost += 0.01
        failed = reason not in ("completed", None)
        state = "cancelled" if failed else "completed"
        for message in self.joined:
            lifecycle(message["uuid"], state)
        usage = {"input_tokens": 3, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 5,
                 "output_tokens": 4, "output_tokens_details": {"thinking_tokens": 1}}
        if not spent:
            usage = {"input_tokens": 0, "output_tokens": 0}
        aborted = failed and reason.startswith("aborted")
        event = {"type": "result", "subtype": "error_during_execution" if aborted else "success",
                 "is_error": failed, "result": text, "usage": usage, "total_cost_usd": cost,
                 "num_turns": 1, "permission_denials": [], "terminal_reason": reason}
        if self.opened or self.joined:
            event["user_message_uuids"] = [m["uuid"] for m in self.opened + self.joined]
        if self.own:
            event["origin"] = {"kind": "task-notification", "runId": f"run-{self.own}"}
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
    for task in re.findall(r"\bbg:(\S+)", text) + ["task+"] * ("background" in text):
        turn.leave(task)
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
        (base / "task").touch()


def run_own_turn(name, then):
    turn = Turn(own=name)
    turn.start()
    if notices:  # the turn for the last one that waited answers them all
        turn.end("", reason=None, spent=False)
        return
    if then == "!":
        turn.end(reason="api_error", spent=False)
        return
    if then.startswith(">"):
        turn.leave(then[1:])
    try:
        if then == "+":
            turn.tool("own")
    except Interrupted:
        turn.end(reason="aborted_tools")
        return
    reply = f"{name} noticed" + (f", done: {turn.text()}" if turn.joined else "")
    assistant(type="text", text=reply)
    turn.end(reply)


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
    if (base / "claude-exit").exists():
        (base / "claude-exit").unlink()
        os._exit(1)
    notice_ends()
    if notices:
        run_own_turn(*notices.pop(0))
    elif held:
        started = True
        run_turn()
        if (base / "claude-next-gate").exists():
            with suppress(Interrupted):
                gate("next")
    elif ended and not live:
        break
