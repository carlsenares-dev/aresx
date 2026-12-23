"""The Codex side of a job: Codex app-server JSON-RPC (protocol.py) behind the worker's session interface."""
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

from . import ask, processes, protocol
from .processes import JobError
from .worker import Reopen, Retry, TurnEnded

NAME = "Codex"
DEFAULT_MODEL = "gpt-6.2-sol"
LIVE_MODEL = "gpt-6-luna"
# Codex's token counters for the job's generic fields.
FIELDS = {"input": "inputTokens", "cached": "cachedInputTokens",
          "output": "outputTokens", "reasoning": "reasoningOutputTokens"}


def environment():
    env = processes.clean_env()
    env["CODEX_BIN"] = protocol.binary()
    if env.get("CODEX_HOME"):
        # Codex would look a relative one up in the job's folder, where the repository can supply it.
        env["CODEX_HOME"] = home()
    return env


def check_options(model, effort):
    """Codex itself validates models and efforts when the turn starts."""


PROFILE = "profile:"  # a job's sandbox when -c default_permissions=NAME selects a Codex permission profile
REVIEW_PROFILE = "aresx-review"
REVIEW_OUTPUT_HEAD = 48 * 1024
REVIEW_OUTPUT_TAIL = 8 * 1024
# Codex gives an MCP server 10 seconds to start, too few on a busy machine for a run that can't do without it.
ASK_START_TIMEOUT = 60


def profile_name(config):
    """The permission profile that a job's -c default_permissions=NAME overrides select, or None."""
    name = None
    for pair in config:
        key, sep, value = pair.partition("=")
        if sep and key.strip().strip('"\'') == "default_permissions":
            name = value.strip().strip('"\'')
    return name


def legacy(mode):
    """Whether the turn runs under one of Codex's -s modes rather than the job's permission profile."""
    return not mode.startswith(PROFILE)


def sandbox_policy(mode, extra, effective, configured=None):
    """The turn's -s mode as a sandbox policy. Codex reports the policy of the mode the thread was opened with,
    including the configuration's sandbox_workspace_write settings; another mode is built from those settings
    (`configured`), so they are not lost."""
    kind = {"read-only": "readOnly", "workspace-write": "workspaceWrite",
            "danger-full-access": "dangerFullAccess"}[mode]
    if effective.get("type") == kind:
        policy = dict(effective)
    else:
        policy = {"type": kind}
        if kind == "workspaceWrite":
            table = configured or {}
            policy.update(writableRoots=list(table.get("writable_roots") or []),
                          networkAccess=bool(table.get("network_access", False)),
                          excludeTmpdirEnvVar=bool(table.get("exclude_tmpdir_env_var", False)),
                          excludeSlashTmp=bool(table.get("exclude_slash_tmp", False)))
    if kind == "workspaceWrite":
        policy["writableRoots"] = list(dict.fromkeys(policy.get("writableRoots", []) + extra))
    return policy


def toml_string(text):
    """A TOML basic string. json.dumps alone escapes characters outside the Basic Multilingual Plane as surrogate
    pairs, which TOML refuses, and leaves DEL, which TOML wants escaped."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def ask_config(server):
    """The -c overrides that give a job the server of its `ask` tool."""
    if not server:
        return []
    values = {"command": toml_string(server["command"]), "args": f"[{', '.join(map(toml_string, server['args']))}]",
              "required": "true",  # without the tool the run fails, rather than going on and never asking
              "startup_timeout_sec": ASK_START_TIMEOUT, "tool_timeout_sec": server["timeout"],
              # The approval policy is never, under which Codex otherwise refuses the call.
              "default_tools_approval_mode": '"approve"'}
    return [f"mcp_servers.{ask.NAME}.{key}={value}" for key, value in values.items()]


def history(turns):
    """Codex thread turns as the worker's history entries."""
    result = []
    for turn in turns:
        items = turn.get("items", [])
        finals = [item["text"] for item in items
                  if item.get("type") == "agentMessage" and item.get("phase") in (None, "final_answer")]
        status = turn.get("status")
        result.append(dict(
            id=turn["id"], status="active" if status == "inProgress" else status,
            clients=[item["clientId"] for item in items if item.get("type") == "userMessage" and item.get("clientId")],
            started=turn.get("startedAt"), ended=turn.get("completedAt"), duration_ms=turn.get("durationMs"),
            error=(turn.get("error") or {}).get("message"), report=finals[-1] if finals else None))
    return result


