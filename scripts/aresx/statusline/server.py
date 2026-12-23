"""The status-line provider: a stdio MCP server (newline-delimited JSON-RPC) for Codex's custom status line.

Codex reads the footer about once a second and gives each read 5 seconds. Every request is answered from values
held in memory: everything read from disk or run (the settings file, the job store, the shared usage cache, the
`claude` usage reads, the checkout's git files) happens in background reads (background.py), each with its own
timing, started by draws and never waited for. So a read that hangs can stall only its own thread.
"""
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

from .. import store
from . import claude_usage, codex_items, jobs, render, report, settings as settings_module
from .background import CURRENT, STALE, Background
from .words import clock_text

NAME = "aresx"
VERSION = "1.4.0"
URI = "ui://aresx/statusline"
STATE_KEY = "com.openai/codex-statusline-state"
TOOL = {
    "name": "statusline",
    "title": "aresx jobs",
    "description": "Codex status line with this session's aresx jobs and Claude usage. Calling it returns the "
                   "display's settings and readings as text.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}},
}
SETTINGS_TOOL = {
    "name": "settings",
    "title": "aresx settings",
    "description": (
        "Changes a setting of the aresx row in Codex's status line (aresx jobs and Claude usage) by writing its "
        "settings file. Use it when the person asks in plain words, for example \"turn the usage warning off\" "
        "(usage_warning: off), \"show only job names\" (job_details: name only), \"hide the aresx row\" (display: "
        "off), \"make the row blue\" (line_color: blue). Settings and their choices: "
        + "; ".join(f"{name}: {', '.join(choices)}" for name, choices in settings_module.CHOICES.items())
        + "; claude_accounts: name=folder pairs separated by commas, using discovered folders, folders the saved list "
          "already holds, or name=default for Claude Code's own folder. The bare word default clears the list to use "
          "the default account. Give both setting and value to make a change. Call without arguments for the settings "
          "report."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "setting": {"type": "string", "enum": list(settings_module.SETTINGS)},
            "value": {"type": "string"},
        },
    },
}
TOOLS = (TOOL, SETTINGS_TOOL)
SETTINGS_EVERY = 1.0
JOBS_EVERY = 1.0
HELD_EVERY = 1.0
GIT_EVERY = 2.0
USAGE_CHECK_EVERY = 10.0
CLOSE_WAIT = 2.0
STORE_VARIABLES = ("ARESX_JOBS_DIR", "XDG_STATE_HOME")
NOT_READ = settings_module.Settings(show_jobs=False, show_usage=False)
"""What a draw uses before the settings file has been read once, or with the display off: the person's own items
only."""


def environment_problems(env):
    """Variables the provider can't use. A relative ARESX_JOBS_DIR or XDG_STATE_HOME would be taken from the
    provider's own folder (the plugin's), not the one jobs are started from, and so would a relative CLAUDE_BIN."""
    problems = []
    for name in STORE_VARIABLES:
        value = env.get(name)
        if value and not os.path.isabs(os.path.expanduser(value)):
            problems.append(settings_module.Problem(
                name, f'{name} is a relative folder ("{value}"), so the display reads no jobs and no Claude usage. '
                      "Give a full path."))
    claude_bin = os.path.expanduser(env.get("CLAUDE_BIN") or "")
    if "/" in claude_bin and not os.path.isabs(claude_bin):
        problems.append(settings_module.Problem(
            "CLAUDE_BIN", f'CLAUDE_BIN is a relative path ("{env["CLAUDE_BIN"]}"), so no Claude usage is read. '
                          "Give a full path, or a name on PATH."))
    return tuple(problems)


