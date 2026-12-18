"""The Codex display's settings: a small file, one `name = value` per line, with defaults.

Codex has no settings screen for status-line providers, so the file is the place, and the `settings` tool
(server.py) writes it when the person asks Codex in plain words. It lives at
`$XDG_CONFIG_HOME/aresx/codex-statusline.conf` (else `~/.config/aresx/...`) and is created on the first run with
every setting written out and explained (TEMPLATE). A missing file means every default; a file that is there but
can't be read is a failed read (Unreadable), which keeps the settings held before.
A value may end with a note: whitespace, then `#`.
An entry that can't be used is a Problem (what it is, in a word for the row, and in full for the report) and its
default is used: a bad setting never stops the display.

The settings have the names and choices they have on the Claude Code side (display/settings.ts). Settings an
earlier version wrote (`show_jobs`, `show_usage`, `show_time`, `show_tokens`, `show_stage`, `warn_at`,
`five_hour_from`, `usage_minutes`) are still read; the setting that replaced one wins once it is in the file.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import errno
import fcntl
from itertools import count
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import NamedTuple
from uuid import uuid4

ON_OFF = ("on", "off")
PLACES = ("status line", "off")
DETAILS = ("time and tokens", "time only", "name only")
WHICH = ("this session", "this folder", "all")
WARNINGS = ("off", "75%", "85%", "95%")
FIVE_HOURS = ("when high", "always", "never")
COLORS = ("normal", "grey", "blue", "green", "cyan", "purple", "orange")
HIGH_FIVE_HOUR = 50
""""When high": the 5-hour figure shows from this percent."""

DEFAULT_ACCOUNT = "Claude"
DEFAULT_FOLDER = "default"
"""The folder word for Claude Code's own default account (CLAUDE_CONFIG_DIR unset). `~/.claude` is not the same
account: the default one keeps its sign-in record in the home folder (`~/.claude.json`)."""
MAIN_ACCOUNT = "main"
"""The name the default account is found under, beside others."""
MIN_USAGE_MINUTES = 2
NAME_LIMIT = 24
FILE_NAME = "codex-statusline.conf"

CHOICES = {
    "display": ON_OFF,
    "jobs_where": PLACES,
    "job_details": DETAILS,
    "which_jobs": WHICH,
    "usage_where": PLACES,
    "usage_warning": WARNINGS,
    "five_hour": FIVE_HOURS,
    "line_color": COLORS,
}
"""Every setting that is a pick, with its choices; the first is the default."""
SETTINGS = ("display", "jobs_where", "job_details", "which_jobs", "usage_where", "usage_warning", "five_hour",
            "claude_accounts", "line_color")
"""The settings, in the file's order: what the settings tool changes."""
TITLES = {
    "display": "aresx display",
    "jobs_where": "Show jobs on",
    "job_details": "Job details",
    "which_jobs": "Whose jobs",
    "usage_where": "Show usage on",
    "usage_warning": "Warning",
    "five_hour": "5-hour figure",
    "claude_accounts": "Accounts",
    "line_color": "Color",
}
"""Each setting's name in words, as the Claude Code side's panel says it."""
REPLACED = {
    "show_jobs": "jobs_where",
    "show_usage": "usage_where",
    "show_time": "job_details",
    "show_tokens": "job_details",
    "show_stage": "job_details",
    "warn_at": "usage_warning",
    "five_hour_from": "five_hour",
}
"""Settings an earlier version wrote, and the one that replaced each: still read while that one is not set."""
FLAGS = ("show_jobs", "show_usage", "show_time", "show_tokens", "show_stage")
PERCENTS = ("warn_at", "five_hour_from")
KNOWN = SETTINGS + tuple(REPLACED) + ("usage_minutes",)

