#!/usr/bin/env python3
"""Offline JSON-RPC fixture. Messages starting with 'finish' complete their turn. A turn that starts with 'ask TEXT' calls
the job's `ask` tool with TEXT, and completes with the answer as its report."""
import json
import os
from pathlib import Path
import select
import time
import subprocess
import sys
import threading
import uuid

base = Path(os.environ["FAKE_CODEX"])
args = sys.argv[1:]
methods = ("initialize", "model/list", "config/read", "thread/start", "thread/resume", "turn/start",
           "turn/steer", "turn/interrupt", "account/rateLimits/read")
notifications = ("turn/completed", "item/completed", "thread/tokenUsage/updated",
                 "account/rateLimits/updated", "error")
if args == ["--version"] or "generate-json-schema" in args:
    with (base / "doctor-env").open("a") as stream:
        print(json.dumps(sorted(os.environ)), file=stream)
if args == ["--version"]:
    sys.exit(print("codex-cli fixture"))
if "generate-json-schema" in args:
    out = Path(args[args.index("--out") + 1])
    for name, entries in (("ClientRequest", methods), ("ServerNotification", notifications),
                          ("ClientNotification", ["initialized"])):
        (out / (name + ".json")).write_text(json.dumps({"oneOf": [
            {"properties": {"method": {"enum": [k]}}} for k in entries]}))
    sys.exit(0)
assert args[:2] == ["app-server", "--stdio"]
thread = turn = None
total = 0
ask = None  # the client of the job's `ask` server
writing = threading.Lock()
rates = {"primary": {"usedPercent": 21, "resetsAt": 23456, "windowDurationMins": 300},
         "secondary": {"usedPercent": 43, "resetsAt": 34567, "windowDurationMins": 10080}}


def write(data):
    with writing:
        print(json.dumps(data), flush=True)


def flag_config():
    """The MCP servers that the -c overrides name. TOML's strings, lists and numbers in them are JSON as well."""
    servers = {}
    for override in args[2:]:
        key, _, value = override.partition("=")
        if key.startswith("mcp_servers."):
            _, name, setting = key.split(".")
            servers.setdefault(name, {})[setting] = json.loads(value)
    return {"mcp_servers": servers} if servers else {}


def start_ask(config):
    """As Codex does, a thread's own mcp_servers table replaces the one from the command line."""
    server = (config or flag_config()).get("mcp_servers", {}).get("aresx_job")
    if not server:
        return None
    from mcp_client import Client  # here, so a copy of this file runs from another folder, as with fake-claude.py
    assert server["required"] is True and server["default_tools_approval_mode"] == "approve"
    client = Client(server["command"], server["args"])
    assert client.initialize() == ["ask"]
    return client


def ask_session(question):
    """The turn's call. It ends the turn with the answer; a cancelled call gets none."""
    global call
    call = ask.ask(question)

    def finish(call=call):
        answer = ask.result(call, timeout=None)
        if answer:
            complete(f"told: {answer[0]}", "completed")
    threading.Thread(target=finish, daemon=True).start()


call = None  # the call that the turn waits for


def notify(method, **params):
    write(dict(method=method, params=params))


