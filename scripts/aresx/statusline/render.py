"""The footer Codex draws: the person's own items on the first line, the aresx row under them.

The provider can't know the footer's width. The aresx row is one line (`nowrap`) of two parts:
- the jobs, one text clamped to one line, so what doesn't fit ends in an ellipsis at the end; with two or more
  jobs it starts with the count ("3 jobs: ..."), so the count survives any cut;
- the Claude usage, one word per element in a row of its own: Codex gives a row at least its children's full
  width, so the jobs text gives way first and the usage keeps its room, as on the Claude side.
"""
import json
import re

from . import codex_items, jobs
from .background import CURRENT, STALE, WAITING
from .freshness import ahead
from .words import clock_text, tokens_text

WARN = "yellow"
DIM = "status-metadata"
ASK, ASK_BESIDE = "cyan", "magenta"
"""What waits for an answer: no alarm, but not to be overlooked. The second where the line itself has the first."""
COLORS = {"normal": None, "grey": DIM, "blue": "blue", "green": "green", "cyan": "cyan", "purple": "magenta",
          "orange": "#D77757"}
"""The line's colors by their plain names (settings.COLORS): the terminal's own named colors, which look like
their names in its theme, Codex's metadata grey, and Claude's orange."""
JOB_GAP = " · "
MAX_JOBS = 10
ASKING_NAME = 40
"""Characters of the name of a job that asks: a job's label can have 60, and with a lone job nothing before the name says
that it asks. Shortened, `claude <name> asks 59m 59s` fits a row of 60 cells."""
STALE_PERIODS = 3
USAGE_OVERDUE = 120
"""Seconds usage may be wanted without any account's read ending before the usage part shows `?`."""
SETTINGS_UNREADABLE = "aresx settings file can't be read"
LIMITS = {"bytes": 64 * 1024, "nodes": 256, "depth": 16, "text": 16 * 1024}


def job_segments(row, settings, at):
    """One job: `codex fix-login 4m 10s 37k`; a review shows its stage; an ended one `done`, `failed`, `stopped`. One
    that waits for an answer says so and for how long: `codex fix-login asks 2m 05s`."""
    segments = [(row.family, "dim")]
    if row.outcome != "running":
        segments.append((f" {row.name} {row.word}", "warn" if row.outcome == "failed" else "base"))
        return segments
    if row.asks:
        waited = f" {clock_text(at - row.asks.asked)}" if settings.show_time else ""
        name = row.name if len(row.name) <= ASKING_NAME else f"{row.name[:ASKING_NAME - 1]}…"
        return [*segments, (f" {name}", "base"), (f" asks{waited}", "ask")]
    words = [row.name]
    if settings.show_time:
        words.append(clock_text(at - row.started))
    if row.stage is not None:
        if settings.show_stage:
            words.append(row.stage)
    elif settings.show_tokens and row.tokens is not None:
        words.append(tokens_text(row.tokens))
    if row.word != "running":
        words.append(row.word)
    segments.append((" " + " ".join(words), "base"))
    return segments


def jobs_segments(rows, settings, at, notes, max_jobs=MAX_JOBS):
    """The jobs part. The provider can't see the row's width and Codex cuts it at the end, so what must survive
    comes first: the count (with two or more jobs) and how many of them ask, then the notes ((text, tone) pairs),
    then the jobs."""
    segments = []
    if len(rows) > 1:
        failed = any(r.outcome == "failed" for r in rows)
        segments.append((f"{len(rows)} jobs", "warn" if failed else "base"))
        asking = sum(1 for r in rows if r.asks)
        if asking:
            segments += [(", ", "base"), (f"{asking} ask{'s' if asking == 1 else ''}", "ask")]
    for note in notes:
        if segments:
            segments.append((JOB_GAP, "dim"))
        segments.append(note)
    if not rows:
        return segments
    if segments:
        segments.append((": ", segments[-1][1]))
    shown = rows[:max(1, max_jobs)]
    for i, row in enumerate(shown):
        if i:
            segments.append((JOB_GAP, "dim"))
        segments.extend(job_segments(row, settings, at))
    if len(rows) > len(shown):
        segments.append((f"{JOB_GAP}+{len(rows) - len(shown)} more", "dim"))
    return segments


def _window(window, now):
    """A window's figure as the display may show it: None when it reset since the reading."""
    if not isinstance(window, dict) or not isinstance(window.get("used_percent"), (int, float)):
        return None
    resets = window.get("resets_at")
    if isinstance(resets, (int, float)) and resets <= now:
        return None
    return int(window["used_percent"])


