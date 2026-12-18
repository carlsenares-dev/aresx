"""Claude usage for the Codex display: `claude -p "/usage"` per account, parsed, and shared through one cache.

The read costs no tokens and takes a few seconds, so it never runs inside a status-line read. Every Codex window
starts its own provider; they share one cache file in the job store. A claim, taken under the cache's lock right
before an account's read, makes one of them read the account once per refresh period, and the claim decides whose
outcome is kept: only the read whose claim is still the stored one settles it (docs/freshness.md, rule 4). Text
without a figure is a failed read, never 0 %. A failure keeps only a short reason (REASONS), never what `claude` or
a startup hook printed.

Each read runs in its own session (process group), owned by the thread that started it: the group is ended when the
read ends, when it times out, and when the provider exits, always before the read's own process is reaped.
"""
import datetime as dt
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time
import uuid

from .. import claude as claude_launcher, private, processes, store
from .freshness import ahead

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python 3.9 has it; a stripped build may not
    ZoneInfo = None

SHAPE = 1
READ_TIMEOUT = 90
KILL_WAIT = 5
POLL = 0.05
OUTPUT_CAP = 256 * 1024
LOCK_TIMEOUT = 2
TIMED_OUT, NO_FIGURES, NOT_FOUND, NO_START, RELATIVE_BIN, STOPPED, FAILED = (
    "timed out", "no figures", "not found", "could not start", "CLAUDE_BIN is relative", "stopped", "failed")
REASONS = (TIMED_OUT, NO_FIGURES, NOT_FOUND, NO_START, RELATIVE_BIN, STOPPED, FAILED)
EXIT_CODE = re.compile(r"exit code -?\d{1,3}")
MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
                                      "Nov", "Dec"), 1)}
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
LINE = re.compile(r"^\s*(?P<label>Current session(?:\s*\([^)]*\))?|Current week(?:\s*\((?P<scope>[^)]*)\))?)\s*:\s*"
                  r"(?P<percent>\d{1,3}(?:\.\d+)?)\s*%\s*used\b(?P<rest>.*)$")
RESETS = re.compile(r"\bresets\s+(?P<when>[^(·]+?)\s*(?:\((?P<zone>[^)]+)\))?\s*$")
WHEN = re.compile(r"^(?:(?P<month>[A-Z][a-z]{2})\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
                  r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>am|pm)$", re.IGNORECASE)


def parse(text, now=None):
    """The week and 5-hour windows in `/usage`'s text: {"week": {...} or None, "five_hour": ...}, or None when the
    text holds neither figure (a failed read). Only the all-models week counts as the week (a plain "Current week"
    when no all-models line is there); per-model weeks (Fable, Sonnet only) are left out."""
    now = time.time() if now is None else now
    week = plain_week = five_hour = None
    for line in (text or "").splitlines():
        match = LINE.match(line)
        if not match:
            continue
        window = {"used_percent": round(float(match["percent"])), "resets_at": reset_time(match["rest"], now)}
        scope = (match["scope"] or "").strip().lower()
        if match["label"].startswith("Current session"):
            five_hour = five_hour or window
        elif scope == "all models":
            week = week or window
        elif match["scope"] is None:
            plain_week = plain_week or window
    week = week or plain_week
    if week is None and five_hour is None:
        return None
    return {"week": week, "five_hour": five_hour}


def reset_time(rest, now):
    """The epoch of "resets Dec 20 at 6pm (America/Chicago)" or "resets 6:30pm", or None when it can't be read."""
    found = RESETS.search(rest or "")
    if not found:
        return None
    when = WHEN.match(found["when"].strip())
    if not when:
        return None
    zone = None
    if found["zone"] and ZoneInfo is not None:
        try:
            zone = ZoneInfo(found["zone"].strip())
        except Exception:  # an unknown zone name: read the time on this machine's clock
            zone = None
    hour = int(when["hour"]) % 12 + (12 if when["half"].lower() == "pm" else 0)
    minute = int(when["minute"] or 0)
    current = dt.datetime.fromtimestamp(now, zone) if zone else dt.datetime.fromtimestamp(now)
    try:
        if when["month"]:
            month = MONTHS.get(when["month"].title())
            if month is None:
                return None
            at = current.replace(month=month, day=int(when["day"]), hour=hour, minute=minute, second=0,
                                 microsecond=0)
            if at < current - dt.timedelta(days=60):  # "Jan 2" read on Dec 30
                at = at.replace(year=at.year + 1)
        else:
            at = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if at <= current:
                at += dt.timedelta(days=1)
    except ValueError:
        return None
    return at.timestamp()


