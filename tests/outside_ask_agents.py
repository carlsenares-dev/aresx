#!/usr/bin/env python3
"""Offline stand-ins for Claude Code and Codex that use a job's `ask` tool as the real ones do.

    outside_ask_agents.py claude FOLDER ARGUMENTS...
    outside_ask_agents.py codex FOLDER ARGUMENTS...

Each starts the MCP server that its own command line configures, checks what the real agent checks before it lets the
model call a tool, and calls it over the server's stdio. `Client` is the MCP client they use; the tests use it too, to
stand for one more server of the same run whose moments they choose themselves.

Files in FOLDER are the only channel to the test. Every launch is a line in `launches`, every server that was started
a line in `servers`, every line a server printed a line in `printed`. The words of a message choose what its turn does:
  ask:NAME     ask the question NAME and wait for the answer. The question's text is the file NAME.question, or else
               "What about NAME?". The answer is written to NAME.result once it came.
  open:NAME    ask it without waiting: one of several parallel tool calls
  join         wait for the answers to everything this turn opened
  gate:NAME    create NAME.reached and wait until the test creates NAME
  bg:NAME      (Claude) a background subagent asks NAME and prints nothing until it is over. With bg:NAME+ it then
               works on silently until the file NAME.go exists. Claude's own turn afterwards reports on it.
  idle:NAME    (Claude) a background task that asks nothing and ends once the file NAME exists
  fail, exit   end the turn with an error; end the agent's process at once
Other words mean nothing. A message that arrives during a turn joins it after the current step, and its words are
carried out next. The report has the message, a line "heard: TEXT" per message that joined, and "NAME -> ANSWER" lines.
Files that exist when Claude starts: `init-states`, a JSON list of what each turn's init says about the server
(connected, pending, failed or missing; the last one is repeated).
"""
from collections import deque
from contextlib import suppress
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import uuid

SERVER = "aresx_job"
TOOL = "ask"
# What Codex passes on to an MCP server; the rest of its environment stays behind.
CODEX_ENVIRONMENT = ("HOME", "LOGNAME", "PATH", "SHELL", "USER", "__CF_USER_TEXT_ENCODING", "LANG", "LC_ALL", "TERM",
                     "TMPDIR", "TZ")


