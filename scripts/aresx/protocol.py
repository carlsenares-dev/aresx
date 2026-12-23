"""The newline-delimited app-server protocol. All outbound RPC methods are allowlisted."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile

from . import processes
from .processes import clean_env, Disconnected, ENTRY, JobError, MAC, Rejected  # noqa: F401 (re-exported)

# A job started inside Claude Code's macOS shell sandbox can hang during initialize.
SANDBOX_HINT = (". If this ran inside the Claude Code shell sandbox, run codex-job with the sandbox off "
                "(Bash tool: dangerouslyDisableSandbox).")
# Starting Codex pages in a 300 MB binary behind a Node launcher, which takes seconds on a busy machine. Thread
# start and resume also take a shell snapshot, sync plugins and start MCP servers, each allowed its configured
# startup_timeout_sec (up to 120 s in use). A hung Codex still fails; a stop still cancels at once.
START_TIMEOUT = 60
THREAD_TIMEOUT = 180
METHODS = {"initialize", "model/list", "config/read", "thread/start", "thread/resume",
           "turn/start", "turn/steer", "turn/interrupt", "account/rateLimits/read"}
NOTIFICATIONS = {"turn/completed", "item/completed", "thread/tokenUsage/updated",
                 "account/rateLimits/updated", "error"}
DELTAS = ["item/agentMessage/delta", "item/commandExecution/outputDelta",
          "item/fileChange/outputDelta", "item/reasoning/textDelta", "item/reasoning/summaryTextDelta"]


def binary():
    exe = os.path.expanduser(os.environ.get("CODEX_BIN") or "codex")
    path = shutil.which(exe)
    if not path:
        raise JobError(f"Cannot find Codex binary: {exe}")
    return os.path.abspath(path)


def home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


class Server:
    def __init__(self, proc, reader, writer, status_socket=None):
        self.proc, self.input, self.output = proc, reader, writer
        self.pending = {}
        self.sequence = 0
        self.events = asyncio.Queue()
        self.disconnected = asyncio.get_running_loop().create_future()
        self.write_lock = asyncio.Lock()
        self.reader = asyncio.create_task(self.read())
        self.exited = asyncio.create_task(self.watch_process())
        self.child_exit = asyncio.create_task(self.watch_child(status_socket)) if status_socket else None

    def disconnect(self, error):
        if not self.disconnected.done():
            self.disconnected.set_result(error)
            self.output.transport.abort()
            self.events.put_nowait({"method": "closed", "params": {"error": error}})

    async def watch_process(self):
        code = await self.proc.wait()
        self.disconnect(f"Codex app-server exited (status {code})")

    async def watch_child(self, sock):
        await asyncio.get_running_loop().sock_recv(sock, 1)
        self.disconnect("Codex app-server exited")

    async def write_frame(self, packet):
        try:
            async with self.write_lock:
                self.output.write(json.dumps(packet).encode() + b"\n")
                await self.output.drain()
        except Exception as exc:
            self.disconnect(f"Cannot write to Codex: {exc}")

    async def exchange(self, packet, timeout, reply=None):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        writing = asyncio.create_task(self.write_frame(packet))
        try:
            while True:
                pending = {self.disconnected}
                if reply is not None:
                    pending.add(reply)
                if writing:
                    pending.add(writing)
                done, _ = await asyncio.wait(pending, timeout=max(0, deadline - loop.time()),
                                             return_when=asyncio.FIRST_COMPLETED)
                if reply is not None and reply.done():
                    envelope = reply.result()
                    if "error" in envelope:
                        raise Rejected(envelope["error"]["message"])
                    return envelope["result"]
                if not done:
                    method = packet.get("method", "response")
                    hint = SANDBOX_HINT if method == "initialize" and sys.platform == "darwin" else ""
                    self.disconnect("Codex timed out on " + method + hint)
                if self.disconnected.done():
                    raise Disconnected(self.disconnected.result())
                if writing in done:
                    writing.result()
                    writing = None
                    if reply is None:
                        return
        except asyncio.CancelledError:
            self.disconnect("Codex exchange cancelled")
            raise
        finally:
            if writing:
                writing.cancel()
                await asyncio.gather(writing, return_exceptions=True)

    async def write(self, packet, timeout=3):
        await self.exchange(packet, timeout)

    async def read(self):
        error = "Codex app-server closed the connection"
        try:
            async for line in self.input:
                data = json.loads(line)
                if "id" in data and "method" in data:
                    await self.write({"id": data["id"], "error": {
                        "code": -32601, "message": "Worker jobs do not handle server requests"}})
                elif "id" in data:
                    reply = self.pending.get(data["id"])
                    if reply and not reply.done():
                        reply.set_result(data)
                elif data.get("method") in NOTIFICATIONS:
                    self.events.put_nowait(data)
        except Exception as exc:
            error = f"Cannot read Codex response: {exc}"
        finally:
            self.disconnect(error)

    async def call(self, method, params, timeout=START_TIMEOUT):
        if method not in METHODS:
            raise JobError(f"Unsupported Codex request: {method}")
        if self.disconnected.done():
            raise Disconnected(self.disconnected.result())
        self.sequence += 1
        ident = self.sequence
        reply = self.pending[ident] = asyncio.get_running_loop().create_future()
        try:
            return await self.exchange(dict(id=ident, method=method, params=params), timeout, reply)
        finally:
            self.pending.pop(ident)
            reply.cancel()

    async def models(self, provider):
        cursor = None
        models = set()
        while True:
            result = await self.call("model/list", {"cursor": cursor, "includeHidden": True,
                                                     "modelProvider": provider})
            models.update(item["model"] for item in result["data"])
            cursor = result.get("nextCursor")
            if not cursor:
                return sorted(models)


@asynccontextmanager
async def connect(cwd, config=(), env=None, *, standalone=False, experimental=False):
    args = [binary(), "app-server", "--stdio"]
    for override in config:
        args.extend(["-c", override])
    status = child_status = None
    if standalone and not MAC:
        status, child_status = socket.socketpair()
        status.setblocking(False)
        args = [*processes.PYTHON, ENTRY, "_limits_server", str(os.getpid()), str(child_status.fileno()), *args]
    parent, child = socket.socketpair()
    try:
        with child:
            proc = await asyncio.create_subprocess_exec(*args, cwd=cwd, env=env or clean_env(), stdin=child,
                                                        stdout=child, pass_fds=(child_status.fileno(),) if status else (),
                                                        umask=processes.agent_umask)
        if child_status:
            child_status.close()
        reader, writer = await asyncio.open_connection(sock=parent, limit=64 * 1024 * 1024)
        server = Server(proc, reader, writer, status)
        try:
            await server.call("initialize", {"clientInfo": {"name": "aresx", "version": "1"},
                                             "capabilities": {"optOutNotificationMethods": DELTAS,
                                                              "experimentalApi": experimental}})
            await server.write({"method": "initialized"})
            yield server
        finally:
            server.disconnect("Codex connection closed")
            tasks = [t for t in (server.reader, server.child_exit) if t]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.wait_for(asyncio.shield(server.exited), 1)
            except asyncio.TimeoutError:
                if proc.returncode is None:
                    if status:
                        proc.terminate()  # the standalone subreaper must finish adoption
                    else:
                        proc.kill()
                await asyncio.wait_for(asyncio.shield(server.exited), 3)
    finally:
        parent.close()
        if status:
            status.close()
            child_status.close()


def merge(base, overrides):
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = value


async def profile_config(name, config):
    if not name:
        return {}
    file = home() / (name + ".config.toml")
    if not file.is_file():
        raise JobError(f"No Codex profile named {name}")
    # 0.172 rejects app-server -p. Let Codex itself parse the profile and TOML
    # overrides, including on Python 3.9, which has no tomllib.
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copyfile(file, Path(tmp) / "config.toml")
        async with connect(tmp, config, dict(clean_env(), CODEX_HOME=tmp)) as server:
            layers = (await server.call("config/read", {"includeLayers": True}))["layers"]
    result = {}
    for layer in reversed(layers):
        if layer["name"]["type"] in ("user", "sessionFlags"):
            merge(result, layer["config"])
    if result.get("approval_policy", "never") != "never":
        raise JobError("Jobs support only approval policy never")
    return result