def short_reason(text):
    """A failure's reason as the cache, the footer and the tool keep it: one of REASONS or `exit code N`. Anything
    else (an older cache's raw output) is just "failed"."""
    if isinstance(text, str) and (text in REASONS or EXIT_CODE.fullmatch(text)):
        return text
    return FAILED


def claude_path(env):
    """`claude` found as the job launcher finds it (claude.binary: CLAUDE_BIN with ~ expanded, else PATH), except
    that a relative CLAUDE_BIN is refused: the provider runs in the plugin's folder, not where it was set.
    (path, None) or (None, reason)."""
    named = os.path.expanduser(env.get("CLAUDE_BIN") or "")
    if "/" in named and not os.path.isabs(named):
        return None, RELATIVE_BIN
    try:
        return claude_launcher.binary(env), None
    except store.JobError:
        return None, NOT_FOUND


def kill_group(process):
    """End a read's whole process group. The read leads its own session, so the group's id is its pid. Called only
    while the leader is not yet reaped: its pid, and so the group's id, can't be given to another process then."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # (macOS answers EPERM for a group whose only member is a zombie)
        pass


def read_account(account, claude_bin=None, timeout=READ_TIMEOUT, env=None, now=time.time, stopping=None):
    """One `claude -p "/usage"` for `account`: (reading, None) or (None, short reason). The reading's time is when
    the read began. Only stdout is read, for the figures; what `claude` prints is never kept.

    The calling thread owns the read from start to reap: it waits until the leader has exited (and is not yet
    reaped), the timeout passes or `stopping` is set; then it ends the whole process group, and only then reaps
    the leader, also when an error escapes the wait. Nothing is signalled after the reap. Output goes to an unnamed
    file, not a pipe, so a child that escaped the group can't hold the read up."""
    stopping = threading.Event() if stopping is None else stopping
    env = dict(os.environ if env is None else env)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if account.home:
        env["CLAUDE_CONFIG_DIR"] = account.home
    binary, reason = (claude_bin, None) if claude_bin else claude_path(env)
    if binary is None:
        return None, reason
    if stopping.is_set():
        return None, STOPPED
    began = now()
    with tempfile.TemporaryFile() as out:
        try:
            process = subprocess.Popen([binary, "-p", "--no-session-persistence", "/usage"], env=env,
                                       cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL, stdout=out,
                                       stderr=subprocess.DEVNULL, start_new_session=True)
        except FileNotFoundError:
            return None, NOT_FOUND
        except OSError:
            return None, NO_START
        exited = False
        try:
            deadline = time.monotonic() + timeout
            while not stopping.is_set() and time.monotonic() < deadline:
                if processes.info(process.pid) is None:  # exited, not reaped: the group id is still this read's
                    exited = True
                    break
                stopping.wait(POLL)
        finally:  # whatever ends the wait (an error too), the group ends before the leader is reaped
            kill_group(process)  # what a startup hook left running in the group ends with the read
            try:
                process.wait(KILL_WAIT)
            except subprocess.TimeoutExpired:  # not even SIGKILL ended it (a stalled volume): left, never signalled
                exited = False
        if not exited:
            return None, STOPPED if stopping.is_set() else TIMED_OUT
        if process.returncode != 0:
            return None, f"exit code {process.returncode}"
        out.seek(0)
        text = out.read(OUTPUT_CAP)
    figures = parse(ANSI.sub("", text.decode("utf-8", "replace")), began)
    if figures is None:
        return None, NO_FIGURES
    return {"read_at": began, **figures}, None


class Unreadable(Exception):
    """The usage cache is there but can't be read: a pass skips (no claim, no read), and the error is held."""