class Client:
    """An MCP client on a server's stdio. `heard` is called with (id, response) as soon as a response arrives."""

    def __init__(self, command, args, env=None, cwd=None, heard=None, printed=None):
        self.process = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=env, cwd=cwd)
        self.heard, self.printed = heard, printed
        self.lines = []  # every line the server printed, as bytes
        self.responses = {}
        self.changed = threading.Condition()
        self.writing = threading.Lock()
        self.last = 0
        self.closed = False  # the server closed its output
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.process.stdout:
            if self.printed:
                with self.printed.open("ab") as stream:
                    stream.write(line)
            with self.changed:
                self.lines.append(line)
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if isinstance(message, dict) and "id" in message and "method" not in message:
                    self.responses[message["id"]] = message
                    if self.heard:
                        self.heard(message["id"], message)
                self.changed.notify_all()
        with self.changed:
            self.closed = True
            self.changed.notify_all()

    def write(self, message):
        try:
            line = json.dumps(message, ensure_ascii=False).encode()  # as both agents write it
        except UnicodeEncodeError:  # half a surrogate pair
            line = json.dumps(message).encode()
        self.write_line(line)

    def write_line(self, line):
        with self.writing:
            self.process.stdin.write(line + b"\n")
            self.process.stdin.flush()

    def request(self, method, params=None, ident=None):
        if ident is None:
            self.last += 1
            ident = self.last
        self.write({"jsonrpc": "2.0", "id": ident, "method": method, **({} if params is None else {"params": params})})
        return ident

    def notify(self, method, params=None):
        self.write({"jsonrpc": "2.0", "method": method, **({} if params is None else {"params": params})})

    def response(self, ident, timeout=15):
        """The response, or None when the server closed its output or the time is over."""
        with self.changed:
            self.changed.wait_for(lambda: ident in self.responses or self.closed, timeout)
            return self.responses.get(ident)

    def handshake(self, version="2025-06-18", probe=None):
        """Initialize as the agents do; returns (initialize's result, the tools)."""
        if probe:  # Codex asks this first and takes method-not-found for an answer
            reply = self.response(self.request(probe, {}))
            if not reply or "error" not in reply:
                raise RuntimeError(f"No answer to {probe}: {reply}")
        reply = self.response(self.request("initialize", {
            "protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "stand-in", "version": "1"}}))
        if not reply or "result" not in reply:
            raise RuntimeError(f"The server did not initialize: {reply}")
        self.notify("notifications/initialized")
        tools = self.response(self.request("tools/list", {}))
        if not tools or "result" not in tools:
            raise RuntimeError(f"The server listed no tools: {tools}")
        return reply["result"], tools["result"]["tools"]

    def ask(self, question, ident=None):
        return self.call({"question": question}, ident)

    def call(self, arguments, ident=None, tool=TOOL):
        return self.request("tools/call", {"name": tool, "arguments": arguments}, ident)

    def cancel(self, ident, reason="The user interrupted the turn"):
        self.notify("notifications/cancelled", {"requestId": ident, "reason": reason})

    def close(self, timeout=5):
        """Close the server's input, as an agent that ends does. Returns whether the server then ended by itself."""
        with suppress(OSError, ValueError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout)
            ended = True
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            ended = False
        self.reader.join(2)
        with suppress(OSError):
            self.process.stdout.close()
        return ended

    def kill(self):
        self.process.kill()
        self.process.wait()
        self.reader.join(2)
        with suppress(OSError):
            self.process.stdin.close()
        self.process.stdout.close()


def text_of(response):
    """A tool result's text, or the message of a JSON-RPC error."""
    if "error" in response:
        return response["error"]["message"]
    return "\n".join(block["text"] for block in response["result"]["content"] if block["type"] == "text")


def is_error(response):
    return "error" in response or bool(response["result"].get("isError"))


class TomlError(ValueError):
    pass


def toml(text):
    """One TOML value (the kinds a -c override uses), as strict about strings as Codex is."""
    value, rest = toml_value(text.strip())
    if rest.strip():
        raise TomlError(f"Left over after a value: {rest!r}")
    return value


def toml_value(text):
    if text.startswith('"'):
        out, i = [], 1
        simple = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
        while True:
            char = text[i:i + 1]
            if not char:
                raise TomlError("A string without an end")
            if char == '"':
                return "".join(out), text[i + 1:]
            if char == "\\":
                code = text[i + 1:i + 2]
                if code in simple:
                    out.append(simple[code])
                    i += 2
                    continue
                size = {"u": 4, "U": 8}.get(code)
                digits = text[i + 2:i + 2 + (size or 0)]
                if not size or not re.fullmatch(f"[0-9A-Fa-f]{{{size}}}", digits):
                    raise TomlError(f"An unknown escape: {text[i:i + 10]!r}")
                number = int(digits, 16)
                if 0xD800 <= number <= 0xDFFF or number > 0x10FFFF:
                    raise TomlError("An escape that is no Unicode character")
                out.append(chr(number))
                i += 2 + size
                continue
            if (ord(char) < 32 and char != "\t") or ord(char) == 127:
                raise TomlError("A bare control character in a string")
            out.append(char)
            i += 1
    if text.startswith("'"):
        value, end, rest = text[1:].partition("'")
        if not end or "\n" in value:
            raise TomlError("A string without an end")
        return value, rest
    if text.startswith("["):
        values, rest = [], text[1:].lstrip()
        while not rest.startswith("]"):
            value, rest = toml_value(rest)
            values.append(value)
            rest = rest.lstrip()
            if rest.startswith(","):
                rest = rest[1:].lstrip()
            elif not rest.startswith("]"):
                raise TomlError("An array without an end")
        return values, rest[1:]
    if text.startswith("{"):
        table, rest = {}, text[1:].lstrip()
        while not rest.startswith("}"):
            path, rest = toml_key(rest)
            value, rest = toml_value(rest.lstrip())
            place(table, path, value)
            rest = rest.lstrip()
            if rest.startswith(","):
                rest = rest[1:].lstrip()
            elif not rest.startswith("}"):
                raise TomlError("A table without an end")
        return table, rest[1:]
    match = re.match(r"true\b|false\b|[+-]?[0-9][0-9_]*(\.[0-9]+)?([eE][+-]?[0-9]+)?", text)
    if not match:
        raise TomlError(f"No TOML value: {text[:40]!r}")
    word = match.group()
    value = word == "true" if word in ("true", "false") else (
        float(word) if match.group(1) or match.group(2) else int(word.replace("_", "")))
    return value, text[match.end():]


def toml_key(text):
    """A dotted key up to its `=`."""
    path = []
    while True:
        text = text.lstrip()
        match = re.match(r"[A-Za-z0-9_-]+", text)
        if match:
            part, text = match.group(), text[match.end():]
        elif text[:1] in ('"', "'"):
            part, text = toml_value(text)
        else:
            raise TomlError(f"No key: {text[:40]!r}")
        path.append(part)
        text = text.lstrip()
        if text.startswith("="):
            return path, text[1:]
        if not text.startswith("."):
            raise TomlError(f"No key: {text[:40]!r}")
        text = text[1:]


def place(table, path, value):
    for part in path[:-1]:
        if not isinstance(table.get(part), dict):
            table[part] = {}
        table = table[part]
    table[path[-1]] = value


def overrides(pairs):
    """The configuration of Codex's -c options. A value that is no TOML counts as a plain string, as with Codex."""
    table = {}
    for pair in pairs:
        path, rest = toml_key(pair)
        try:
            value = toml(rest)
        except TomlError:
            value = rest.strip().strip("\"'")
        place(table, path, value)
    return table


def toml_file(path):
    table, current = {}, []
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else ():
        line = line.strip()
        if line.startswith("["):
            current, _ = toml_key(line.strip("[]") + "=")
            place(table, current, {})
        elif line and not line.startswith("#"):
            key, rest = toml_key(line)
            place(table, current + key, toml(rest))
    return table


class Interrupted(Exception):
    pass


class Refused(Exception):
    """The agent would not let the model call the tool."""


class Agent:
    """What both stand-ins share: the job's server, its questions, and the words of a message."""

    def __init__(self, folder, args):
        self.folder, self.args = folder, args
        self.client = None
        self.problem = "No such tool"  # why the model cannot call the tool, or None
        self.calls = {}  # question name -> request id
        self.mine = []  # the questions of the open turn
        self.inbox = queue.Queue()
        self.log("launches", argv=args, cwd=os.getcwd(), pid=os.getpid(), agent=type(self).__name__.lower())
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in sys.stdin:
            self.inbox.put(json.loads(line))
        self.inbox.put(None)

    def log(self, name, **row):
        with (self.folder / name).open("a") as stream:
            stream.write(json.dumps(row) + "\n")

    def emit(self, message):
        print(json.dumps(message), flush=True)

    def connect(self, config, env, probe):
        """Start the server that the configuration names; whether it came up."""
        env = dict(env, **config.get("env", {}))
        row = dict(command=config["command"], args=config["args"], env=env, cwd=os.getcwd(), config=config)
        self.client = Client(config["command"], config["args"], env, heard=self.heard, printed=self.folder / "printed")
        try:
            first, tools = self.client.handshake("2025-11-25" if probe else "2025-06-18", probe)
        except (RuntimeError, OSError) as error:
            self.log("servers", **row, error=str(error))
            return False
        self.log("servers", **row, pid=self.client.process.pid, initialize=first, tools=tools)
        return any(tool["name"] == TOOL for tool in tools)

    def heard(self, ident, response):
        for name, call in list(self.calls.items()):
            if call == ident:
                target = self.folder / f"{name}.result"
                target.with_suffix(".part").write_text(json.dumps(response))
                target.with_suffix(".part").rename(target)

    def ask(self, name):
        if self.problem:
            raise Refused(self.problem)
        text = self.folder / f"{name}.question"
        self.client.last += 1
        self.calls[name] = self.client.last
        self.client.ask(text.read_bytes().decode() if text.exists() else f"What about {name}?", self.client.last)

    def answer(self, name):
        """What came back for a question, or None while it is open."""
        if name not in self.calls:
            return None
        result = self.folder / f"{name}.result"
        if not result.exists():
            if self.client.closed:
                return "the server ended"
            return None
        return text_of(json.loads(result.read_text()))

    def cancel_mine(self):
        for name in self.mine:
            if self.answer(name) is None:
                self.client.cancel(self.calls[name])
        self.mine = []

    def until(self, check):
        while not check():
            self.receive(.02)

    def gate(self, name):
        (self.folder / f"{name}.reached").touch()
        self.until((self.folder / name).exists)

    def perform(self, text, said, step_ended):
        """Carry out a message's words. step_ended returns the texts that joined the turn."""
        words = deque(text.split())
        self.mine = []

        def opened(name):
            try:
                self.ask(name)
                self.mine.append(name)
                return True
            except Refused as refusal:
                said.append(f"{name} -> refused: {refusal}")

        while words:
            verb, _, name = words.popleft().partition(":")
            if verb == "ask" and name:
                if opened(name):
                    self.until(lambda: self.answer(name) is not None)
                    said.append(f"{name} -> {self.answer(name)}")
                    self.mine.remove(name)
            elif verb == "open" and name:
                opened(name)
            elif verb == "join":
                for each in list(self.mine):
                    self.until(lambda: self.answer(each) is not None)
                    said.append(f"{each} -> {self.answer(each)}")
                    self.mine.remove(each)
            elif verb == "gate" and name:
                self.gate(name)
            elif verb == "bg" and name:
                try:
                    self.background(name)
                except Refused as refusal:
                    said.append(f"{name} -> refused: {refusal}")
            elif verb == "idle" and name:
                self.background(name, asks=False)
            elif verb == "exit" and not name:
                os._exit(1)
            else:
                continue
            for joined in step_ended():
                said.append(f"heard: {joined}")
                words.extendleft(reversed(joined.split()))

    def close(self):
        if self.client:
            self.client.close(timeout=2)


class Claude(Agent):
    """`claude -p` with stream-json on both sides. Its events are those of tests/fake-claude.py."""

    def __init__(self, folder, args):
        super().__init__(folder, args)
        self.session = self.flag("--session-id") or self.flag("--resume")
        self.mode = "bypassPermissions" if "--dangerously-skip-permissions" in args else (
            self.flag("--permission-mode") or "default")
        self.held, self.joined, self.ended, self.cost = [], [], False, 0.0
        self.live, self.notices = {}, []
        states = folder / "init-states"
        self.states = json.loads(states.read_text()) if states.exists() else ["connected"]
        self.up = False
        config = {}
        for value in self.values("--mcp-config"):
            text = Path(value).read_text() if not value.lstrip().startswith("{") else value
            config.update(json.loads(text)["mcpServers"])
        if SERVER in config:
            self.up = self.connect(config[SERVER], dict(os.environ), None)
            allowed = json.loads(self.flag("--settings") or "{}").get("permissions", {}).get("allow", [])
            if not self.up:
                self.problem = "No such tool"
            elif self.mode != "bypassPermissions" and f"mcp__{SERVER}__{TOOL}" not in allowed:
                self.problem = "Permission to use it has been denied"
            else:
                self.problem = None

    def flag(self, name):
        return self.args[self.args.index(name) + 1] if name in self.args else None

    def values(self, name):
        """All values of an option that takes several."""
        found, taking = [], False
        for arg in self.args:
            if arg.startswith("-"):
                taking = arg == name
            elif taking:
                found.append(arg)
        return found

    def emit(self, event):
        super().emit(dict(event, session_id=self.session))

    def lifecycle(self, message, state):
        self.emit({"type": "command_lifecycle", "command_uuid": message["uuid"], "state": state})

    def receive(self, timeout):
        self.notice_ends()
        try:
            packet = self.inbox.get(timeout=timeout)
        except queue.Empty:
            return
        if packet is None:
            self.ended = True
            raise Interrupted
        if packet["type"] == "user":
            self.lifecycle(packet, "queued")
            self.held.append(packet)
        elif packet.get("request", {}).get("subtype") == "interrupt":
            dropped = list(self.held) if packet["request"].get("cancel_queued") else []
            for message in dropped:
                self.lifecycle(message, "cancelled")
                self.held.remove(message)
            self.emit({"type": "control_response", "response": {
                "subtype": "success", "request_id": packet["request_id"],
                "response": {"still_queued": [], "cancelled": [m["uuid"] for m in dropped]}}})
            raise Interrupted

    def init(self):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if state == "connected" and not self.up:
            state = "failed"
        servers = [{"name": SERVER, "status": state}] if "--mcp-config" in self.args and state != "missing" else []
        tools = ["Bash", "Read", "Edit"] + ([f"mcp__{SERVER}__{TOOL}"] if self.problem is None else [])
        self.emit({"type": "system", "subtype": "init", "permissionMode": self.mode, "model": self.flag("--model"),
                   "cwd": os.getcwd(), "tools": tools, "mcp_servers": servers})

    def assistant(self, **block):
        self.emit({"type": "assistant", "parent_tool_use_id": None,
                   "message": {"role": "assistant", "content": [block]}})

    def tool_result(self, failed=False):
        self.emit({"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": failed, "content": "result"}]}})

    def background(self, name, asks=True):
        """Start a background subagent. It lives in this process, so it ends with it."""
        name, plus, _ = name.partition("+")
        if asks:
            self.ask(name)
        self.assistant(type="tool_use", id="toolu_1", name="Agent", input={
            "description": f"background {name}", "prompt": "Look", "run_in_background": True})
        self.live[name] = (self.folder / f"{name}.go").exists if plus else (
            (lambda: True) if asks else (self.folder / name).exists)
        self.tasks_changed()
        self.emit({"type": "system", "subtype": "task_started", "task_id": name, "run_id": f"run-{name}",
                   "description": f"background {name}"})

    def tasks_changed(self):
        self.emit({"type": "system", "subtype": "background_tasks_changed", "tasks": [
            {"task_id": name, "run_id": f"run-{name}", "task_type": "local_agent", "description": f"background {name}"}
            for name in self.live]})

    def notice_ends(self):
        for name, over in list(self.live.items()):
            if (name in self.calls and self.answer(name) is None) or not over():
                continue
            del self.live[name]
            self.notices.append(name)
            self.emit({"type": "system", "subtype": "task_notification", "task_id": name, "run_id": f"run-{name}",
                       "status": "completed"})
            self.tasks_changed()

    def step_ended(self):
        self.assistant(type="tool_use", id="toolu_1", name="Bash", input={"command": "true"})
        self.tool_result()
        self.notices.clear()
        texts = []
        for message in self.held:
            self.lifecycle(message, "started")
            texts.append(message["message"]["content"])
        self.joined += self.held
        self.held = []
        return texts

    def finish(self, opened, text, reason="completed", own=None):
        self.cost += .01
        failed = reason != "completed"
        state = "cancelled" if failed else "completed"
        for message in self.joined:
            self.lifecycle(message, state)
        aborted = reason.startswith("aborted")
        event = {"type": "result", "subtype": "error_during_execution" if aborted else "success", "is_error": failed,
                 "result": text, "usage": {"input_tokens": 3, "output_tokens": 4}, "total_cost_usd": self.cost,
                 "num_turns": 1, "permission_denials": [], "terminal_reason": reason}
        if opened or self.joined:
            event["user_message_uuids"] = [m["uuid"] for m in opened + self.joined]
        if own:
            event["origin"] = {"kind": "task-notification", "runId": f"run-{own}"}
        self.emit(event)
        for message in opened:
            self.lifecycle(message, state)
        self.joined = []

    def turn(self):
        opened, self.held = self.held, []
        text = " ".join(m["message"]["content"] for m in opened)
        for message in opened:
            self.lifecycle(message, "started")
        self.init()
        said = [f"report: {text}"]
        try:
            self.perform(text, said, self.step_ended)
        except Interrupted:
            self.cancel_mine()
            self.tool_result(failed=True)
            self.finish(opened, None, "aborted_tools")
            return
        self.mine = []
        if "fail" in text.split():
            self.assistant(type="text", text="API Error: overloaded")
            self.finish(opened, "API Error: overloaded", "api_error")
            return
        self.assistant(type="text", text="\n".join(said))
        self.finish(opened, "\n".join(said))

    def own_turn(self, name):
        self.init()
        text = f"noticed {name}" + (f" -> {self.answer(name)}" if name in self.calls else "")
        self.assistant(type="text", text=text)
        self.finish([], text, own=name)

    def run(self):
        while not self.ended:
            try:
                self.receive(.02)
                while not self.inbox.empty():
                    self.receive(.02)
            except Interrupted:
                continue
            if self.notices:
                self.own_turn(self.notices.pop(0))
            elif self.held:
                self.turn()
        self.close()