NOTE = re.compile(r"\s#.*$")
"""A note at the end of a value: whitespace, then # and the rest of the line. Applied before the value is
stripped, so `name = # note` is empty while `name=#x` keeps its #."""
TEMPLATE = """\
# aresx in Codex: what its status line row shows. One setting per line, name = value; a # after a space starts a
# note. Ask Codex in plain words to change one ("turn the usage warning off"), or edit this file: the row follows
# within a second. The same settings, with the same choices, are in /aresx settings in Claude Code.

display = on                    # on, off: whether the aresx row shows at all

# Jobs
jobs_where = status line        # status line, off
job_details = time and tokens   # time and tokens, time only, name only (a review keeps its stage)
which_jobs = this session       # this session, this folder, all

# Claude usage
usage_where = status line       # status line, off
usage_warning = 85%             # off, 75%, 85%, 95%: usage at or past it shows in the warning color
five_hour = when high           # when high (50% or more), always, never
claude_accounts =               # empty reads the default account (CLAUDE_CONFIG_DIR when set)
                                # or name=folder, name=folder (use name=default for Claude Code's own folder)
                                # in the settings tool, the bare word default restores the empty value

# Look
line_color = normal             # normal, grey, blue, green, cyan, purple, orange
"""


class Problem(NamedTuple):
    name: str  # what the row names: a setting, a line, an environment variable
    text: str  # the whole story, for the report


@dataclass(frozen=True)
class Account:
    name: str
    home: object  # the account's CLAUDE_CONFIG_DIR, or None for Claude Code's own default

    @property
    def key(self):
        """The shared cache's key: the folder, so every window and every name for it share one reading."""
        return self.home or DEFAULT_FOLDER


@dataclass(frozen=True)
class Settings:
    is_on: bool = True
    which: str = "this session"
    accounts: tuple = ()
    is_default_account: bool = True
    is_listed: bool = False  # whether claude_accounts holds an explicit list
    found: tuple = ()  # the accounts found in the home folder, for the report and the tool
    usage_minutes: float = 5
    warn_at: object = 85  # a percent, or None: no warning
    five_hour_from: object = HIGH_FIVE_HOUR  # a percent, or None: never
    show_jobs: bool = True
    show_usage: bool = True
    show_time: bool = True
    show_tokens: bool = True
    show_stage: bool = True
    color: str = "normal"
    problems: tuple = field(default=())

    def with_problem(self, problem):
        return replace(self, problems=self.problems + (problem,))

    def value_of(self, name):
        """A setting's value in the file's words, as it is in use (an earlier version's setting as its new one's
        pick, or as its number where no pick says it)."""
        if name == "display":
            return "on" if self.is_on else "off"
        if name == "jobs_where":
            return "status line" if self.show_jobs else "off"
        if name == "usage_where":
            return "status line" if self.show_usage else "off"
        if name == "which_jobs":
            return self.which
        if name == "line_color":
            return self.color
        if name == "job_details":  # an earlier version's three switches, said as the picks say them
            shown = {(True, True): "time and tokens", (True, False): "time only", (False, True): "tokens only",
                     (False, False): "name only"}[(self.show_time, self.show_tokens)]
            return shown if self.show_stage else f"{shown}, no review stage"
        if name == "usage_warning":
            return "off" if self.warn_at is None else f"{self.warn_at}%"
        if name == "five_hour":
            if self.five_hour_from is None:
                return "never"
            return {HIGH_FIVE_HOUR: "when high", 0: "always"}.get(self.five_hour_from, f"from {self.five_hour_from}%")
        if name == "claude_accounts":
            if self.is_listed:
                return ", ".join(f"{a.name}={a.home or DEFAULT_FOLDER}" for a in self.accounts)
            return ""
        raise KeyError(name)


def path(env=None):
    """Where the settings file is, and a Problem when the environment names a folder that can't be used."""
    env = os.environ if env is None else env
    base = env.get("XDG_CONFIG_HOME") or ""
    if base and not os.path.isabs(os.path.expanduser(base)):
        return Path.home() / ".config/aresx" / FILE_NAME, Problem(
            "XDG_CONFIG_HOME", f'XDG_CONFIG_HOME is a relative folder ("{base}"); the settings are read from '
                               "~/.config/aresx instead.")
    folder = Path(os.path.expanduser(base)) if base else Path.home() / ".config"
    return folder / "aresx" / FILE_NAME, None


def expand_home(folder, home):
    if home and (folder == "~" or folder.startswith("~/")):
        return home + folder[1:]
    return folder


