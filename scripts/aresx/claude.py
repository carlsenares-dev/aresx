"""The Claude side of a job: headless `claude -p` speaking stream-json, behind the worker's session interface.

One Claude Code process serves a run. Each message goes to its standard input as a stream-json user message whose
uuid is the message's client id, and Claude acknowledges it with a command_lifecycle event (`queued`). What happens to
it then is Claude's decision, and this side only follows what Claude reports (seen with Claude Code 2.1.354, recorded
in tests/claude-traces.json by tests/record-claude-traces.py):

- `started` is the moment Claude takes a message. While a turn runs, that is its next tool result, and the message
  joins the turn. Otherwise it begins a turn; several messages held back start together, as one turn.
- `cancelled` before `started` means Claude dropped the message (an interrupt). After `started` it, like `completed`,
  only says how the message's turn went, and may come before that turn's result.
- `result` ends a turn and nothing else. Its user_message_uuids list the turn's messages, also after an error or an
  interrupt; its usage is the turn's token use and its `result` the report. A result without them, with an `origin`,
  is from a turn Claude started by itself, for example because a background task finished.

So a message is held from the moment it is sent until Claude says started or cancelled, or its process ends.

Commands, subagents and watches that Claude runs in the background outlive the turn that started them (also a command
that Claude Code moved there at its timeout), and end with the process. What it prints about them, in this order:

- `background_tasks_changed` names every task that runs, at each change. The first one with a new task comes before the
  tool result of the call that started it, so before that turn's result. (Documented for 2.1.203 and later. A version
  that prints none is not waited for.)
- `task_notification` says that a task ended, right before the `background_tasks_changed` without it. (A command that
  took a few seconds in the foreground gets one too. No `background_tasks_changed` named it, and nothing follows.)
- Then Claude takes the notification in, in one of two ways. At the next tool result of a running turn, ours or its
  own, it joins that turn: nothing more is printed about it, and no other turn follows (an interrupted turn swallows it
  too). Otherwise Claude begins a turn of its own once it is free, also after a turn that was writing its last answer.
  That turn's result has the origin task-notification and the task's run id. Two that waited together get a result
  each, the first of them empty.

So between our turns Claude is done when no task runs, no notification waits, and no turn of its own runs. What a
subagent does in the meantime, its messages and tool results, is printed with a parent_tool_use_id. A command prints
nothing until it ends.
"""
import asyncio
from collections import deque
from contextlib import asynccontextmanager, suppress
import json
import os
from pathlib import Path
import re
import shutil
import sys
import uuid

from . import ask, processes, store
from .processes import Disconnected, JobError, Rejected
from .worker import Retry, TurnEnded, Waiting

NAME = "Claude"
DEFAULT_MODEL = "opus"
LIVE_MODEL = "haiku"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The user's login and Claude configuration pass through untouched; the calling session's identity does not.
KEEP = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY")
START_TIMEOUT = 60  # a cold start loads a large binary, settings and the session
STEER_TIMEOUT = 10
# How long Claude may be silent while it holds a message and no turn runs, before it counts as stuck. Before its first
# turn it waits for MCP servers (30 s for one that doesn't answer, more if the user allows more).
IDLE_TIMEOUT = 60
FIRST_TURN_TIMEOUT = 180
# How long an idle Claude may take to begin its turn for a background task that ended. It begins at once, but a task
# that ended between a turn's last tool result and the request after it went into that turn unseen, and gets no other.
NOTICE_TIMEOUT = 10
# After Claude exits, how long its output may still arrive. A descendant that inherited the pipe can hold it open.
READ_GRACE = 2
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,99}")
# Characters Claude Code reads as patterns in a permission rule's path.
RULE_CHARACTERS = re.compile(r"[*?\[\]{}()\\]")
# How many folders of each job folder the search for nested repositories' .git files looks at, shallowest first. A
# bigger tree is searched only that far; the README names the limit.
GIT_SCAN_LIMIT = 20000


def binary(env=None):
    """Claude Code's binary: CLAUDE_BIN (with ~ expanded) or `claude`, looked up on the environment's PATH."""
    env = os.environ if env is None else env
    exe = os.path.expanduser(env.get("CLAUDE_BIN") or "claude")
    path = shutil.which(exe, path=env.get("PATH"))
    if not path:
        raise JobError(f"Cannot find Claude Code binary: {exe}")
    return os.path.abspath(path)


def environment():
    env = processes.clean_env(KEEP)
    env["CLAUDE_BIN"] = binary()
    return env