class Codex(Agent):
    """`codex app-server --stdio`. Its answers are those of tests/fake-codex.py."""

    def __init__(self, folder, args):
        super().__init__(folder, args)
        self.config = overrides([args[i + 1] for i, arg in enumerate(args) if arg == "-c"])
        self.thread = self.turn_id = None
        self.steered, self.total = [], 0
        self.text = None

    def reply(self, ident, result=None, error=None):
        self.emit({"id": ident, "result": result or {}} if error is None else
                  {"id": ident, "error": {"message": error}})

    def tell(self, method, **params):
        self.emit({"method": method, "params": params})

    def open(self, params):
        """What Codex does as it opens a thread: settle the configuration and start its MCP servers."""
        config = toml_file(Path(os.environ["CODEX_HOME"]) / "config.toml") if os.environ.get("CODEX_HOME") else {}
        for key, value in self.config.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key] = dict(config[key], **value)
            else:
                config[key] = value
        for key, value in (params.get("config") or {}).items():
            place(config, key.split("."), value)  # given with the thread, a key replaces what stood there
        servers = config.get("mcp_servers", {})
        self.log("configured", servers=servers)
        if SERVER not in servers:
            return None
        ours = servers[SERVER]
        env = {k: os.environ[k] for k in CODEX_ENVIRONMENT if k in os.environ}
        if not self.connect(ours, env, "server/discover"):
            return f"required MCP server {SERVER} failed to start" if ours.get("required") is True else None
        approve = ours.get("default_tools_approval_mode") == "approve"
        self.problem = None if approve else "The tool call requires approval"

    def receive(self, timeout):
        try:
            packet = self.inbox.get(timeout=timeout)
        except queue.Empty:
            return
        if packet is None:
            self.close()
            os._exit(0)
        method, params, ident = packet["method"], packet.get("params") or {}, packet.get("id")
        if method == "config/read":
            here = toml_file(Path(os.environ["CODEX_HOME"]) / "config.toml")
            self.reply(ident, {"config": dict(here, **self.config), "layers": [
                {"name": {"type": "sessionFlags"}, "config": self.config}, {"name": {"type": "user"}, "config": here}]})
        elif method == "model/list":
            self.reply(ident, {"data": [{"model": "gpt-6.2-sol"}, {"model": "luna"}], "nextCursor": None})
        elif method in ("thread/start", "thread/resume"):
            problem = self.open(params)
            if problem:
                self.reply(ident, error=problem)
                return
            self.thread = params.get("threadId") or str(uuid.uuid4())
            count = self.folder / f"thread-{self.thread}"
            self.total = int(count.read_text()) if count.exists() else 0
            kind = {"read-only": "readOnly", "danger-full-access": "dangerFullAccess"}
            self.reply(ident, {"thread": {"id": self.thread, "path": None, "turns": []}, "approvalPolicy": "never",
                               "reasoningEffort": "low",
                               "sandbox": {"type": kind.get(params.get("sandbox"), "workspaceWrite")}})
        elif method == "turn/start":
            self.turn_id, self.text = str(uuid.uuid4()), params["input"][0]["text"]
            self.reply(ident, {"turn": {"id": self.turn_id}})
        elif method == "turn/steer":
            if params["expectedTurnId"] != self.turn_id:
                self.reply(ident, error="no active turn to steer")
                return
            self.reply(ident, {"turnId": self.turn_id})
            self.steered.append(params["input"][0]["text"])
        elif method == "turn/interrupt":
            if params["turnId"] != self.turn_id:
                self.reply(ident, error="no active turn to interrupt")
                return
            self.reply(ident)
            raise Interrupted
        elif method != "initialized":
            self.reply(ident, {"rateLimits": {}} if method == "account/rateLimits/read" else {})

    def background(self, name, asks=True):
        raise RuntimeError("Codex leaves nothing running after a turn")

    def step_ended(self):
        joined, self.steered = self.steered, []
        return joined

    def finish(self, text, status, error=None):
        self.total += 1
        (self.folder / f"thread-{self.thread}").write_text(str(self.total))
        used = {"inputTokens": 15 * self.total, "cachedInputTokens": 4 * self.total, "outputTokens": 7 * self.total,
                "reasoningOutputTokens": 2 * self.total, "totalTokens": 22 * self.total}
        self.tell("thread/tokenUsage/updated", threadId=self.thread, turnId=self.turn_id,
                  tokenUsage={"total": used, "last": used})
        if text is not None:
            self.tell("item/completed", threadId=self.thread, turnId=self.turn_id,
                      item={"type": "agentMessage", "phase": "final_answer", "text": text})
        turn, self.turn_id = self.turn_id, None
        self.tell("turn/completed", threadId=self.thread, turn={
            "id": turn, "items": [], "status": status, "error": error and {"message": error}})

    def run(self):
        while True:
            with suppress(Interrupted):
                self.receive(.02)
            if self.text is None:
                continue
            text, self.text = self.text, None
            said = [f"report: {text}"]
            try:
                self.perform(text, said, self.step_ended)
            except Interrupted:
                self.cancel_mine()
                self.finish(None, "interrupted")
                continue
            self.mine = []
            if "fail" in text.split():
                self.finish(None, "failed", "overloaded")
            else:
                self.finish("\n".join(said), "completed")


def main(kind, folder, *args):
    if args == ("--version",):
        print("2.1.354 (Claude Code stand-in)" if kind == "claude" else "codex-cli stand-in")
    elif args == ("--help",):
        help_file = folder / "claude-help"
        print(help_file.read_text() if help_file.exists() else "")
    else:
        {"claude": Claude, "codex": Codex}[kind](folder, list(args)).run()


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]), *sys.argv[3:])