def parse_accounts(text, home):
    """`name=folder` pairs separated by commas; `~` stands for the home folder, `default` for Claude Code's default
    account. As the Claude side reads its Codex accounts."""
    accounts, problems = [], []
    for part in text.split(","):
        entry = part.strip()
        if not entry:
            continue
        name, _, folder = (s.strip() for s in entry.partition("="))
        label = "".join(ch for ch in f"account {name or entry}" if ch.isprintable())[:40]
        if not name or len(name) > NAME_LIMIT or not folder or not name.isprintable():
            problems.append(Problem(label, f'Claude account "{entry}" is not name=folder (a name of up to '
                                           f"{NAME_LIMIT} characters); it is left out."))
            continue
        if folder != DEFAULT_FOLDER and not folder.startswith(("/", "~")):
            problems.append(Problem(label, f'Claude account {name}: its folder "{folder}" must start with / or ~ '
                                           f'(or be "{DEFAULT_FOLDER}"); it is left out.'))
            continue
        if any(a.name == name for a in accounts):
            problems.append(Problem(label, f"Claude account {name} is listed twice; the first is used."))
            continue
        home_ = None if folder == DEFAULT_FOLDER else expand_home(folder, home)
        if any(a.home == home_ for a in accounts):
            problems.append(Problem(label, f"Claude account {name} has the folder of an account listed before it; "
                                           "it is left out."))
            continue
        accounts.append(Account(name, home_))
    return accounts, problems


def default_account(env, home):
    """The account `claude` uses here: CLAUDE_CONFIG_DIR when set, else Claude Code's default (None)."""
    folder = env.get("CLAUDE_CONFIG_DIR") or ""
    if not folder:
        return Account(DEFAULT_ACCOUNT, None), None
    folder = expand_home(folder, home)
    if not folder.startswith("/"):
        return None, Problem("CLAUDE_CONFIG_DIR", f'CLAUDE_CONFIG_DIR is a relative folder ("{folder}"), so no '
                                                  "Claude usage is read from it. Add the account to "
                                                  "claude_accounts (name=folder, the folder starting with / or ~).")
    return Account(DEFAULT_ACCOUNT, folder), None


def _is_file(name):
    try:
        return os.path.isfile(name)
    except (OSError, ValueError):
        return False


def _unique_name(base, taken):
    name = base[:NAME_LIMIT]
    if name not in taken:
        return name
    for number in count(2):
        suffix = f"-{number}"
        name = base[:NAME_LIMIT - len(suffix)] + suffix
        if name not in taken:
            return name


def find_accounts(env, home):
    """The Claude Code accounts in the home folder: its own default one (its record `~/.claude.json` is there),
    then each `~/.claude-<name>` folder that holds a sign-in record (`.claude.json`), by name; then
    CLAUDE_CONFIG_DIR when it is a full path not among them. Only names are looked at, never a file's content.
    Nothing (never an error) where the home folder can't be listed."""
    found = []
    taken = set()

    def add(name, folder):
        name = _unique_name(name, taken)
        taken.add(name)
        found.append(Account(name, folder))

    if home:
        if _is_file(os.path.join(home, ".claude.json")):
            add(MAIN_ACCOUNT, None)
        try:
            names = sorted(n for n in os.listdir(home) if n.startswith(".claude-"))
        except OSError:
            names = []
        for name in names:
            folder = os.path.join(home, name)
            short = name[len(".claude-"):]
            if short and _is_file(os.path.join(folder, ".claude.json")):
                add(short, folder)
    default, _ = default_account(env, home)
    folder = (default.home.rstrip("/") or "/") if default and default.home else None
    if folder and all(a.home != folder for a in found):
        name = os.path.basename(folder).lstrip(".")
        if name.startswith("claude-"):
            name = name[len("claude-"):]
        add(name or "claude", folder)
    return tuple(found)


def flag(value):
    word = value.lower()
    if word in ("on", "true", "yes", "1"):
        return True
    if word in ("off", "false", "no", "0"):
        return False
    return None


def number(value):
    try:
        result = float(value)
    except ValueError:
        return None
    return result if result == result and abs(result) != float("inf") else None