def home():
    """The Claude configuration folder a job started now runs with, when CLAUDE_CONFIG_DIR names one."""
    return os.environ.get("CLAUDE_CONFIG_DIR")


def resume_command(job):
    """How to open a job's session in Claude Code itself: in the job's folder, with its configuration folder."""
    return {"argv": [binary(), "--resume", job["thread_id"]], "cwd": job["worktree"],
            "env": {"CLAUDE_CONFIG_DIR": job["agent_home"]} if job.get("agent_home") else {}}


def switched_on(env, name):
    """Whether Claude Code reads this flag as on (checked with 2.1.348: 0, false, no, off and other words are off)."""
    return env.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def login_names(env):
    """Variables Claude Code itself may need to sign in: its own settings, and a cloud provider's when one is on."""
    names = {k for k in env if k.startswith("ANTHROPIC_")} | {"CLAUDE_CODE_OAUTH_TOKEN"}
    if switched_on(env, "CLAUDE_CODE_USE_BEDROCK"):
        names |= {k for k in env if k.startswith("AWS_")}
    if switched_on(env, "CLAUDE_CODE_USE_VERTEX"):
        names |= {k for k in env if k.startswith(("GOOGLE_", "CLOUDSDK_"))}
    return names


def process_environment(sandbox):
    """The Claude process's environment. In the sandboxed modes it carries no other credentials (the same list
    review agents run without) and git reads no user configuration, whose files the sandbox hides.

    Claude Code's own login variables do reach the commands it runs. CLAUDE_CODE_SUBPROCESS_ENV_SCRUB would keep them
    out, but (2.1.348) it also removes GIT_CONFIG_GLOBAL, so git fails on the hidden user configuration, and it forces
    a permission mode that refuses ordinary commands such as `mkdir x && cd x && ...`."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_BIN"}
    if sandbox != "danger-full-access":
        env = processes.without_credentials(env, keep=login_names(env))
        env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


def check_options(model, effort):
    if model is not None and not MODEL.fullmatch(model):
        raise JobError(f"Invalid Claude model name: {model}")
    if effort is not None and effort not in EFFORTS:
        raise JobError(f"Claude effort must be one of: {', '.join(EFFORTS)}")


def git_paths(folder):
    """The folder's .git and, when that is a file naming the git folder (a linked worktree, a submodule, a repository
    made with --separate-git-dir), that git folder and the repository's common one."""
    dot = folder / ".git"
    paths = [dot]
    try:
        # Read as git does: the prefix `gitdir: ` and then the path, without its line ends only (a name may end in a
        # space). The same for commondir.
        text = dot.read_text(encoding="utf-8", errors="replace").rstrip("\r\n") if dot.is_file() else ""
        if text.startswith("gitdir: ") and len(text) > len("gitdir: "):
            gitdir = (folder / text[len("gitdir: "):]).resolve()
            paths.append(gitdir)
            common = gitdir / "commondir"
            if common.is_file():
                paths.append((gitdir / common.read_text(encoding="utf-8", errors="replace").rstrip("\r\n")).resolve())
    except OSError:
        pass  # an unreadable .git file names no folder; the .git rules still cover the file itself
    return [str(p) for p in dict.fromkeys(paths)]


