"""The jobs a Codex session shows: the overview's records as rows, which of them belong to the session, in order.

The same rules as the Claude side (display/feed.ts): a job's current run, a review's stage, ended ones for a
minute, a failed one first, then the ones that wait for an answer. A row's `session` is the Codex thread that
started it (`caller.codex_thread`, from `CODEX_THREAD_ID`), which is the status-line snapshot's `thread.id`.
"""
from dataclasses import dataclass, replace

from .. import overview, store

LINGER = 60
"""Seconds an ended job stays on the row ("done", or "failed" first in the warning color)."""
WITHIN = 120
"""How far back the overview looks: more than LINGER, so a job ended a moment before a slow read still shows."""

JOB_OUTCOMES = {"starting": "running", "running": "running", "finishing": "running", "completed": "done",
                "failed": "failed", "interrupted": "stopped", "stopped": "stopped"}
REVIEW_OUTCOMES = {"running": ("running", "running"), "complete": ("done", "done"), "partial": ("failed", "partial"),
                   "crashed": ("failed", "failed"), "interrupted": ("stopped", "stopped"),
                   "stopped": ("stopped", "stopped")}


@dataclass(frozen=True)
class Question:
    """The question a job waits for an answer to: when it was asked and until when it waits. Its text is left out: the
    row has no room for it, and a model wrote it."""
    asked: float
    expires: float


@dataclass(frozen=True)
class Row:
    key: str
    family: str
    name: str
    outcome: str
    word: str
    started: float
    ended: object
    tokens: object
    stage: object
    session: object
    folder: object
    asks: object = None


@dataclass(frozen=True)
class Feed:
    """One jobs read: its rows and the entries it could not read. When it began is its Background's `at`."""
    rows: tuple
    unreadable: int


def _text(value):
    return value if isinstance(value, str) and value else None


def _count(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else 0


def _time(value):
    try:
        return store.epoch(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _caller(record):
    caller = record.get("caller")
    return _text(caller.get("codex_thread")) if isinstance(caller, dict) else None


def _question(value):
    """A job's `asks`; None for none and for one that can't be read."""
    if not isinstance(value, dict):
        return None
    asked, expires = _time(value.get("time")), _time(value.get("expires"))
    return None if asked is None or expires is None else Question(asked, expires)


def job_row(job):
    label, started = _text(job.get("label")), _time(job.get("run_started"))
    if not label or started is None or job.get("agent") not in ("codex", "claude"):
        return None
    state = str(job.get("state"))
    outcome = JOB_OUTCOMES.get(state, "stopped")
    tokens = job.get("run_tokens")
    word = "finishing" if state == "finishing" else {"done": "done", "running": "running"}.get(outcome, state)
    return Row(key=f"job:{label}", family=job["agent"], name=label, outcome=outcome, word=word, started=started,
               ended=None if outcome == "running" else _time(job.get("ended")),
               tokens=_count(tokens.get("input")) + _count(tokens.get("output")) if isinstance(tokens, dict) else None,
               stage=None, session=_caller(job), folder=_text(job.get("worktree")),
               asks=_question(job.get("asks")) if word == "running" else None)


def _fraction(value):
    return f"{_count(value.get('done'))}/{_count(value.get('total'))}" if isinstance(value, dict) else "?"


def review_row(review):
    rid, started = _text(review.get("id")), _time(review.get("started"))
    if not rid or started is None:
        return None
    outcome, word = REVIEW_OUTCOMES.get(str(review.get("state")), ("stopped", str(review.get("state"))))
    stage = None
    if outcome == "running":
        stage = (f"checking {_fraction(review.get('checks'))}" if review.get("phase") == "checking"
                 else f"finders {_fraction(review.get('finders'))}")
    return Row(key=f"review:{rid}", family="review", name=_text(review.get("name")) or rid, outcome=outcome,
               word=word, started=started, ended=None if outcome == "running" else _time(review.get("ended")),
               tokens=None, stage=stage, session=_caller(review), folder=_text(review.get("repo")))


def rows_of(data):
    """The rows of one overview; a review's own jobs are left out (the review's row stands for them)."""
    rows = []
    for job in data.get("jobs") or []:
        if isinstance(job, dict) and not job.get("review"):
            row = job_row(job)
            if row:
                rows.append(row)
    for review in data.get("reviews") or []:
        row = review_row(review) if isinstance(review, dict) else None
        if row:
            rows.append(row)
    return tuple(rows)


def read():
    """One jobs read, in this process. Its time is when its Background run began, so a slow read never looks
    young."""
    data = overview.overview(WITHIN)
    errors = [e for e in data.get("errors") or [] if isinstance(e, str)]
    return Feed(rows=rows_of(data), unreadable=len(errors))


def in_scope(row, which, thread_id, cwd):
    """Whether a row belongs to what the person chose to see: this session's jobs, this folder's, or all."""
    if which == "all":
        return True
    if which == "this session":
        return row.session is not None and row.session == thread_id
    cwd = (cwd or "").rstrip("/")
    return bool(cwd) and bool(row.folder) and (row.folder == cwd or row.folder.startswith(cwd + "/"))


def _within(row, now, seconds):
    return row.ended is None or now - row.ended < seconds


def _standing(row, now):
    """The row as it stands at `now`: a question past its time waits no longer, whatever the last read says."""
    return replace(row, asks=None) if row.asks and now >= row.asks.expires else row


def line_rows(feed, which, thread_id, cwd, now):
    """What runs, and what ended in the last minute: failed first, then what waits for an answer (the longest
    first), then running (oldest first), then ended (newest first)."""
    if feed is None:
        return []
    rows = [_standing(r, now) for r in feed.rows
            if in_scope(r, which, thread_id, cwd) and _within(r, now, LINGER)]

    def order(r):
        if r.outcome == "failed":
            return 0, -(r.ended or 0)
        if r.asks:
            return 1, r.asks.asked
        return (2, r.started) if r.outcome == "running" else (3, -(r.ended or 0))
    return sorted(rows, key=order)