class Provider:
    """What one Codex window's provider holds between reads, and the background reads that refresh it.

    draw() and report() only format held values, each taken through its Background's view(); the Background reads
    below are the one place that reads."""

    def __init__(self, env=None, clock=time.time, read_jobs=jobs.read, read_account=None,
                 load_settings=None, read_checkout=codex_items.checkout, home=None, set_setting=None):
        self.env = os.environ if env is None else env
        self.clock = clock
        self.stopping = threading.Event()
        self.read_jobs = read_jobs
        self.read_account = read_account or (
            lambda account, env=None: claude_usage.read_account(account, env=env, stopping=self.stopping))
        self.home = str(Path.home()) if home is None else home
        # The first run writes the settings file, every setting written out and explained.
        self.load_settings = load_settings or self._load_settings
        self.may_create = True
        self.set_setting = set_setting or (lambda name, value: settings_module.set_value(name, value, self.env,
                                                                                         self.home))
        self.read_checkout = read_checkout
        self.env_problems = environment_problems(self.env)
        self.store_ok = not any(p.name in STORE_VARIABLES for p in self.env_problems)
        self.where = None
        self.settings = Background("settings", self._read_settings, SETTINGS_EVERY, clock)
        self.jobs = Background("jobs", lambda: self.read_jobs(), JOBS_EVERY, clock)
        self.usage = Background("usage cache", lambda: self.cache().load(), HELD_EVERY, clock)
        self.usage_pass = Background("usage reads", self._usage_pass, USAGE_CHECK_EVERY, clock)
        self.git = Background("git", lambda cwd: self.read_checkout(cwd), GIT_EVERY, clock)

    # The background reads' work.
    def _load_settings(self, env):
        """Reads the settings file, and writes it where it is missing until that fails once: a folder it can't be
        written in is not tried again every second."""
        loaded = settings_module.load(env, self.home, create_missing=self.may_create)
        if not loaded.found:
            self.may_create = False
        return loaded

    def _read_settings(self):
        loaded = self.load_settings(self.env)
        settings = loaded.settings
        for problem in self.env_problems:
            settings = settings.with_problem(problem)
        if not self.store_ok:
            settings = replace(settings, show_jobs=False, show_usage=False)
        return loaded._replace(settings=settings)

    def cache(self):
        return claude_usage.Cache(store.root())

    def _usage_pass(self, settings):
        """Claim what is due in the shared cache and read it, one account at a time."""
        claude_usage.refresh(self.cache(), settings.accounts, settings.usage_minutes * 60,
                             read=lambda a: self.read_account(a, env=self.env), now=self.clock,
                             stopping=self.stopping, wanted=self._still_wanted)

    def _still_wanted(self, account):
        """Whether the settings held now still read `account`'s usage: checked before each claim, so switching
        the display or usage off, or removing the account, stops later reads in a pass that is under way."""
        loaded = self.settings.view(self.clock()).value
        return (loaded is not None and loaded.settings.is_on and loaded.settings.show_usage
                and any(a.key == account.key for a in loaded.settings.accounts))

    # Draws and the tool's answer: held values only.
    def draw(self, state):
        """One footer read: ask the background reads for fresh values (each starts only when due and none is
        going), then format what is held, by each value's state. Never waits for a read."""
        now = self.clock()
        self.where = render.where(state)
        self.settings.want()
        held = self.settings.view(now)
        if settings_module.unreadable_reason(held.error):  # the settings held before stay; the row says so
            notes = [(render.SETTINGS_UNREADABLE, "dim")]
        elif held.state == STALE:
            notes = [(f"aresx settings not read for {clock_text(held.age)}", "dim")]
        else:
            notes = []
        if held.value is None:  # never read: the person's own items only
            return render.build(state, NOT_READ, None, {}, now, settings_notes=notes, home=self.home)
        settings = held.value.settings
        checkout = None
        folder = codex_items.wants_checkout(state)
        if folder:
            self.git.want(folder)
            git = self.git.view(now)
            checkout = git.value if git.state == CURRENT else None
        if not settings.is_on:  # the display off: the person's own items only, and nothing read for it
            return render.build(state, NOT_READ, None, {}, now, home=self.home, checkout=checkout)
        # Settings that can't be used are named, with their file, for as long as they last.
        problems = render.settings_note(settings.problems, held.value.file.name)
        notes = ([(problems, "base")] if problems else []) + notes
        if settings.show_jobs:
            self.jobs.want()
        usage, overdue = {}, False
        if settings.show_usage and settings.accounts:
            self.usage.want()
            self.usage_pass.want(settings)
            usage = self.usage.view(now).value or {}
            overdue = self.usage.wanted_for(now) >= render.USAGE_OVERDUE
        return render.build(state, settings, self.jobs.view(now), usage, now, settings_notes=notes,
                            home=self.home, checkout=checkout, usage_overdue=overdue)

    def report(self):
        """The display's settings and readings in words, for the tool's answer."""
        try:
            self.settings.want()
            now = self.clock()
            return report.text(self.settings.view(now), self.usage.view(now).value or {},
                               self.usage_pass.view(now).error, self.jobs.view(now), self.where, now)
        except Exception as exc:  # a damaged cache entry: say so instead of failing the call
            return f"The report failed: {exc.__class__.__name__}"

    def change(self, name, value):
        """Sets one setting and answers what changed or why the change was refused. Returns (text, failed)."""
        if not name or value is None:
            return "Not changed: give both setting and value.", True
        try:
            before, after, changed, file = self.set_setting(name, value)
        except settings_module.Refused as exc:
            return f"Not changed: {exc}", True
        except (OSError, settings_module.Unreadable) as exc:
            return f"Not changed: the settings file could not be written ({exc}).", True
        self.settings.want()
        title = settings_module.TITLES.get(name, name)
        said = (after or "empty (the default account)") if name == "claude_accounts" else after
        if before == after:
            text = f"{title} ({name}) was {said} already; the file says so now."
        else:
            text = f"{title} ({name}) is now {said} (it was {before or 'empty'}). The row follows within a second."
        if changed.problems:
            text += " Not used as given in the file: " + " ".join(p.text for p in changed.problems)
        return f"{text} File: {file}", False

    def close(self):
        """When the provider exits: the usage pass starts no further read, a running read ends with its whole
        process group, and the pass gives its claim back (waited for at most CLOSE_WAIT seconds)."""
        self.stopping.set()
        self.usage_pass.join(CLOSE_WAIT)


