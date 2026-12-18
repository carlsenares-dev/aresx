"""Live records of reviews for job displays: review-verify keeps one per run, `overview` reads them.

A record lives in the jobs folder under .reviews/<id>.json, the id being the run's codex-job label prefix, so the
review's own Codex jobs (labelled <id>-f1, <id>-v2, ...) can be told apart from other jobs.
"""
from contextlib import suppress
import json
import os
import re
import signal
import threading
import time

from . import private, processes, store
from .processes import JobError

VERSION = 1
ID = re.compile(r"rv-[a-z0-9-]{1,100}")
RECENT_LINES = 4  # the run log's last lines, for a display that opens the review
KEEP_SECONDS = 7 * 86400  # a record that ended (or was last written) longer ago goes at the next review's start


def folder():
    path = store.root() / ".reviews"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


class Progress:
    """One review's record, rewritten whenever its phase, counts or log change.

    The record is for displays only: no failure in making or writing it may stop or break the review. The first
    error, whatever it is, is kept in `error`, and the record is no longer written."""

    def __init__(self, plan, lead, finders):
        self.lock = threading.Lock()
        self.error = None
        self.file = None
        self.record = None
        try:
            # Boot, pid and start time: the coalition is left out (see `running`).
            process = {k: v for k, v in processes.identity().items() if k != "coalition"}
        except Exception as exc:
            # Without it a display can't tell a live review from a dead one: write no record at all.
            self.error = f"can't identify this process: {exc!r}"
            return
        try:
            self.record = dict(version=VERSION, id=plan["label_prefix"], name=plan["repo_name"], repo=plan["repo"],
                               what=plan["what"], folder=plan["folder"], lead=lead, caller=store.caller(),
                               process=process, started=store.stamp(), ended=None, state="running",
                               phase="finders", finders={"total": finders, "done": 0},
                               checks={"total": 0, "done": 0}, report=None, recent=[])
        except Exception as exc:
            self.error = f"can't make the record: {exc!r}"

    def update(self, line=None, done=None, **changes):
        """Add a log line, count one more finished finder or check (`done`: "finders" or "checks"), set fields."""
        with self.lock:
            if self.error is not None or self.record is None:
                return
            try:
                if line is not None:
                    self.record["recent"] = [*self.record["recent"], line][-RECENT_LINES:]
                if done is not None:
                    self.record[done] = dict(self.record[done], done=self.record[done]["done"] + 1)
                self.record.update(changes)
                if self.file is None:
                    self.file = folder() / (self.record["id"] + ".json")
                    with suppress(Exception):  # old records stay a while longer; this one is still written
                        remove_old(time.time())
                private.atomic(self.file, store.encoded(self.record))
            except Exception as exc:
                self.error = str(exc) or type(exc).__name__


def remove_old(now):
    """Delete the records of reviews that ended over KEEP_SECONDS ago (by their own word, else by the file's age)."""
    with private.directory(folder()) as fd:
        for name in os.listdir(fd):
            if not name.endswith(".json") or not ID.fullmatch(name[:-5]):
                continue
            try:
                when = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime
                with suppress(OSError, ValueError, TypeError, AttributeError, KeyError):
                    when = store.epoch(load(fd, name)[0]["ended"])
                if when < now - KEEP_SECONDS:
                    os.unlink(name, dir_fd=fd)
            except OSError:
                continue


def load(fd, name):
    with private.open_at(fd, name, "rb") as stream:
        return json.load(stream), os.fstat(stream.fileno()).st_mtime


STATES = {"running", "complete", "partial", "crashed", "interrupted", "stopped"}


def is_time(value):
    try:
        store.epoch(value)
        return True
    except (TypeError, ValueError, AttributeError):
        return False


def running(process):
    """Whether the review's process still runs: this boot, and its pid still the process that started at `start`.

    A review's identity leaves out the macOS coalition a job's guardian is also checked by: a lookup of it that
    fails (at the start or now) would show a running review as stopped, and make it impossible to stop. A pid with
    the same start time in the same boot is the same process, and the signal itself is checked against the process's
    identity in the kernel (`processes.checked_kill`)."""
    if not isinstance(process, dict) or process.get("boot") != processes.boot():
        return False
    current = processes.info(process["pid"])
    return bool(current and current[1] == process["start"])


def checked(record, mtime):
    """The record as a display may trust it, or None: every field a display reads is there and of its kind. A
    running review whose process is gone shows as stopped."""
    if not (isinstance(record, dict) and record.get("version") == VERSION and isinstance(record.get("id"), str)
            and ID.fullmatch(record["id"]) and isinstance(record.get("state"), str) and record["state"] in STATES
            and is_time(record.get("started"))
            and "ended" in record and (record["ended"] is None or is_time(record["ended"]))):
        return None
    record = dict(record)
    if record["state"] == "running":
        try:
            is_running = running(record.get("process"))
        except (KeyError, TypeError, ValueError, OSError):
            is_running = False
        if not is_running:
            record.update(state="stopped", ended=store.timestamp(mtime),
                          error="review-verify ended before it finished its report")
    return record


def read_all(errors):
    """Every record in the folder, each checked; a file that can't be read is named in `errors` and left out, and so
    is a record whose id is not its file's name: `stop` opens a review's record by its id and refuses such a record,
    so a display never shows a review its Stop can't reach, or one whose Stop would reach another review."""
    records = []
    base = store.root() / ".reviews"
    if not base.is_dir():
        return records
    with private.directory(base) as fd:
        for name in sorted(os.listdir(fd)):
            if not name.endswith(".json") or not ID.fullmatch(name[:-5]):
                continue
            try:
                record = checked(*load(fd, name))
            except FileNotFoundError:
                continue
            except Exception as exc:  # any fault of one record: name it, show the rest
                errors.append(f".reviews/{name}: {exc!r}")
                continue
            if record is None:
                errors.append(f".reviews/{name}: not a review record")
            elif record["id"] != name[:-5]:
                errors.append(f".reviews/{name}: names another review ({record['id']})")
            else:
                records.append(record)
    return records


def stop(review_id):
    """Ask a running review to stop, as Ctrl-C does: it stops its agents and still writes its report.

    The signal goes only to the process the record names, while it is still that process (boot and start time,
    checked again by the kernel as it signals), and only when the record is the asked review's own."""
    if not ID.fullmatch(review_id):
        raise JobError(f"No review called {review_id}")
    try:
        with private.directory(folder()) as fd:
            record = checked(*load(fd, review_id + ".json"))
    except FileNotFoundError:
        raise JobError(f"No review called {review_id}") from None
    except ValueError as exc:
        raise JobError(f"Cannot read the record of {review_id}: {exc}") from None
    if record is None:
        raise JobError(f"Cannot read the record of {review_id}: not a review record")
    if record["id"] != review_id:
        raise JobError(f"The record of {review_id} names another review ({record['id']}); nothing was stopped")
    if record["state"] != "running":
        raise JobError(f"Review {review_id} is not running")
    process = record["process"]
    if not processes.checked_kill(process["pid"], process["start"], None, signal.SIGTERM):
        raise JobError(f"Review {review_id} is not running")