def pick(name, value):
    """A value of a pick in the file's words (`85` and `85 %` read as `85%`, case as written), or None when no
    choice names it."""
    word = " ".join(value.lower().split())
    if name == "usage_warning" and number(word.rstrip("%").strip()) is not None:
        word = f"{word.rstrip('%').strip()}%"
    return word if word in CHOICES[name] else None


def _percent(value):
    return int(min(100, max(0, round(value))))


def parse(text, env=None, home=None, found=()):
    """The settings in `text` (the file's content; None when there is no file). `found`: the accounts found in
    the home folder (find_accounts), for the report."""
    env = os.environ if env is None else env
    home = str(Path.home()) if home is None else home
    values, problems = {}, []
    for line_number, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, equals, value = line.partition("=")
        name, value = name.strip(), NOTE.sub("", value).strip()
        if not equals or name not in KNOWN:
            problems.append(Problem(f"line {line_number}",
                                    f'Line {line_number} ("{line[:40]}") is not a setting; it is left out.'))
            continue
        if name in values:
            problems.append(Problem(name, f"{name} is set twice; the last is used."))
        values[name] = value
    options, picked = {}, {}
    for name, choices in CHOICES.items():
        if name in values:
            value = pick(name, values[name])
            if value is None:
                problems.append(Problem(name, f'{name} "{values[name]}" is not one of: {", ".join(choices)}; '
                                              f"{choices[0]} is used."))
            else:
                picked[name] = value
    # Settings an earlier version wrote: read as they always were, unless the setting that replaced them is set.
    for name in FLAGS:
        if name in values:
            value = flag(values[name])
            if value is None:
                problems.append(Problem(name, f'{name} "{values[name]}" is not on or off; on is used.'))
            elif REPLACED[name] not in picked:
                options[name] = value
    for name in PERCENTS:
        if name in values:
            value = number(values[name])
            if value is None:
                problems.append(Problem(name, f'{name} "{values[name]}" is not a number; the default is used.'))
            elif REPLACED[name] not in picked:
                options[name] = _percent(value)
    if "usage_minutes" in values:
        value = number(values["usage_minutes"])
        if value is None:
            problems.append(Problem("usage_minutes", f'usage_minutes "{values["usage_minutes"]}" is not a number; '
                                                     "5 is used."))
        elif value < MIN_USAGE_MINUTES:
            problems.append(Problem("usage_minutes", f"The usage refresh is at least {MIN_USAGE_MINUTES} minutes; "
                                                     f"{value:g} reads as {MIN_USAGE_MINUTES}."))
            options["usage_minutes"] = MIN_USAGE_MINUTES
        else:
            options["usage_minutes"] = value
    # The picks.
    if "display" in picked:
        options["is_on"] = picked["display"] == "on"
    if "jobs_where" in picked:
        options["show_jobs"] = picked["jobs_where"] != "off"
    if "usage_where" in picked:
        options["show_usage"] = picked["usage_where"] != "off"
    if "which_jobs" in picked:
        options["which"] = picked["which_jobs"]
    if "job_details" in picked:
        detail = picked["job_details"]
        options.update(show_time=detail != "name only", show_tokens=detail == "time and tokens", show_stage=True)
    if "usage_warning" in picked:
        warning = picked["usage_warning"]
        options["warn_at"] = None if warning == "off" else int(warning.rstrip("%"))
    if "five_hour" in picked:
        options["five_hour_from"] = {"never": None, "always": 0}.get(picked["five_hour"], HIGH_FIVE_HOUR)
    if "line_color" in picked:
        options["color"] = picked["line_color"]
    # Read the saved list or the account `claude` uses here.
    listed, account_problems = parse_accounts(values.get("claude_accounts", ""), home)
    problems.extend(account_problems)
    found = tuple(found)
    if listed:
        options.update(accounts=tuple(listed), is_default_account=False, is_listed=True)
    else:
        account, problem = default_account(env, home)
        if problem:
            problems.append(problem)
        options.update(accounts=(account,) if account else (), is_default_account=True)
    return Settings(problems=tuple(problems), found=found, **options)