class UnknownMethod(Exception):
    pass


def respond(provider, method, params):
    if method == "initialize":
        return {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": NAME, "version": VERSION}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": list(TOOLS)}
    if method == "tools/call":
        if params.get("name") == SETTINGS_TOOL["name"]:
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("settings arguments must be an object")
            setting, value = arguments.get("setting"), arguments.get("value")
            if (setting is not None and not isinstance(setting, str)) or (value is not None and not isinstance(value, str)):
                raise ValueError("setting and value are text")
            text, failed = provider.change(setting, value) if arguments else (provider.report(), False)
            return {"content": [{"type": "text", "text": text}], "isError": failed}
        if params.get("name") != TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {"content": [{"type": "text", "text": provider.report()}]}
    if method == "resources/list":
        return {"resources": [{"name": "statusline", "uri": URI, "mimeType": "application/json"}]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Unknown resource URI")
        meta = params.get("_meta") or {}
        state = meta.get(STATE_KEY) if isinstance(meta, dict) else None
        state = state if isinstance(state, dict) else {}
        try:
            tree = provider.draw(state)
        except Exception as exc:  # never a failed read: Codex stops the provider after one
            tree = {"type": "text", "props": {"color": render.WARN},
                    "children": [f"aresx: the status line failed ({exc.__class__.__name__})"]}
        return {"contents": [{"uri": URI, "mimeType": "application/json",
                              "text": json.dumps(tree, ensure_ascii=False)}]}
    raise UnknownMethod(method)


def handle(provider, line):
    """The reply to one line, or None for a notification."""
    reply = {"jsonrpc": "2.0", "id": None}
    try:
        request = json.loads(line)
        if not isinstance(request, dict) or not isinstance(request.get("method"), str):
            reply["error"] = {"code": -32600, "message": "Invalid request"}
        elif "id" not in request:
            return None
        else:
            reply["id"] = request["id"]
            params = request.get("params")
            reply["result"] = respond(provider, request["method"], params if isinstance(params, dict) else {})
    except json.JSONDecodeError:
        reply["error"] = {"code": -32700, "message": "Parse error"}
    except UnknownMethod:
        reply["error"] = {"code": -32601, "message": "Method not found"}
    except (TypeError, ValueError, AttributeError):
        reply["error"] = {"code": -32602, "message": "Invalid parameters"}
    return reply


LEAVING_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


def main(stdin=None, stdout=None):
    """Answer Codex line by line until stdin closes or a SIGTERM, SIGHUP or SIGINT arrives; then close the provider.

    The first signal ends the loop. The handler only sets a plain flag and raises that once: it takes no lock, so
    it can't deadlock on one the interrupted code holds, and once leaving has begun later signals do nothing, so
    close() always runs to its end. For the whole cleanup these signals are also blocked on this thread (one that
    reaches a background thread instead still runs the handler here, which then does nothing). SIGCHLD is
    set to its default: inherited as ignored, the system would reap the usage reads' processes itself, and their
    process groups could no longer be ended safely (claude_usage.read_account)."""
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout
    provider = Provider()
    leaving = [False]  # a plain flag: setting it takes no lock

    def on_signal(signum, frame):
        if not leaving[0]:
            leaving[0] = True
            raise SystemExit(128 + signum)
    previous = {}
    on_main = threading.current_thread() is threading.main_thread()
    if on_main:
        previous[signal.SIGCHLD] = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for signum in LEAVING_SIGNALS:
            previous[signum] = signal.signal(signum, on_signal)
    try:
        try:
            provider.settings.want()  # the first draw finds the settings sooner
            for line in stdin:
                reply = handle(provider, line)
                if reply is not None:
                    stdout.write(json.dumps(reply) + "\n")
                    stdout.flush()
        finally:
            leaving[0] = True
    finally:
        mask = _block(LEAVING_SIGNALS) if on_main else None
        try:
            provider.close()
        finally:
            if mask is not None:  # a signal held back meanwhile arrives now, and on_signal ignores it
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            for signum, handler in previous.items():
                signal.signal(signum, handler)
    return 0


def _block(signals):
    """Block `signals` on this thread; the mask before, or None where the system has no thread masks."""
    if not hasattr(signal, "pthread_sigmask"):
        return None
    return signal.pthread_sigmask(signal.SIG_BLOCK, signals)
