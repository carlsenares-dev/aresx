"""What a jobs display reads: running jobs and reviews, and the ones that ended a short while ago, in one call."""
import json
from pathlib import Path
import time

from . import claude, codex, private, reviews, store
from .processes import JobError
from .queries import live_entries

AGENTS = {"codex": codex, "claude": claude}
VERSION = 1


def overview(within):
    """Jobs of every lead and reviews that run, or ended in the last `within` seconds. A job or record that can't be
    read is named in `errors` and left out, so one broken entry never blanks a display."""
    now = time.time()
    errors = []
    records = []
    for record in reviews.read_all(errors):
        try:
            if recent(record, now, within):
                strict(record)
                records.append(record)
        except Exception as exc:  # a record that passed the checks and still can't be read: name it, show the rest
            errors.append(f".reviews/{record.get('id')}.json: {exc!r}")
    jobs = []
    for entry in live_entries(store.root(), errors):
        try:
            row = job_row(entry.path, snapshot(entry))
            if recent(row, now, within):
                row["review"] = next((r["id"] for r in records if row["label"].startswith(r["id"] + "-")), None)
                strict(row)
                jobs.append(row)
        except store.EntryGone:
            continue
        except Exception as exc:  # any fault of one record: name it, show the rest
            errors.append(f"{entry.path.name}: {exc!r}")
    return {"version": VERSION, "now": store.timestamp(now), "within": within, "jobs": jobs,
            "reviews": records, "errors": errors}


def strict(row):
    """Raises ValueError for a row strict JSON can't carry: a number such as 1e400 reads back as infinity, which
    Python would print as `Infinity` and a display's JSON parser refuses, blanking every row with it."""
    json.dumps(row, allow_nan=False)


def snapshot(entry):
    try:
        return store.snapshot_entry(entry)
    except store.Busy:
        # Another command holds the record while it recovers it: show the record as it stands.
        with entry.open() as fd:
            return entry.read(fd)


def recent(row, now, within):
    return row["ended"] is None or store.epoch(row["ended"]) >= now - within


def job_row(path, job):
    """The job as a display shows it: its current run's start, tokens and report (a continued job's earlier runs
    are not what runs now), with the run's key, so an action on it can name the run it means. `asks` is the oldest
    question that waits for an answer, with the number of open ones, or None."""
    row = store.summary(job)
    asked = store.open_questions(job)
    busy = job["state"] in store.BUSY
    last = job["runs"][-1] if job["runs"] else None
    row.update(ended=None if busy else (last or {}).get("ended") or job["last_activity"], error=job.get("error"),
               worktree=job["worktree"], caller=job.get("caller") or {}, report=None, resume=None,
               run=len(job["runs"]), run_key=store.run_key(job) if last else None,
               run_started=(last or {}).get("started") or job["started"], run_tokens=store.run_tokens(job),
               asks=dict({k: asked[0][k] for k in store.ASKED}, count=len(asked)) if asked else None)
    if not busy:
        turn = store.run_turn(job, last) if last else None
        if turn and turn.get("report"):
            # Where the CLI's report reader finds it: in the job's folder, not at the path the turn recorded.
            report = store.report_file(path, turn)
            if written(report):
                row["report"] = str(report)
        if job.get("thread_id"):
            try:
                row["resume"] = AGENTS[job["agent"]].resume_command(job)
            except JobError:
                pass  # the agent's program is not installed here
    return row


def written(report):
    try:
        return private.metadata(Path(report)).st_size > 0
    except OSError:
        return False