class Loaded(NamedTuple):
    """One read of the settings file: the settings, where the file is, and whether it was there."""
    settings: Settings
    file: Path
    found: bool


class Unreadable(Exception):
    """The settings file is there but can't be read. A failed read is not a new value: the settings held before
    stay in use, and the error names the problem."""


def unreadable_reason(error):
    """The words of a held read error (background.View.error) that is Unreadable, else None."""
    prefix = f"{Unreadable.__name__}: "
    return error[len(prefix):] if isinstance(error, str) and error.startswith(prefix) else None


@contextmanager
def _write_lock(file):
    file.parent.mkdir(parents=True, exist_ok=True)
    lock = file.with_name(f".{file.name}.lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


NO_HARD_LINKS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS})
"""What `os.link` answers in a folder that can't hold hard links (FAT and exFAT, some network and FUSE mounts)."""


def _create_in_place(file, text):
    """Creates `file` holding `text`, only where no file is. A reader can see it before it is whole; a failed write
    removes it again if the path still names our file."""
    with open(file, "x", encoding="utf-8", newline="") as out:
        try:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            try:
                # samestat compares device and inode. An editor may have replaced the path.
                if os.path.samestat(os.fstat(out.fileno()), os.lstat(file)):
                    file.unlink(missing_ok=True)
            except OSError:
                pass  # Keep the original write error if cleanup fails.
            raise