def stale(reading, settings, now):
    """Whether a reading is too old to show: older than STALE_PERIODS refresh periods, or of unknown age (its time
    lies ahead of now)."""
    read_at = reading["read_at"]
    return ahead(read_at, now) or now - read_at > STALE_PERIODS * settings.usage_minutes * 60


def figures(entry, settings, now):
    """An account's week and 5-hour figures to show: unknown (None) past their reset or when the reading is
    stale."""
    reading = (entry or {}).get("reading")
    if not isinstance(reading, dict) or not isinstance(reading.get("read_at"), (int, float)):
        return None, None
    if stale(reading, settings, now):
        return None, None
    return _window(reading.get("week"), now), _window(reading.get("five_hour"), now)


def was_read(entry):
    """Whether any read of the account has ended: with figures or failed."""
    entry = entry or {}
    return isinstance(entry.get("reading"), dict) or isinstance(entry.get("failure"), dict)


def usage_words(held, settings, now, overdue=False):
    """`Claude week: personal 39% · work 86% (5h 62%)` as (word, tone) pairs; nothing until a read of any account
    has ended, or until usage has been wanted for USAGE_OVERDUE seconds without one (`overdue`: then every account
    shows `?`, so a pass that never stores anything is not silent). Every account keeps its place and name; one
    without a current figure (its reads failed, or its reading is stale or past its reset) shows `?`."""
    entries = [held.get(a.key) for a in settings.accounts]
    if not overdue and not any(was_read(e) for e in entries):
        return []

    def high(value):
        return settings.warn_at is not None and value is not None and value >= settings.warn_at
    words = [("Claude", "base"), ("week:", "base")]
    for i, (account, entry) in enumerate(zip(settings.accounts, entries)):
        week, five = figures(entry, settings, now)
        tone = "warn" if high(week) or high(five) else "base"
        if i:
            words.append(("·", "base"))
        if not settings.is_default_account:
            words.extend((part, tone) for part in account.name.split())
        # A figure not known now is a dim ?, no alarm: the tool's answer says why.
        words.append(("?", "dim") if week is None else (f"{week}%", tone))
        if five is not None and settings.five_hour_from is not None and five >= settings.five_hour_from:
            words.extend([("(5h", tone), (f"{five}%)", tone)])
    return words


def _color(tone, line_color=None):
    """A tone's color: the warning color, a waiting question's, dim, or the line's own (None: the terminal's text
    color)."""
    if tone == "ask":
        return ASK if line_color != ASK else ASK_BESIDE
    return WARN if tone == "warn" else DIM if tone == "dim" else line_color


def _span(text, tone, line_color=None):
    color = _color(tone, line_color)
    if color is None:
        return text
    return {"type": "text", "props": {"color": color}, "children": [text]}


def _merge(segments):
    """Neighbouring segments of one tone as one span, so the tree stays small."""
    merged = []
    for text, tone in segments:
        if merged and merged[-1][1] == tone:
            merged[-1] = (merged[-1][0] + text, tone)
        else:
            merged.append((text, tone))
    return merged


PIECES = re.compile(r"[^\W_]+[\W_]*|[\W_]+")


def word_node(word, tone, line_color=None):
    """One usage word that Codex can't break: its text breaks after a hyphen or other punctuation, so a word with
    such a place is a row of pieces without gaps, and a row is never narrower than its pieces."""
    color = _color(tone, line_color)
    props = {"color": color} if color else None

    def text(piece):
        node = {"type": "text", "children": [piece]}
        if props:
            node["props"] = dict(props)
        return node
    pieces = PIECES.findall(word) or [word]
    if len(pieces) == 1:
        return text(word)
    return {"type": "row", "props": {"gap": 0, "wrap": "nowrap"}, "children": [text(p) for p in pieces]}


def aresx_row(job_parts, words, line_color=None):
    children = []
    if job_parts:
        children.append({"type": "text", "props": {"maxLines": 1},
                         "children": [_span(t, tone, line_color) for t, tone in _merge(job_parts)]})
    if words:
        children.append({"type": "row", "props": {"gap": 1, "wrap": "nowrap"},
                         "children": [word_node(w, tone, line_color) for w, tone in words]})
    if not children:
        return None
    return {"type": "row", "props": {"gap": 3, "wrap": "nowrap"}, "children": children}