class Session:
    def __init__(self, path=None):
        self.path = path  # the job's folder
        self.rpc = None
        self.thread = None
        self.models = []
        self.effective = {}
        self.default_effort = None
        self.session_file = None
        self.config = {}
        self.mode = None  # the sandbox the thread was opened with

    @property
    def events(self):
        return self.rpc.events

    @asynccontextmanager
    async def connect(self, job):
        # Both need the ask server: the profile's settings go to the thread as a whole, and an mcp_servers table of its
        # own would replace the one Codex starts with.
        overrides = [*job["config"], *ask_config(ask.server(job, self.path))]
        self.config = await protocol.profile_config(job["profile"], overrides)
        # The reply field that names the active permission profile is part of Codex's experimental API.
        experimental = profile_name(job["config"]) is not None
        async with protocol.connect(job["worktree"], overrides, experimental=experimental) as rpc:
            self.rpc = rpc
            yield self

    async def open(self, job, opts):
        rpc = self.rpc
        self.models = await rpc.models(self.config.get("model_provider"))
        self.check_model(opts["model"])
        # No cwd for a new thread: it opens in the app-server's folder, which is the job's. Codex takes a cwd together
        # with a sandbox that may write there as the user trusting the project: it saves that in the user's
        # configuration and starts what the repository's .codex folder configures, outside the sandbox.
        params = dict(model=opts["model"], approvalPolicy="never", config=self.config)
        if legacy(opts["sandbox"]):
            params["sandbox"] = opts["sandbox"]  # given, it replaces the permission profile
        method = "thread/start"
        if job["thread_id"]:
            method = "thread/resume"
            params["cwd"] = job["worktree"]
            unknown = (any(m.get("ack_pending") for m in job["messages"])
                       or any(t.get("history_pending") for t in job["turns"]))
            params.update(threadId=job["thread_id"], excludeTurns=not unknown)
        ignored = await self.ignored_folders(job)
        result = await rpc.call(method, params, protocol.THREAD_TIMEOUT)
        if result.get("approvalPolicy") != "never":
            raise JobError("Codex did not grant approval policy never")
        if not legacy(opts["sandbox"]):
            # An ignored or replaced profile would leave the job able to read the whole disk.
            profile = opts["sandbox"][len(PROFILE):]
            active = (result.get("activePermissionProfile") or {}).get("id")
            if active != profile:
                raise JobError(f"Codex did not activate the permission profile {profile} (active: {active or 'none'})")
        self.thread = result["thread"]["id"]
        self.mode = opts["sandbox"]
        self.effective = result["sandbox"]
        self.default_effort = result.get("reasoningEffort")
        self.session_file = result["thread"].get("path")
        return {"thread": self.thread, "history": history(result["thread"].get("turns", [])),
                "ignored_folders": ignored}

    async def ignored_folders(self, job):
        """The repository's .codex folders whose configuration, hooks and rules Codex leaves out because the user has
        not trusted the project, each with Codex's own words on how to change that."""
        if self.config.get("projects"):
            return []  # the profile decides on trust itself, which this reply doesn't know
        try:
            layers = (await self.rpc.call("config/read", {"includeLayers": True, "cwd": job["worktree"]})).get("layers")
        except protocol.Rejected:
            return []  # opening the thread reports a configuration that Codex can't read
        return [{"folder": layer["name"]["dotCodexFolder"], "reason": layer["disabledReason"]} for layer in layers or []
                if layer["name"]["type"] == "project" and layer.get("disabledReason")]

    def remember(self, record, opts):
        if opts["sandbox"] == record["defaults"]["sandbox"]:
            record["default_policy"] = self.effective
        if opts["model"] == record["defaults"]["model"] and not record.get("default_effort"):
            record["default_effort"] = self.default_effort
        record["session_file"] = self.session_file or record["session_file"]

    def check_model(self, model):
        if model not in self.models:
            raise JobError(f"Unknown model {model}. Available models: {', '.join(self.models)}")

    def effort(self, job, opts):
        effort = self.default_effort
        if opts["model"] == job["defaults"]["model"]:
            effort = job.get("default_effort") or effort
        return opts["effort"] or effort

    def held(self):
        return ()  # Codex answers with the turn that took a message

    def waiting(self):
        return None  # a turn that has ended is all of it

    def settle(self):
        return []  # thread history tells the next run what this one missed

    async def start(self, job, text, opts, client_id, dispatched):
        if not legacy(opts["sandbox"]) and opts["sandbox"] != self.mode:
            # A profile turn sends no sandbox policy, so it would keep the -s mode this thread was opened with (a
            # continue -s that Codex then refused). Only a thread opened under the profile runs it confined.
            raise Reopen(f"The thread is open in {self.mode}, not {opts['sandbox']}")
        params = dict(threadId=self.thread, input=[{"type": "text", "text": text}],
                      approvalPolicy="never", model=opts["model"], clientUserMessageId=client_id)
        if legacy(opts["sandbox"]):  # a sandbox policy would replace the thread's permission profile
            policy = self.effective
            if opts["sandbox"] == job["defaults"]["sandbox"]:
                policy = job.get("default_policy", policy)
            configured = None
            if opts["sandbox"] == "workspace-write" and policy.get("type") != "workspaceWrite":
                configured = (await self.rpc.call("config/read", {"includeLayers": False, "cwd": job["worktree"]})
                              ).get("config", {}).get("sandbox_workspace_write")
            params["sandboxPolicy"] = sandbox_policy(opts["sandbox"], job["add_dirs"], policy, configured)
        if opts["effort"]:
            params["effort"] = opts["effort"]
        dispatched()
        result = await self.rpc.call("turn/start", params, protocol.START_TIMEOUT)
        return result["turn"]["id"]

    async def steer(self, turn_id, text, client_id, dispatched):
        dispatched()
        try:
            await self.rpc.call("turn/steer", {"threadId": self.thread, "expectedTurnId": turn_id,
                                               "input": [{"type": "text", "text": text}],
                                               "clientUserMessageId": client_id}, 3)
        except protocol.Rejected as exc:
            reason = str(exc).lower()
            if "no active turn to steer" in reason or "expected active turn id" in reason:
                raise TurnEnded(str(exc)) from None
            raise
        return turn_id

    async def interrupt(self, turn_id, timeout):
        try:
            await self.rpc.call("turn/interrupt", {"threadId": self.thread, "turnId": turn_id}, timeout)
        except JobError as exc:
            # 0.172 can return the turn id (and accept a steer) before its
            # execution task is interruptible. Only retry for this same id.
            if "no active turn to interrupt" in str(exc).lower():
                raise Retry(str(exc)) from None
            raise

    def translate(self, notice):
        method, p = notice["method"], notice["params"]
        if method == "closed":
            return [{"type": "closed", "error": p["error"]}]
        if p.get("threadId", self.thread) != self.thread:
            return []
        if method == "account/rateLimits/updated":
            return [{"type": "rate_limits", "rate_limits": p["rateLimits"]}]
        turn = p.get("turnId", (p.get("turn") or {}).get("id"))
        if method == "thread/tokenUsage/updated":
            total = {k: p["tokenUsage"]["total"].get(field, 0) for k, field in FIELDS.items()}
            return [{"type": "usage", "turn": turn, "total": total}]
        if method == "item/completed":
            item = p["item"]
            kind = item["type"]
            if kind == "agentMessage":
                events = [{"type": "agent", "turn": turn, "text": item["text"]}]
                if item.get("phase") in (None, "final_answer"):
                    events.append({"type": "report", "turn": turn, "text": item["text"]})
                return events
            if kind == "commandExecution":
                code, status = item.get("exitCode"), item.get("status")
                event = {"type": "command", "turn": turn, "command": item["command"], "exit_code": code}
                if self.mode == PROFILE + REVIEW_PROFILE:
                    output = item.get("aggregatedOutput") or ""
                    if len(output) > REVIEW_OUTPUT_HEAD + REVIEW_OUTPUT_TAIL:
                        # Keep the slices separate so a match cannot span the omitted output.
                        output = [output[:REVIEW_OUTPUT_HEAD], output[-REVIEW_OUTPUT_TAIL:]]
                    event.update(status=status, output=output)
                return [event]
            if kind == "fileChange":
                return [{"type": "files", "turn": turn, "paths": [change["path"] for change in item["changes"]]}]
            return []
        if method == "error":
            return [{"type": "error", "turn": turn, "error": p["error"]["message"]}]
        if method == "turn/completed":
            result = p["turn"]
            return [{"type": "completed", "turn": turn, "status": result["status"],
                     "error": (result.get("error") or {}).get("message")}]
        return []


def binary():
    return protocol.binary()


def home():
    """The Codex home a job started now runs with: CODEX_HOME, else ~/.codex."""
    return str(protocol.home())


def resume_command(job):
    """How to open a job's thread in Codex itself: in the job's folder, with the Codex home that holds the thread.

    The thread's rollout lies under <Codex home>/sessions/, which also covers jobs recorded before agent_home."""
    home = job.get("agent_home")
    parts = Path(job.get("session_file") or "").parts
    if "sessions" in parts:
        home = str(Path(*parts[:len(parts) - 1 - parts[::-1].index("sessions")]))
    return {"argv": [binary(), "resume", job["thread_id"]], "cwd": job["worktree"],
            "env": {"CODEX_HOME": home} if home else {}}


def model_from_env():
    return os.environ.get("CODEX_JOB_MODEL") or DEFAULT_MODEL