def nested_repositories(folder):
    """The folders below `folder` whose .git is a file, searched breadth first through at most GIT_SCAN_LIMIT folders.
    Symbolic links and .git folders are not entered: the **/.git rules cover everything inside a .git folder. The name
    .git is matched in any case, as on macOS volumes, where git also reads a .GIT file."""
    found, queue, home_library = [], deque([folder]), os.path.join(Path.home(), "Library")
    for _ in range(GIT_SCAN_LIMIT):
        if not queue:
            break
        current = queue.popleft()
        try:
            with os.scandir(current) as listing:
                entries = sorted(listing, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.name.lower() == ".git":
                    if current != folder and entry.is_file(follow_symlinks=False):
                        found.append(Path(current))
                # macOS asks the user before anyone reads other apps' data there.
                elif entry.is_dir(follow_symlinks=False) and entry.path != home_library:
                    queue.append(entry.path)
            except OSError:
                continue
    return found


def inside_git_folder(path, folders):
    """Whether the path lies in a .git folder of a job folder, which the .git rules cover."""
    for folder in folders:
        with suppress(ValueError):
            if ".git" in Path(path).relative_to(folder).parts:
                return True
    return False


def git_config_files():
    """The user's global git configuration, which can hold credentials (URL tokens, credential helpers)."""
    home = Path.home()
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    return [str(home / ".gitconfig"), str(config / "git")]


def settings(mode, folders):
    """Per-job Claude Code settings for read-only and workspace-write.

    The file tools may read only inside the working directories (the job folder and each --add-dir) and, in
    workspace-write, edit only there; a bare Read or Edit allowance would reach outside, so the allow rules are
    path-scoped and everything else is refused (dontAsk). The Bash sandbox, which does not cover the
    file tools, writes only there (workspace-write) and keeps shell commands off the network. It limits reads less
    than the file tools: on macOS, blockReadsOutsideWorkingDirectories hides the home folder and the other user folders
    from shell commands, apart from the working directories, but the rest of the disk (/etc, /usr, temp folders)
    stays readable; it has no read allowlist. denyRead adds the user's git configuration files, wherever
    XDG_CONFIG_HOME puts them (the job's git runs without them). No .git folder at any depth may be written, so
    hooks or config planted there cannot run outside the sandbox later. Nor may the git folder that a .git file names,
    at the roots and in nested repositories (submodules, --separate-git-dir) within GIT_SCAN_LIMIT folders.
    """
    for folder in folders:
        if RULE_CHARACTERS.search(folder):
            raise JobError(f"Claude jobs in {mode} need folder paths without * ? [ ] {{ }} ( ) or \\: {folder}")
    git = [p for folder in folders for p in git_paths(Path(folder))]
    for folder in folders:
        for repo in nested_repositories(folder):
            # A nested repository's .git file falls under the **/.git rules; the git folder it names may not.
            for path in git_paths(repo)[1:]:
                if path not in git and not inside_git_folder(path, folders):
                    git.append(path)
    for path in git:  # the job folders' own git folders too: a linked worktree's main repository may lie anywhere
        if RULE_CHARACTERS.search(path):
            raise JobError(f"Claude jobs in {mode} need git folder paths without * ? [ ] {{ }} ( ) or \\: {path}")
    for path in git_config_files():
        if RULE_CHARACTERS.search(path):
            raise JobError(f"Claude jobs in {mode} need a git configuration path without * ? [ ] {{ }} ( ) or \\: "
                           f"{path} (from your home folder or XDG_CONFIG_HOME)")
    nested = [f"{folder}/**/.git" for folder in folders]
    deny = ["WebFetch", "WebSearch"]
    for path in git + nested:
        deny += [f"Edit(/{path})", f"Edit(/{path}/**)"]
    if mode == "read-only":
        deny += ["Edit", "Write", "NotebookEdit"]
    permissions = {"defaultMode": "dontAsk", "blockReadsOutsideWorkingDirectories": True,
                   "blockWritesOutsideWorkingDirectories": True, "deny": deny}
    if mode == "workspace-write":
        permissions["allow"] = [f"Edit(/{folder}/**)" for folder in folders]
    sandbox = {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
               "autoAllowBashIfSandboxed": True, "network": {"allowedDomains": []},
               "filesystem": {"denyWrite": (list(folders) if mode == "read-only" else []) + git + nested,
                              "denyRead": git_config_files()}}
    return {"permissions": permissions, "sandbox": sandbox}


def command(exe, job, opts, session, resume, server=None):
    """`server` is the one that gives the job its `ask` tool (ask.server), or None."""
    folders = [job["worktree"], *job["add_dirs"]]
    cmd = [exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--model", opts["model"], "--name", f"claude-job {job['label']}",
           "--resume" if resume else "--session-id", session]
    if opts["effort"]:
        cmd += ["--effort", opts["effort"]]
    for folder in job["add_dirs"]:
        cmd += ["--add-dir", folder]
    if opts["sandbox"] == "danger-full-access":
        cmd += ["--dangerously-skip-permissions"]
    else:
        config = settings(opts["sandbox"], folders)
        if server:
            config["permissions"].setdefault("allow", []).append(f"mcp__{ask.NAME}__{ask.TOOL}")
        # No settings files, hooks or MCP servers from the user or the repository: the mode alone decides.
        cmd += ["--permission-mode", permission_mode(opts["sandbox"]), "--permission-prompts", "none",
                "--setting-sources", "", "--strict-mcp-config",
                "--settings", json.dumps(config)]
    if server:
        # alwaysLoad: the tool is there from the first turn, without a search for it. The timeout, in milliseconds,
        # replaces the user's own and Claude Code's 30 minutes.
        cmd += ["--mcp-config", json.dumps({"mcpServers": {ask.NAME: {
            "command": server["command"], "args": server["args"], "alwaysLoad": True,
            "timeout": server["timeout"] * 1000}}})]
    return cmd


def permission_mode(sandbox):
    return "bypassPermissions" if sandbox == "danger-full-access" else "dontAsk"


async def exited(proc, timeout):
    """Whether the process has exited within the timeout. Unlike proc.wait(), which also waits until every pipe to
    the process is closed, this does not wait on a descendant that still holds one."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while proc.returncode is None:
        if loop.time() >= end:
            return False
        await asyncio.sleep(.05)
    return True


def usage_tokens(usage):
    return {"input": sum(int(usage.get(k) or 0) for k in
                         ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
            "cached": int(usage.get("cache_read_input_tokens") or 0),
            "output": int(usage.get("output_tokens") or 0),
            "reasoning": int((usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0)}


def tool_results(event):
    """The tool results in a user event. A message's own text is a string or other blocks."""
    content = (event.get("message") or {}).get("content")
    return [b for b in content if b.get("type") == "tool_result"] if isinstance(content, list) else []


def task_name(task):
    """A background task's description on one line, or its id."""
    return " ".join(str(task.get("description") or "").split())[:200] or str(task.get("task_id"))


class Process:
    """One Claude Code process and what its output has shown so far. Kept by the reader as lines arrive, so it can be
    ahead of what the worker has translated."""

    def __init__(self, proc):
        self.proc = proc
        self.started = set()  # messages Claude said it started on
        self.working = False  # a turn runs, ours or one of Claude's own
        self.ran = False  # a turn ran before
        self.tasks = {}  # the background tasks that run: id -> name
        self.ended = {}  # the ended ones that Claude has not reported on yet: id -> name
        self.notices = {}  # those of them that no turn has taken in yet: id -> run id
        self.heard = self.changed = asyncio.get_running_loop().time()  # changed: see Waiting.idle
        self.readable = True  # every line so far could be read
        self.complete = False  # Claude exited by itself and all its output was read

    def observe(self, event):
        kind, state, subtype = event.get("type"), event.get("state"), event.get("subtype")
        if kind == "command_lifecycle" and state == "started":
            self.started.add(event.get("command_uuid"))
            self.working = True
        elif kind == "system" and subtype == "init":
            self.working = True  # each turn begins with one, Claude's own turns included
        elif kind == "system" and subtype == "background_tasks_changed":
            # Ambient tasks are Claude Code's own (a file watcher, say), not work for the job.
            tasks = {t.get("task_id"): task_name(t) for t in event.get("tasks") or [] if not t.get("ambient")}
            if tasks.keys() != self.tasks.keys():
                self.changed = asyncio.get_running_loop().time()
            self.tasks = tasks
        elif kind == "system" and subtype == "task_notification" and event.get("task_id") in self.tasks:
            task = event["task_id"]
            self.ended[task], self.notices[task] = self.tasks[task], event.get("run_id")
        elif event.get("parent_tool_use_id"):
            self.changed = asyncio.get_running_loop().time()  # a subagent is at work
        elif kind == "user" and tool_results(event):
            self.notices.clear()  # they go to Claude with this result
        elif kind == "result":
            self.working, self.ran = False, True
            self.changed = asyncio.get_running_loop().time()
            origin = event.get("origin")
            if isinstance(origin, dict) and origin.get("kind") == "task-notification":
                # Not there: an event of a running watch, or a task that an earlier process left unfinished.
                task = next((t for t, run in self.notices.items() if run == origin.get("runId")), None)
                self.notices.pop(task, None)
            # The turn has said what it had to say about the ones it took in.
            self.ended = {t: name for t, name in self.ended.items() if t in self.notices}

    def idle(self):
        """See Waiting.idle."""
        return 0 if self.working else asyncio.get_running_loop().time() - self.changed

    def unfinished(self):
        """The names of the background tasks that run, and of the ended ones that Claude has not reported on yet. When
        an idle Claude begins no turn for these, it usually took them in unseen: see NOTICE_TIMEOUT."""
        return list({**self.tasks, **(self.ended if self.idle() < NOTICE_TIMEOUT else {})}.values())

    def waiting(self):
        """What Claude still does by itself between our turns, or None."""
        names = self.unfinished()
        if self.working:  # also for something else, such as an event of a watch that is over: that has no name here
            return Waiting("Claude is on a turn of its own", names or ["a turn of Claude's own"], 0)
        if self.tasks:
            return Waiting(f"Still running in the background: {'; '.join(self.tasks.values())}", names, self.idle())
        if names:
            return Waiting("Claude has yet to take in finished background work", names, self.idle())
        return None


class Session:
    def __init__(self, path=None):
        self.path = path  # the job's folder
        self.events = asyncio.Queue()
        self.exe = None
        self.process = None
        self.tasks = []
        self.generation = 0
        self.running = None  # (model, effort, sandbox) of the live process
        self.expects_ask = False  # the process was started with the ask server, and its first init is still to come
        self.thread = None
        self.created = False  # whether Claude has stored this session, so --resume finds it
        self.acks = {}
        self.controls = {}
        self.messages = {}  # client id -> "sent", "held" (acknowledged) or "started", until its turn ended
        self.turn = None  # the open turn: the id of its first message
        self.finished = set()  # messages whose turn's result came
        self.unclaimed = []  # output of a turn Claude runs by itself, which a message may still join
        self.tools = {}
        self.total = None
        self.errors = deque(maxlen=20)

    @asynccontextmanager
    async def connect(self, job):
        self.exe = binary()
        self.total = dict(job["token_total"])
        try:
            yield self
        finally:
            await self.stop_process()

    async def open(self, job, opts):
        self.check_model(opts["model"])
        self.thread = job["thread_id"] or str(uuid.uuid4())
        self.created = any(m.get("thread_id") == self.thread and m.get("dispatched_at") for m in job["messages"])
        return {"thread": self.thread, "history": []}

    def remember(self, record, opts):
        pass

    def check_model(self, model):
        check_options(model, None)

    def effort(self, job, opts):
        return opts["effort"]

    def held(self):
        return [m for m, state in self.messages.items() if state != "started"]

    def waiting(self):
        return self.process.waiting() if self.process else None

    async def spawn(self, job, opts):
        await self.stop_process()
        env = process_environment(opts["sandbox"])
        server = ask.server(job, self.path)
        proc = await asyncio.create_subprocess_exec(
            *command(self.exe, job, opts, self.thread, self.created, server), cwd=job["worktree"], env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024, umask=processes.agent_umask)
        self.process = Process(proc)
        self.unclaimed = []  # an earlier process's own turn ended with it
        self.running = (opts["model"], opts["effort"], opts["sandbox"])
        self.expects_ask = server is not None
        self.errors.clear()
        self.tasks = [asyncio.create_task(self.read(self.process, self.generation)),
                      asyncio.create_task(self.read_errors(proc))]

    async def stop_process(self):
        process, self.process = self.process, None
        if process is None:
            return
        if process.proc.returncode is not None:  # it ended by itself: let its output and exit be read first
            await asyncio.wait(self.tasks, timeout=READ_GRACE + 1)
        self.absorb()
        self.generation += 1  # an exit from here on is intended
        proc = process.proc
        if self.held():
            # At the end of its input Claude would still run the messages it holds.
            with suppress(ProcessLookupError):
                proc.kill()
        with suppress(OSError, RuntimeError):
            proc.stdin.close()
        if not await exited(proc, 3):
            with suppress(ProcessLookupError):
                proc.kill()
            await exited(proc, 5)
        # The readers end on their own deadline even when a descendant holds Claude's pipes; this one is a backstop.
        tasks, self.tasks = self.tasks, []
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=READ_GRACE + 6)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self.absorb()

    def absorb(self):
        """Follow the output read so far now, and leave its translated events for the worker."""
        events = []
        while not self.events.empty():
            events += self.translate(self.events.get_nowait())
        if events:
            self.events.put_nowait({"type": "_translated", "events": events})

    def settle(self):
        """After the process ended: the events the worker has not seen, and the messages Claude never started on."""
        self.absorb()
        events = [] if self.events.empty() else self.events.get_nowait()["events"]
        return events + self.unstarted("Claude ended before it started on this message", False)

    def unstarted(self, reason, proven):
        """Give up the messages Claude held when its process ended. With `proven`, its complete output shows that it
        started on none of them. Without, a message it never acknowledged stays the worker's: its delivery is unknown."""
        lost = [m for m in self.held() if proven or self.messages[m] == "held"]
        for message in lost:
            del self.messages[message]
        return [{"type": "dropped", "clients": lost, "state": "failed", "reason": reason,
                 "never_started": proven}] if lost else []

    async def read_errors(self, proc):
        async for line in proc.stderr:
            text = line.decode("utf-8", "replace").rstrip()
            self.errors.append(text)
            print(text, file=sys.stderr, flush=True)

    def stuck(self, process):
        """Claude holds a message, runs no turn and says nothing."""
        limit = IDLE_TIMEOUT if process.ran else FIRST_TURN_TIMEOUT
        return (not process.working and "held" in self.messages.values()
                and asyncio.get_running_loop().time() - process.heard > limit)

    async def read(self, process, generation):
        loop = asyncio.get_running_loop()
        proc = process.proc
        drain_until = None
        ended = stuck = False
        try:
            while True:
                if drain_until is None and proc.returncode is not None:
                    # Claude has exited. What it wrote before is still in the pipe, but a descendant that inherited
                    # the pipe may keep it open for good, so read only for a short while longer.
                    drain_until = loop.time() + READ_GRACE
                wait = .25 if drain_until is None else drain_until - loop.time()
                if wait <= 0:
                    break
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), wait)
                except asyncio.TimeoutError:
                    if not stuck and proc.returncode is None and self.stuck(process):
                        # Kill it rather than close its input: it could still run the message after that.
                        stuck = True
                        with suppress(ProcessLookupError):
                            proc.kill()
                    continue
                if not line:
                    ended = True
                    break
                process.heard = loop.time()
                await self.handle(process, line)
        except (OSError, ValueError, asyncio.LimitOverrunError) as exc:
            self.errors.append(f"Cannot read Claude output: {exc}")
        finally:
            if proc.returncode is None and not (ended and await exited(proc, 1)):
                # Reading stopped early (an oversized line or a read error): Claude would run on unobserved.
                with suppress(ProcessLookupError):
                    proc.kill()
            await exited(proc, 5)
            code = proc.returncode
            # Ended by a signal, its last lines may be missing.
            process.complete = bool(ended and process.readable and code is not None and code >= 0)
            await asyncio.sleep(0)  # let the stderr reader catch up
            detail = next((line for line in reversed(self.errors) if line.strip()), "")
            error = f"Claude exited (status {code})" + (f": {detail}" if detail else "")
            if stuck:
                error = "Claude held a message without starting on it and went silent"
            for pending in (*self.acks.values(), *self.controls.values()):
                if not pending.done():
                    pending.set_exception(Disconnected(error))
            self.events.put_nowait({"type": "_exit", "generation": generation, "error": error,
                                    "complete": process.complete, "unfinished": process.unfinished()})

    async def handle(self, process, line):
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            process.readable = process.readable and not line.strip()
            return
        process.observe(event)
        kind = event.get("type")
        if kind == "command_lifecycle":
            ack = self.acks.get(event.get("command_uuid"))
            if ack and not ack.done():
                ack.set_result(event.get("state"))
        elif kind == "control_response":
            response = event.get("response") or {}
            reply = self.controls.get(response.get("request_id"))
            if reply and not reply.done():
                reply.set_result(response)
            event = {"type": "_cancelled", "clients": (response.get("response") or {}).get("cancelled") or []}
        elif kind == "control_request":
            with suppress(Disconnected):  # Claude is gone or stopping; its exit is reported separately
                await self.write({"type": "control_response", "response": {
                    "subtype": "error", "request_id": event.get("request_id"),
                    "error": "Jobs do not answer requests"}})
            return
        self.events.put_nowait(event)

    async def write(self, packet, timeout=3):
        if self.process is None:
            raise Disconnected("Claude is not running")
        stdin = self.process.proc.stdin
        try:
            stdin.write(json.dumps(packet).encode() + b"\n")
            await asyncio.wait_for(stdin.drain(), timeout)
        except (OSError, RuntimeError, asyncio.TimeoutError) as exc:
            raise Disconnected(f"Cannot write to Claude: {exc or 'timed out'}") from None

    async def send(self, text, client_id, timeout, dispatched):
        """Write a message and wait until Claude acknowledges it. From here on Claude decides when it starts."""
        dispatched()
        ack = self.acks[client_id] = asyncio.get_running_loop().create_future()
        self.messages[client_id] = "sent"
        try:
            await self.write({"type": "user", "message": {"role": "user", "content": text},
                              "parent_tool_use_id": None, "session_id": self.thread, "uuid": client_id}, timeout)
            try:
                await asyncio.wait_for(asyncio.shield(ack), timeout)
            except asyncio.TimeoutError:
                raise Disconnected("Claude did not acknowledge the message") from None
        finally:
            self.acks.pop(client_id, None)
        self.messages[client_id] = "held"

    async def start(self, job, text, opts, client_id, dispatched):
        if self.process is None or self.running != (opts["model"], opts["effort"], opts["sandbox"]):
            await self.spawn(job, opts)
        for attempt in (1, 2):
            try:
                await self.send(text, client_id, START_TIMEOUT, dispatched)
                break
            except Disconnected:
                # The process may have exited before it read the message. Claude stores a session only once a
                # turn began, so the job may not know for sure whether to create it or resume it.
                process = self.process
                if attempt == 2 or not await exited(process.proc, 2):
                    raise
                await asyncio.wait(self.tasks, timeout=READ_GRACE + 2)
                if not process.complete or client_id in process.started:
                    raise
                log = "\n".join(self.errors)
                session = re.escape(self.thread)
                missing = re.search(f"No conversation found with session ID: {session}$", log, re.MULTILINE)
                if not missing and not re.search(f"Session ID {session} is already in use", log):
                    raise
                # This process is settled: it never started on the message, and its exit was expected, not a crash.
                self.generation += 1
                del self.messages[client_id]
                if missing and not self.never_started(job, client_id):
                    await self.stop_process()
                    raise Rejected(f"Claude Code no longer has this job's conversation ({self.thread}), for "
                                   "example after its transcript cleanup, with another CLAUDE_CONFIG_DIR, or because "
                                   "the job was stopped before Claude had saved it. Start a new job to go on.") from None
                self.created = not missing
                await self.spawn(job, opts)
        self.created = True

    def never_started(self, job, client_id):
        """Whether Claude provably started on none of this conversation's earlier messages. Only then may the
        conversation be created anew; a record that doesn't say so counts as started."""
        return all(m.get("never_started") for m in job["messages"]
                   if m.get("thread_id") == self.thread and m.get("dispatched_at") and m.get("client_id") != client_id)

    async def steer(self, turn_id, text, client_id, dispatched):
        if self.process is None or not (self.turn or self.held()):
            raise TurnEnded("No active turn to steer")
        await self.send(text, client_id, STEER_TIMEOUT, dispatched)

    async def interrupt(self, turn_id, timeout):
        """End whatever Claude is doing for the job: the open turn, and the messages it holds (cancel_queued). A held
        message that starts before Claude reads the request is the turn the request then ends."""
        if self.process is None:
            raise Retry("Claude is not running")
        request = "interrupt-" + uuid.uuid4().hex
        reply = self.controls[request] = asyncio.get_running_loop().create_future()
        try:
            await self.write({"type": "control_request", "request_id": request,
                              "request": {"subtype": "interrupt", "cancel_queued": True}}, timeout)
            try:
                response = await asyncio.wait_for(asyncio.shield(reply), timeout)
            except asyncio.TimeoutError:
                raise JobError("Claude did not answer the interrupt") from None
        finally:
            self.controls.pop(request, None)
        if response.get("subtype") != "success":
            raise JobError(f"Claude refused the interrupt: {response.get('error') or response}")

    def translate(self, event):
        kind = event.get("type")
        if kind == "_translated":
            return event["events"]
        if kind == "_exit":
            if event["generation"] != self.generation:
                return []
            return self.unstarted(event["error"], event["complete"]) + [
                {"type": "closed", "error": event["error"], "unfinished": event.get("unfinished", [])}]
        if kind == "_cancelled":
            return self.cancelled(event["clients"])
        if kind == "system" and event.get("subtype") == "init":
            expected = permission_mode(self.running[2])
            if event.get("permissionMode") != expected:
                return [{"type": "closed", "error": f"Claude started in permission mode "
                                                    f"{event.get('permissionMode')}, not {expected}"}]
            # Only the first one, before Claude has worked without the tool. A server that is still starting is
            # `pending`; one that ends later fails the calls to it, which Claude sees.
            expected_ask, self.expects_ask = self.expects_ask, False
            status = next((s.get("status") for s in event.get("mcp_servers") or [] if s.get("name") == ask.NAME), "missing")
            if expected_ask and status in ("missing", "failed"):
                return [{"type": "closed", "error": f"Claude started without the job's ask tool (its server: {status})"}]
            return []
        if kind == "command_lifecycle":
            message, state = event.get("command_uuid"), event.get("state")
            if state == "started":
                return self.started([message])
            return self.cancelled([message]) if state == "cancelled" else []
        if kind == "rate_limit_event":
            return [{"type": "rate_limits", "rate_limits": event.get("rate_limit_info") or {}}]
        if kind == "result":
            return self.result(event)
        turn = self.turn
        if event.get("parent_tool_use_id"):
            return []
        result = []
        if kind == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if block.get("type") == "text" and block.get("text"):
                    result.append({"type": "agent", "turn": turn, "text": block["text"]})
                elif block.get("type") == "tool_use":
                    self.tools[block.get("id")] = block
        elif kind == "user":
            for block in tool_results(event):
                use = self.tools.pop(block.get("tool_use_id"), None)
                if use:
                    result += self.tool_event(turn, use, bool(block.get("is_error")))
        if turn is None:
            self.unclaimed += result  # the turn a message opens while Claude works on its own gets them
            return []
        return result

    def started(self, clients):
        """Claude takes these messages: into the open turn, or the first of them opens one."""
        clients = [m for m in clients if self.messages.get(m) in ("sent", "held")]
        if not clients:
            return []
        self.messages.update(dict.fromkeys(clients, "started"))
        if self.turn:
            return [{"type": "joined", "turn": self.turn, "clients": clients}]
        self.turn = clients[0]
        unclaimed, self.unclaimed = self.unclaimed, []
        return [{"type": "opened", "turn": self.turn, "clients": clients}] + [dict(e, turn=self.turn) for e in unclaimed]

    def cancelled(self, clients):
        """Claude dropped these messages. One it had started on belongs to its turn, whose result follows."""
        clients = [m for m in clients if self.messages.get(m) in ("sent", "held")]
        for message in clients:
            del self.messages[message]
        # Claude says it dropped them unstarted, which its output so far must not contradict.
        proven = self.process is not None and self.process.readable
        return [{"type": "dropped", "clients": clients, "state": "cancelled", "never_started": proven,
                 "reason": "Cancelled by an interrupt before Claude started on it"}] if clients else []

    @staticmethod
    def tool_event(turn, use, failed):
        name, args = use.get("name"), use.get("input") or {}
        if name == "Bash":
            return [{"type": "command", "turn": turn, "command": args.get("command"), "failed": failed}]
        path = args.get("file_path") or args.get("notebook_path")
        if name in ("Edit", "Write", "NotebookEdit", "MultiEdit") and path and not failed:
            return [{"type": "files", "turn": turn, "paths": [path]}]
        return []

    def result(self, event):
        """The end of a turn. Its tokens count towards the job once, whoever's turn it was."""
        taken = event.get("user_message_uuids") or []
        if taken and self.finished.issuperset(taken):
            return []  # the result of a turn that has ended already: its tokens and report are in
        usage = event.get("usage")
        tokens = None
        if isinstance(usage, dict) and usage.get("output_tokens") is not None:
            tokens = usage_tokens(usage)
            self.total = {k: self.total[k] + tokens[k] for k in store.FIELDS}
        text = event.get("result")
        failed = event.get("subtype") != "success" or bool(event.get("is_error"))
        if not failed:
            status, error = "completed", None
        elif str(event.get("terminal_reason") or "").startswith("aborted"):
            status, error = "interrupted", None
        else:
            status = "failed"
            error = ("; ".join(map(str, event.get("errors") or [])) or text
                     or str(event.get("terminal_reason") or event.get("subtype") or "Claude failed"))

        events = self.started(taken)  # a message its result lists was started on, whatever was said before
        self.unclaimed = []  # Claude's turn is over
        self.tools.clear()
        mine, begun = [m for m in taken if m in self.messages], self.turn
        if mine and self.turn not in mine:
            # The open turn began with a message of a later one, and goes on below: this result is another turn's.
            self.turn = mine[0]
            events.append({"type": "opened", "turn": self.turn, "clients": mine})
        # An error that names neither its messages nor another origin ends the open turn: turns run one at a time.
        if self.turn is None or not (mine or (failed and not taken and not event.get("origin"))):
            if failed or text or (tokens and any(tokens.values())):
                events.append({"type": "own_turn", "total": dict(self.total), "status": status, "text": text or error,
                               "tokens": tokens or store.tokens()})
            return events
        turn, self.turn = self.turn, None
        self.finished.update(taken)
        if tokens:
            # Claude reports each turn's own use, so the turn's tokens are known even after a gap.
            events.append({"type": "usage", "turn": turn, "total": dict(self.total), "tokens": tokens})
        if isinstance(text, str) and text and not event.get("is_error"):
            events.append({"type": "report", "turn": turn, "text": text})
        events.append({"type": "completed", "turn": turn, "status": status, "error": error})
        started = [m for m, state in self.messages.items() if state == "started"]
        later = sorted((m for m in started if taken and m not in taken), key=lambda m: m != begun)
        for message in started:
            del self.messages[message]
        # Started on, yet not in this result: the next turn's (not seen with 2.1.348, whose order rules it out).
        self.messages.update(dict.fromkeys(later, "held"))
        return events + self.started(later)


def model_from_env():
    return os.environ.get("CLAUDE_JOB_MODEL") or DEFAULT_MODEL