def items_line(pairs):
    if not pairs:
        return None
    children = []
    for i, (text, color) in enumerate(pairs):
        if i:
            children.append(codex_items.SEPARATOR)
        children.append({"type": "text", "props": {"color": color}, "children": [text]} if color else text)
    return {"type": "text", "children": children}


def footer(lines):
    lines = [line for line in lines if line is not None]
    if not lines:
        return None
    return lines[0] if len(lines) == 1 else {"type": "col", "props": {"gap": 0}, "children": lines}


def measure(tree):
    """What Codex counts: the JSON's bytes, non-null nodes, depth (root at 0) and leaf text bytes."""
    nodes = depth = text = 0

    def walk(node, level):
        nonlocal nodes, depth, text
        if node is None:
            return
        nodes += 1
        depth = max(depth, level)
        if isinstance(node, str):
            text += len(node.encode("utf-8"))
            return
        for child in node.get("children") or []:
            walk(child, level + 1)
    walk(tree, 0)
    size = len(json.dumps(tree, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return {"bytes": size, "nodes": nodes, "depth": depth, "text": text}


def within_limits(tree):
    measured = measure(tree)
    return all(measured[k] <= LIMITS[k] for k in LIMITS)


def notes_for(settings_notes, jobs_view, has_rows=False):
    """The jobs part's notes as (text, tone): the settings' notes, a stale read, entries the read could not read.
    Said dim, never in the warning color: the jobs run on, only the news of them is late. Before rows a stale read
    says `no update for 40s` (the rows are as they stood then), alone `jobs: no update for 40s`."""
    notes = list(settings_notes)
    feed = jobs_view.value if jobs_view.state != WAITING else None
    if jobs_view.state == STALE:
        said = f"no update{'' if feed is not None else ' yet'} for {clock_text(jobs_view.age)}"
        notes.append((said if has_rows else f"jobs: {said}", "dim"))
    if feed is not None and feed.unreadable:
        notes.append((f"{feed.unreadable} job{'' if feed.unreadable == 1 else 's'} can't be read", "dim"))
    return notes


def where(state):
    """The snapshot's thread id and folder (either None)."""
    thread = state.get("thread") if isinstance(state.get("thread"), dict) else {}
    workspace = thread.get("workspace") if isinstance(thread.get("workspace"), dict) else {}
    return thread.get("id"), workspace.get("cwd")


def build(state, settings, jobs_view, held_usage, now, settings_notes=(), home=None, checkout=None,
          usage_overdue=False):
    """The footer's UI tree for one read, from held values only: the person's items, then the aresx row.

    `jobs_view` is the jobs read as background.View. A current read is drawn as now; while waiting for a fresh one
    (the first draws, or the first after jobs were not wanted for a while) no rows show; a stale read is drawn as it
    stood at that read (running times stop there) and says how old it is."""
    thread_id, cwd = where(state)
    own = items_line(codex_items.items(state, home, checkout))
    color = COLORS.get(settings.color)
    words = usage_words(held_usage, settings, now, usage_overdue) if settings.show_usage else []
    job_parts = []
    if settings.show_jobs:
        feed = jobs_view.value if jobs_view.state != WAITING else None
        at = now if jobs_view.state == CURRENT or feed is None else jobs_view.at
        rows = jobs.line_rows(feed, settings.which, thread_id, cwd, at)
        notes = notes_for(settings_notes, jobs_view, has_rows=bool(rows))
        for max_jobs in (MAX_JOBS, 5, 2, 1):
            job_parts = jobs_segments(rows, settings, at, notes, max_jobs)
            tree = footer([own, aresx_row(job_parts, words, color)])
            if within_limits(tree):
                return tree
    elif settings_notes:
        job_parts = jobs_segments([], settings, now, settings_notes)
    tree = footer([own, aresx_row(job_parts, words, color)])
    if within_limits(tree):
        return tree
    fallback = footer([own, {"type": "text", "children": ["aresx: too much to show"]}])
    return fallback if within_limits(fallback) else {"type": "text", "children": ["aresx: too much to show"]}


def settings_note(problems, file_name="codex-statusline.conf"):
    """The row's note for as long as settings can't be used: which, by name, and the file they are in. The tool's
    answer has the whole story."""
    if not problems:
        return None
    names = list(dict.fromkeys(p.name for p in problems))
    return f"aresx: {', '.join(names[:3])}{' ...' if len(names) > 3 else ''} unused (see {file_name})"