class Cache:
    """The shared readings, in `<job store>/.statusline/claude-usage.json`, guarded by a lock file beside it.

    Per account key: `claim` (`id` and `at`: the read a provider last took on), `reading` (the last settled read
    with figures) and `failure` (the last settled failed read, deleted by a later reading). Writes replace the file
    whole, so a reader without the lock sees one version or the other, never half of one."""

    def __init__(self, root):
        self.folder = Path(root) / ".statusline"
        self.file = self.folder / "claude-usage.json"
        self.lock_file = self.folder / "claude-usage.lock"

    def prepare(self):
        self.folder.mkdir(mode=0o700, exist_ok=True)
        with private.directory(self.folder) as fd:
            if os.fstat(fd).st_uid != os.getuid():
                raise store.JobError("The display's cache folder has a different owner")

    def load(self):
        """The cache's accounts: {} when there is none or it is of another shape. A cache that is there but can't
        be read or parsed raises Unreadable: it is not an empty cache, so no claim is taken on it."""
        try:
            with private.open_file(self.file, "rb") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise Unreadable(
                f"the usage cache can't be read ({exc.__class__.__name__}): {self.file}; deleting that file is safe, "
                "the next read fills it again"
            ) from None
        if not isinstance(data, dict) or data.get("version") != SHAPE or not isinstance(data.get("accounts"), dict):
            return {}
        held = {}
        for key, entry in data["accounts"].items():
            if isinstance(entry, dict):  # a damaged part is dropped, so it can never stop the next read
                held[key] = {k: v for k, v in entry.items() if k in ("reading", "failure") and isinstance(v, dict)}
                claim = entry.get("claim")
                if isinstance(claim, dict) and isinstance(claim.get("id"), str) and _number(claim.get("at")):
                    held[key]["claim"] = {"id": claim["id"], "at": claim["at"]}
                failure = held[key].get("failure")
                if failure is not None:
                    held[key]["failure"] = {"at": _number(failure.get("at")), "error": short_reason(failure.get("error"))}
        return held

    def save(self, accounts):
        private.atomic(self.file, store.encoded({"version": SHAPE, "accounts": accounts}))

    def locked(self):
        """The cache's lock: store.Busy when another provider holds it longer than LOCK_TIMEOUT."""
        return _FileLock(self.lock_file, LOCK_TIMEOUT)

    def claim(self, account, period, clock):
        """Claim `account`'s read for this caller when it is due: no claim is held, it is `period` seconds old, or
        its time lies ahead of now (taken before the clock went back). The claim ({"id", "at"}), or None. Its time
        is taken once the lock is held, so waiting for the folder or the lock can't age it."""
        self.prepare()
        with self.locked():
            now = clock()
            held = self.load()
            entry = held.setdefault(account.key, {})
            claim = entry.get("claim")
            if claim is not None and not ahead(claim["at"], now) and now - claim["at"] < period:
                return None
            entry["claim"] = {"id": uuid.uuid4().hex, "at": now}
            self.save(held)
            return entry["claim"]

    def settle(self, account, claim, reading=None, failure=None):
        """One claimed read's outcome: a reading, a failure (a short reason), or neither: the claim is given back
        (the provider exits). Kept only while `claim` is still the stored one: a read whose claim another caller
        replaced (it was a period old, or from before the clock went back) is dropped. A reading deletes the
        failure, so a failure that is there came after the reading."""
        with self.locked():
            held = self.load()
            entry = held.get(account.key)
            if entry is None or (entry.get("claim") or {}).get("id") != claim["id"]:
                return
            if reading is not None:
                entry["reading"] = reading
                entry.pop("failure", None)
            elif failure is not None:
                entry["failure"] = {"at": claim["at"], "error": short_reason(failure)}
            else:
                del entry["claim"]
            self.save(held)


class _FileLock:
    def __init__(self, path, timeout):
        self.path, self.timeout = path, timeout

    def __enter__(self):
        with private.directory(self.path.parent) as parent:
            self.fd = os.open(self.path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        self.held = store.locked(self.fd, self.timeout)
        try:
            self.held.__enter__()
        except BaseException:
            os.close(self.fd)
            raise
        return self

    def __exit__(self, *exc):
        try:
            self.held.__exit__(*exc)
        finally:
            os.close(self.fd)


def _number(value):
    return value if isinstance(value, (int, float)) and value == value else 0


def refresh(cache, accounts, period, read=read_account, now=time.time, stopping=None, wanted=None):
    """One pass: each due account in turn is claimed right before its own read, read without the lock held, and its
    claim settled. Before each claim, `wanted(account)` says whether the settings held now still read it. Once
    `stopping` is set (the provider exits) the pass starts no further read, and a read it stopped gives its claim
    back. A cache that can't be read (Unreadable) ends the pass before any claim: no read starts on it."""
    for account in accounts:
        if stopping is not None and stopping.is_set():
            return
        if wanted is not None and not wanted(account):
            continue
        claim = cache.claim(account, period, now)
        if claim is None:
            continue
        try:
            reading, error = read(account)
        except Exception:  # every claim is settled: an error in the read is a failed read
            reading, error = None, FAILED
        if reading is None and error == STOPPED:
            cache.settle(account, claim)
            return
        cache.settle(account, claim, reading=reading, failure=error)