def fork_sleepers():
    child = subprocess.Popen(["/bin/sleep", "120"], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    (base / "setsid.pid").write_text(str(child.pid))
    if os.fork() == 0:
        os.setsid()
        if os.fork():
            os._exit(0)
        # Strip the environment, leave the worktree, close all inherited streams.
        # Cleanup must depend on kernel membership, not a marker or cwd.
        os.chdir("/")
        for fd in (0, 1, 2):
            os.close(fd)
        (base / "orphan.pid").write_text(str(os.getpid()))
        os.execve("/bin/sleep", ["sleep", "120"], {})


def commands():
    """The turn's command events. FAKE_CODEX_COMMAND changes the default one, or is a list of several; with
    FAKE_CODEX_COMMAND_ROLE (finder or verifier) only in that kind of review worktree."""
    command = dict(type="commandExecution", command="echo fixture", exitCode=0)
    role = os.environ.get("FAKE_CODEX_COMMAND_ROLE")
    if "FAKE_CODEX_COMMAND" not in os.environ or (
            role and role != ("finder" if Path.cwd().name == "finders" else "verifier")):
        if os.environ.get("FAKE_CODEX_REVIEW"):
            output = subprocess.check_output(["git", "diff", "main", "HEAD"], text=True)
            events = [dict(command, command="git diff main HEAD", status="completed", aggregatedOutput=output)]
            if Path.cwd().name != "finders" and Path("config.py").is_file():
                events.append(dict(command, command="cat config.py", status="completed",
                                   aggregatedOutput=Path("config.py").read_text()))
            return events
        return [command]
    changes = json.loads(os.environ["FAKE_CODEX_COMMAND"])
    return [dict(command, **change) for change in (changes if isinstance(changes, list) else [changes])]


def complete(text, outcome):
    global turn
    for item in (*commands(),
                 dict(type="fileChange", changes=[dict(path="sample.txt")]),
                 dict(type="agentMessage", phase="final_answer", text=text)):
        notify("item/completed", threadId=thread, turnId=turn, item=item)
    notify("turn/completed", threadId=thread, turn=dict(id=turn, items=[], status=outcome,
           error={"message": "fixture failure"} if outcome == "failed" else None))
    turn = None


def remember(params):
    if params.get("clientUserMessageId"):
        item = dict(type="userMessage", clientId=params["clientUserMessageId"])
        now = int(time.time())
        final = dict(type="agentMessage", text="Recovered final", phase="final_answer", id="answer")
        (base / (thread + ".unacked")).write_text(json.dumps(
            dict(id=turn, status="completed", startedAt=now - 2, completedAt=now, durationMs=2000,
                 items=[item, final], error=None)))


def nested(clear):
    inner = base / "inner"
    inner.mkdir(exist_ok=True)
    env = dict(os.environ, FAKE_CODEX=str(inner))
    if clear:
        # The double-fork test supplies only paths needed by this offline fixture.
        # In particular, the CLI must recognize its guardian from /proc ancestry.
        env = {k: env[k] for k in ("PATH", "ARESX_JOBS_DIR", "CODEX_BIN", "FAKE_CODEX", "HOME")}
    cli = [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/codex-job")]
    results = []
    commands = [["start", "inner", "-C", str(inner), "-m", "luna", "--lead", "inside", "--prompt", "sleepers"]]
    if sys.platform != "darwin":
        commands += [["send", "idle", "finish nested"], ["redirect", "idle", "finish"],
                     ["continue", "idle", "finish"], ["doctor", "--live"]]
    for args in commands:
        proc = subprocess.run(cli + args, env=env, capture_output=True, text=True, timeout=12)
        results.append([proc.returncode, proc.stderr])
    (base / "nested-result").write_text(json.dumps(results))


for line in sys.stdin:
    data = json.loads(line)
    method = data["method"]
    with (base / "calls").open("a") as log:
        print(json.dumps(dict(method=method, params=data.get("params"), argv=args,
                              pid=os.getpid())), file=log)
    if method == "initialized":
        continue
    p = data["params"]
    result = {}
    end = None
    if method == "initialize":
        (base / "env").write_text(json.dumps(sorted(os.environ)))
    elif method == "config/read":
        profile = base / "profile-config"  # what else the profile sets
        settings = json.loads(profile.read_text()) if profile.exists() else {}
        result = {"layers": [{"name": {"type": "sessionFlags"}, "config": flag_config()},
                             {"name": {"type": "user"}, "config": dict(settings, model_reasoning_effort="high")}]}
        merged = base / "merged-config"
        if p.get("includeLayers") is False and merged.exists():
            result = {"config": json.loads(merged.read_text()), "layers": None}
    elif method == "model/list":
        more = not p.get("cursor")
        models = ["luna"] if more else ["gpt-6-luna", "gpt-6.2-sol"]
        result = {"data": [{"model": model} for model in models], "nextCursor": "next" if more else None}
    elif method in ("thread/start", "thread/resume"):
        delay = base / "thread-open-delay"
        if delay.exists():
            seconds = delay.read_text()
            if seconds == "withhold":
                continue  # Keep the connection open without answering the request.
            time.sleep(float(seconds))
        thread = p.get("threadId") or str(uuid.uuid4())
        ask = start_ask(p["config"] if "mcp_servers" in p["config"] else None)
        history = base / thread
        total = int(history.read_text()) if history.exists() else 0
        unacked = base / (thread + ".unacked")
        turns = [json.loads(unacked.read_text())] if not p.get("excludeTurns", True) and unacked.exists() else []
        result = dict(thread=dict(id=thread, path=str(history), turns=turns), approvalPolicy=p["approvalPolicy"],
                      reasoningEffort=p["config"].get("model_reasoning_effort", "low"),
                      sandbox=json.loads((base / "effective-sandbox").read_text())
                      if (base / "effective-sandbox").exists() else {"type": "workspaceWrite"})
        # As Codex 0.177.1 answers: the profile from -c default_permissions, unless a sandbox mode replaces it.
        named = [a.partition("=")[2].strip('"') for a in args if a.startswith("default_permissions=")]
        active = named[-1] if named and "sandbox" not in p else None
        if (base / "active-profile").exists():
            active = (base / "active-profile").read_text() or None
        result["activePermissionProfile"] = {"id": active, "extends": None} if active else None
    elif method == "turn/start":
        if p["input"][0]["text"] == "reject start":
            write({"id": data["id"], "error": {"message": "fixture refused the turn"}})
            continue
        assert not turn
        turn = str(uuid.uuid4())
        result = {"turn": {"id": turn}}
        text = p["input"][0]["text"]
        if text == "lost start ack":
            remember(p)
            os._exit(0)
        if text == "nested cleared":
            if os.fork() == 0:
                os.setsid()
                if os.fork():
                    os._exit(0)
                while not (base / "guardian.pid").exists() or os.getppid() != int((base / "guardian.pid").read_text()):
                    time.sleep(.01)
                nested(True)
                os._exit(0)
        if text == "nested":
            nested(False)
        if text in ("sleepers", "nested"):
            fork_sleepers()
        if text.startswith("finish") or text == "fail":
            end = text
        if "FAKE_CODEX_REVIEW" in os.environ:
            end = (os.environ.get("FAKE_CODEX_FINDINGS", '{"findings": []}') if Path.cwd().name == "finders"
                   else '{"verdict": "UNSURE", "summary": "It could go either way."}')
    elif method == "turn/steer":
        assert p["expectedTurnId"] == turn
        result = {"turnId": turn}
        text = p["input"][0]["text"]
        if text == "lost steer ack":
            remember(p)
            os._exit(0)
        if text == "timed out steer":
            continue  # Keep the connection open and withhold the response.
        if text == "finish across boundary":
            complete("first finished", "completed")
            write({"id": data["id"], "error": {"message": "no active turn to steer"}})
            continue
        if text == "exit retaining stdout":
            child = subprocess.Popen(["/bin/sleep", "12"], start_new_session=True)
            (base / "pipe.pid").write_text(str(child.pid))
            write(dict(id=data["id"], result=result))
            os._exit(0)
        if text.startswith("finish"):
            end = text
    elif method == "turn/interrupt":
        if (base / "late-interrupt").exists():
            complete("already finished", "completed")
            write({"id": data["id"], "error": {"message": "no active turn to interrupt"}})
            continue
        if (base / "startup-race").exists():
            (base / "startup-race").unlink()
            write({"id": data["id"], "error": {"message": "no active turn to interrupt"}})
            continue
        assert p["turnId"] == turn
        if call:
            ask.cancel(call)
            call = None
        if (base / "interrupt-before-reply").exists():
            complete("interrupt", "interrupted")
            notify("account/rateLimits/updated", rateLimits=rates)
            continue  # Keep the connection open with the interrupt reply still pending.
        end = "interrupt"
    elif method == "account/rateLimits/read":
        if (base / "no-limits").exists():
            write({"id": data["id"], "error": {"message": "offline"}})
            continue
        result = {"rateLimits": rates}
    else:
        raise ValueError(method)
    write(dict(id=data["id"], result=result))
    if method == "turn/start":
        total += 1
        (base / thread).write_text(str(total))
        usage = {k: total * v for k, v in dict(inputTokens=15, cachedInputTokens=4,
                 outputTokens=7, reasoningOutputTokens=2, totalTokens=22).items()}
        notify("thread/tokenUsage/updated", threadId=thread, turnId=turn,
               tokenUsage=dict(total=usage, last=usage))
        notify("account/rateLimits/updated", rateLimits=rates)
        notify("item/agentMessage/delta", turnId=turn, delta="SECRET_DELTA")
        if text.startswith("ask "):
            ask_session(text[4:])
    if method == "turn/start" and text == "block input":
        holder = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        (base / "holder.pid").write_text(str(holder.pid))
        select.select([0], [], [])
        (base / "write-pending").touch()
        while not (base / "exit-server").exists():
            time.sleep(.01)
        os._exit(0)
    if end:
        complete(end, {"interrupt": "interrupted", "fail": "failed"}.get(end, "completed"))

if (base / "delay-close").exists():
    (base / "closing").touch()
    while not (base / "release-close").exists():
        time.sleep(.01)