def _write(file, text, mode=None):
    if mode is None:
        # First publication uses the process umask. O_EXCL makes the random name safe to open.
        temporary = file.with_name(f".{file.name}.{uuid4().hex}.tmp")
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    else:
        fd, temporary = tempfile.mkstemp(prefix=f".{file.name}.", suffix=".tmp", dir=file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as out:
            out.write(text)
            out.flush()
            if mode is not None:
                os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        if mode is None:
            try:
                os.link(temporary, file)
            except OSError as exc:
                if exc.errno not in NO_HARD_LINKS:
                    raise
                _create_in_place(file, text)
        else:
            os.replace(temporary, file)
            temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def create(file):
    """Publishes a complete template where no settings file exists. An unwritable folder leaves defaults."""
    try:
        with _write_lock(file):
            if os.path.lexists(file):
                return False
            _write(file, TEMPLATE)
        return True
    except OSError:
        return False


def _read_text(file):
    try:
        return file.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(f"the settings file {file} can't be read ({exc.__class__.__name__})") from None


def load(env=None, home=None, create_missing=False):
    """Reads the settings and finds accounts. A failed read raises Unreadable so the caller can keep its settings."""
    env = os.environ if env is None else env
    home = str(Path.home()) if home is None else home
    file, problem = path(env)
    text = _read_text(file)
    if text is None and create_missing:
        create(file)
        text = _read_text(file)
    settings = parse(text, env, home, found=find_accounts(env, home))
    if problem:
        settings = replace(settings, problems=(problem,) + settings.problems)
    return Loaded(settings, file, text is not None)


class Refused(Exception):
    """A value the settings tool can't write, with the reason in words."""


def checked(name, value, home):
    """The text to write and the account list it must produce, if this is the account setting. Which folders that
    list may hold is checked once the file is read (known_folders)."""
    if name not in SETTINGS:
        replaced = REPLACED.get(name)
        hint = f" It is replaced by {replaced}." if replaced else ""
        raise Refused(f'"{name}" is not a setting. The settings are: {", ".join(SETTINGS)}.{hint}')
    if value is None:
        raise Refused(f"{name} requires a value.")
    if name in CHOICES:
        word = pick(name, value)
        if word is None:
            raise Refused(f'{name} takes {", ".join(CHOICES[name])}; "{value}" is not one of them.')
        return word, None
    value = value.strip()
    if value == DEFAULT_FOLDER:
        return "", ()
    accounts, problems = parse_accounts(value, home)
    if problems:
        raise Refused(problems[0].text)
    if not accounts:
        raise Refused("claude_accounts needs name=folder pairs, or the bare word default.")
    if len(value.splitlines()) != 1:
        raise Refused("claude_accounts must fit on one line to read back as requested.")
    return value, tuple(accounts)


def known_folders(accounts, found, saved):
    """Refuses an account whose folder aresx neither found nor holds in the saved list (where the person put it)."""
    known = {a.home for a in found} | {a.home for a in saved}
    for account in accounts:
        if account.home is not None and account.home not in known:
            raise Refused(f'Claude account {account.name}: "{account.home}" is not a folder aresx found. '
                          "You can add it to the settings file by hand.")


TEMPLATE_NOTES = {line.partition("=")[0].strip(): NOTE.search(line).group(0).lstrip()
                  for line in TEMPLATE.splitlines() if line and not line.startswith("#")}


def _template_comment(line, name, home):
    prefix = f"# {name} = "
    if not line.startswith(prefix):
        return False
    tail = line[len(prefix):]
    # Include the space after "=" so an empty value followed by the template note is recognized.
    note = NOTE.search(" " + tail)
    if note and note.group(0).lstrip() != TEMPLATE_NOTES[name]:
        return False
    value = NOTE.sub("", " " + tail).strip()
    if name in CHOICES:
        return pick(name, value) is not None
    accounts, problems = parse_accounts(value, home)
    return not problems and (bool(accounts) or not value)


def rewrite(text, name, value, home=None):
    """Change the winning assignment, or insert one after the setting's last comment."""
    lines = []
    active, comments = [], []
    for raw in text.splitlines(keepends=True):
        body = raw.splitlines()[0]
        ending = raw[len(body):]
        key, equals, _ = body.strip().partition("=")
        if equals and key.strip() == name:
            active.append(len(lines))
        elif equals and key.startswith("#") and key[1:].strip() == name:
            comments.append(len(lines))
        elif equals and REPLACED.get(key.strip()) == name:
            body = f"# {body.strip()}   (replaced by {name})"
        lines.append((body, ending))

    assignment = f"{name} = {value}"
    comment = comments[-1] if comments else None
    at = active[-1] if active else None
    if at is None and comment is not None and _template_comment(lines[comment][0], name, home):
        at = comment
    for earlier in active[:-1]:
        body, ending = lines[earlier]
        lines[earlier] = (f"# {body.strip()}   (replaced by the line below)", ending)
    if at is not None:
        body, ending = lines[at]
        body = body.strip().removeprefix("#").strip()
        match = NOTE.search(body.partition("=")[2])
        if match:
            column = len(body) - len(match.group(0)) + 1
            assignment = assignment.ljust(max(column, len(assignment) + 1)) + match.group(0).lstrip()
        lines[at] = (assignment, ending)
    else:
        index = comment + 1 if comment is not None else len(lines)
        ending = next((e for _, e in reversed(lines[:index]) if e), None)
        ending = ending or next((e for _, e in lines[index:] if e), "\n")
        if index and not lines[index - 1][1]:
            lines[index - 1] = (lines[index - 1][0], ending)
            ending = ""
        lines.insert(index, (assignment, ending))
    return "".join(body + ending for body, ending in lines)


def set_value(name, value, env=None, home=None):
    """Validate, read, and atomically update one setting while holding its file's lock."""
    env = os.environ if env is None else env
    home = str(Path.home()) if home is None else home
    file, _ = path(env)
    found = find_accounts(env, home)
    value, requested_accounts = checked(name, value, home)
    try:
        target = file.resolve()
    except RuntimeError as exc:  # Python 3.9 reports symlink loops this way.
        raise OSError(str(exc)) from exc

    with _write_lock(target):
        text = _read_text(target)
        current = parse(text, env, home, found=found)
        if requested_accounts:
            known_folders(requested_accounts, found, current.accounts if current.is_listed else ())
        before = current.value_of(name)
        new = rewrite(text if text is not None else TEMPLATE, name, value, home)
        after = parse(new, env, home, found=found)
        said = after.value_of(name)
        if requested_accounts is None:
            matches = said == value
        else:
            saved = after.accounts if after.is_listed else ()
            matches = saved == requested_accounts
        if not matches:
            raise Refused(f"{name} does not read back as requested. The settings file was left as it was.")
        mode = stat.S_IMODE(target.stat().st_mode) if text is not None else None
        _write(target, new, mode)

    return before, said, after, file
