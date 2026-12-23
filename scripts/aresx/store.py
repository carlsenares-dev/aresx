"""Private job records, command mailbox and per-turn accounting."""
from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import time
import uuid

from . import private, processes
from .private import atomic
from .processes import JobError

JOB_VERSION = 3
LABEL = r"[a-z0-9][a-z0-9-]{0,59}"
BUSY = {"starting", "running", "finishing"}
CODES = {"completed": 0, "failed": 1, "interrupted": 2, "stopped": 2}
# Token counts per turn. Input includes cached input; output includes reasoning.
FIELDS = ("input", "cached", "output", "reasoning")
AGENTS = ("codex", "claude")
# Seconds past its time that a question still counts as open. The server that asked it ends it within a second, so one
# that stays open longer has lost its server, and nobody would read an answer.
QUESTION_GRACE = 5
# What a question shows to whoever may answer it.
ASKED = ("number", "text", "time", "expires")


class EntryGone(JobError):
    pass


class Busy(JobError):
    pass


def tokens():
    return dict.fromkeys(FIELDS, 0)


def root():
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    path = Path(os.environ.get("ARESX_JOBS_DIR") or base / "aresx-jobs").expanduser().absolute()
    path = path.parent.resolve() / path.name
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    with private.directory(path) as fd:
        if os.fstat(fd).st_uid != os.getuid():
            raise JobError("Jobs folder has a different owner")
        os.fchmod(fd, 0o700)
    return path


def directory(label):
    if not re.fullmatch(LABEL, label):
        raise JobError("Use 1–60 lowercase letters, digits or hyphens. Start with a letter or digit.")
    path = root() / label
    if path.is_symlink():
        raise JobError(f"Job label is a symlink: {label}")
    return path


def stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def timestamp(seconds):
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def epoch(timestamp):
    return dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()


def encoded(data):
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def save(path, job):
    atomic(path / "job.json", encoded(job))


def load_record(stream):
    job = json.load(stream)
    if not isinstance(job, dict):
        raise JobError("Invalid job.json record")
    version = job.get("version", "missing")
    if type(version) is not int or version != JOB_VERSION:
        raise JobError(f"Unsupported job record version {version!r}. Expected {JOB_VERSION}.")
    return job


def read(path):
    try:
        with private.open_file(path / "job.json", "rb") as stream:
            return load_record(stream)
    except FileNotFoundError:
        if path.is_dir():
            raise JobError(f"Missing job.json for {path.name}") from None
        raise JobError(f"No job named {path.name}") from None


@contextmanager
def lock(base, timeout=None):
    with private.directory(base) as fd, locked(fd, timeout):
        if not os.path.samestat(os.fstat(fd), base.lstat()):
            raise EntryGone("Job directory changed while waiting for its lock")
        yield


@contextmanager
def locked(fd, timeout):
    if timeout is None:
        fcntl.flock(fd, fcntl.LOCK_EX)
    else:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Busy("Jobs folder is busy. Try again.") from None
                time.sleep(min(.025, remaining))
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


def append(path, entry):
    # All writers and prune hold the same lock. One write per JSON line.
    with private.open_file(path, "ab", buffering=0) as stream:
        stream.write(encoded(entry))


def event(path, job, kind, **data):
    job["last_activity"] = stamp()
    append(path / "events.jsonl", {"time": job["last_activity"], "type": kind, **data})


def message_state(path, job, message, state, reason=None):
    message.update(state=state, updated=stamp(), reason=reason)
    event(path, job, "message", message=message["number"], mode=message["mode"], state=state,
          reason=reason)


def request(path, job, action, text=None, options=None):
    req = {"number": len(job["requests"]) + 1, "run": len(job["runs"]), "action": action, "state": "queued",
           "message": None, "options": options or {}, "result": None}
    if text is not None:
        msg = {"number": len(job["messages"]) + 1, "time": stamp(), "mode": action,
               "text": text, "turn": None, "delivery": None}
        job["messages"].append(msg)
        req["message"] = msg["number"]
        message_state(path, job, msg, "queued")
    job["requests"].append(req)
    return req


def receipt(path, job, req, success, result):
    req.update(state="accepted" if success else "failed", result=result)
    if not success and req["message"]:
        msg = job["messages"][req["message"] - 1]
        if msg["state"] in ("queued", "held"):
            message_state(path, job, msg, "failed", result)


def open_questions(job):
    """The questions of the run that wait for an answer now, oldest first. Everything that acts on or shows an open
    question asks here. Records of jobs that never asked have no list."""
    run = job["runs"][-1] if job["runs"] else {}
    if run.get("proposal") or run.get("ended"):
        return []
    now = time.time()
    return [q for q in job.get("questions") or [] if q["state"] == "open" and q["run"] == len(job["runs"])
            and now <= epoch(q["expires"]) + QUESTION_GRACE]


def add_question(path, job, text):
    """Record a question of the current run. It waits as long as the run's `ask` says."""
    questions = job.setdefault("questions", [])
    now = time.time()
    question = {"number": len(questions) + 1, "run": len(job["runs"]), "time": timestamp(now), "text": text,
                "expires": timestamp(now + job["runs"][-1]["ask"]), "state": "open", "answer": None, "ended": None,
                "reason": None}
    questions.append(question)
    event(path, job, "question", number=question["number"], text=text)
    return question


def end_question(path, job, question, state, answer=None, reason=None):
    """Settle a question, unless something else has: the first to do so under the job's lock decides."""
    if question["state"] == "open":
        question.update(state=state, answer=answer, ended=stamp(), reason=reason)
        event(path, job, "question_ended", number=question["number"], state=state, answer=answer)


def withdraw_questions(path, job, stopped):
    """The run is over, so no answer reaches it any more."""
    for question in job.get("questions") or []:
        end_question(path, job, question, "withdrawn", reason="The run was stopped" if stopped else "The run ended")


def cancel_pending(path, job, reason):
    unknown = []
    run = len(job["runs"])
    for req in job["requests"]:
        if req.get("run") != run:
            continue
        msg = job["messages"][req["message"] - 1] if req["message"] else None
        if msg and msg.get("ack_pending"):
            job["token_gap"] = True
            unknown.append(req["number"])
            detail = f"Delivery unknown for request {req['number']}. {reason}"
            receipt(path, job, req, False, detail)
        elif req["state"] == "queued" or (msg and msg["state"] in ("queued", "held")):
            # A held message: the agent had it, and nothing says whether it started on it.
            receipt(path, job, req, False, reason)
    if unknown:
        noun = "request" if len(unknown) == 1 else "requests"
        return f"Delivery unknown for {noun} {', '.join(map(str, unknown))}. {reason}"


def end_turn(path, job, turn, outcome, error=None, ended=None, duration=None):
    turn.update(ended=ended or stamp(), outcome=outcome, error=error, posted=False)
    turn["duration"] = duration if duration is not None else round(max(0, epoch(turn["ended"]) - epoch(turn["started"])), 3)
    report = path / f"report-{turn['number']}.md"
    if not private.exists(report):
        atomic(report, b"")
    turn["report"] = str(report)
    event(path, job, "turn_ended", turn=turn["number"], outcome=outcome,
          tokens=turn["tokens"], report=str(report), error=error)


def end_active(path, job, outcome, error=None):
    for turn in job["turns"]:
        if turn["run"] == len(job["runs"]) and not turn["outcome"]:
            turn.update(history_pending=True, tokens_known=False)
            job["token_gap"] = True
            end_turn(path, job, turn, outcome, error)


def unposted(job):
    return any(t["outcome"] and not t["posted"] for t in job["turns"])


def ledger(path, job, *, required=False):
    pending = [t for t in job["turns"] if t["outcome"] and not t["posted"]]
    if not pending:
        return
    save(path, job)
    file = path.parent / "ledger.jsonl"
    try:
        with lock(path.parent, timeout=3 if required else 0):
            rows = []
            if private.exists(file):
                with private.open_file(file, "rb") as stream:
                    rows = [json.loads(line) for line in stream]
            turn_ids = {t["id"] for t in pending}
            keep = [row for row in rows if row["job_id"] != job["id"] or row["turn_id"] not in turn_ids]
            cutoff = time.time() - 400 * 86400
            for turn in pending:
                if epoch(turn["ended"]) >= cutoff:
                    row = {k: turn[k] for k in ("model", "effort", "sandbox", "duration", "outcome")}
                    keep.append(dict(row, **turn_tokens(turn), time=turn["ended"], label=path.name,
                                     lead=job["lead"], turn=turn["number"], job_id=job["id"], run=turn["run"],
                                     agent=job["agent"], turn_id=turn["id"], tokens_known=turn["tokens_known"]))
            atomic(file, b"".join(encoded(row) for row in keep))
            for turn in pending:
                turn["posted"] = True
    except Busy:
        if required:
            raise


def turn_tokens(turn):
    """What a turn counts for in every sum: its own tokens and those of the turns the agent then took by itself."""
    own = turn.get("own_tokens") or tokens()
    return {k: turn["tokens"][k] + own[k] for k in FIELDS}


def add_own_tokens(path, job, used):
    """Count a turn that the agent took by itself with the last one of ours. That is an earlier run's when this one has
    none yet: the agent then still dealt with what that run had left behind."""
    turn = run_turn(job, job["runs"][-1]) or next(reversed(job["turns"]), None)
    if turn:
        own = turn.get("own_tokens") or tokens()
        # Its row in the ledger is replaced, or first written when the turn ends.
        turn.update(own_tokens={k: own[k] + used[k] for k in FIELDS}, posted=False)
        ledger(path, job)


def run_turn(job, run):
    """The run's last turn to start, or None. A redirect runs before follow-ups queued earlier, so message order is
    not it."""
    number = job["runs"].index(run) + 1
    turns = [t for t in job["turns"] if t["run"] == number]
    return max(turns, key=lambda t: (t["started"], t["number"])) if turns else None


def run_report(job, run):
    turn = run_turn(job, run)
    return turn["report"] if turn else None


def report_file(path, turn):
    """A turn's report in the job's folder as it is now: the path recorded in the turn names the folder the job had
    when the turn ended, which a moved or copied job store no longer is."""
    return path / f"report-{turn['number']}.md"


def extend_report(path, turn, texts):
    """Add paragraphs to a turn's report, in one replacement of the file."""
    file = report_file(path, turn)
    report = b""
    if private.exists(file):
        with private.open_file(file, "rb") as stream:
            report = stream.read()
    atomic(file, b"\n".join([report] * bool(report) + [f"{text}\n".encode() for text in texts]))


def finish_run(path, job):
    runs = job.get("runs", [])
    if runs and not runs[-1]["ended"]:
        report = run_report(job, runs[-1])
        runs[-1].update(ended=stamp(), state=job["state"], error=job["error"], report=report)
        runs[-1].pop("waiting", None)
        withdraw_questions(path, job, job["state"] == "stopped")


def stop_file(path, job):
    # Scope the intent to an immutable job and run. Old intents cannot stop a resume.
    return path / f".stop-{uuid.UUID(job['id']).hex}-{len(job['runs'])}"


def stopping(path, job):
    return private.exists(stop_file(path, job))


def stopped(path, job):
    batch = job["runs"][-1]
    req = request(path, job, "stop")
    receipt(path, job, req, True, "Stopped")
    if batch["ended"]:
        # An idle stop updates the run's control state. Its terminal turn and
        # any uncertain delivery from that run have already been recorded.
        job["state"] = batch["state"] = "stopped"
    else:
        limit = batch.get("deadline_passed")
        reason = "Stopped at its time limit" if limit else "Stopped by lead"
        detail = cancel_pending(path, job, reason)
        end_active(path, job, "stopped")
        job.update(state="stopped", error=detail or (reason if limit else None), owner=None)
        finish_run(path, job)
    event(path, job, "idle", outcome="stopped")


def fail(path, job, reason, *, post=True):
    reason = cancel_pending(path, job, reason) or reason
    end_active(path, job, "failed", reason)
    event(path, job, "error", error=reason)
    job.update(state="failed", error=reason)
    finish_run(path, job)
    if post:
        ledger(path, job)
    save(path, job)


def run_key(job):
    return f"{uuid.UUID(job['id']).hex}-{len(job['runs'])}"


def is_current_run(job, run):
    """Whether `run`, a run's key (`run_key`, as `overview` prints it), names the job's current run. A bare run number
    is not enough: a job retired and started again under its label has a run 1 of its own."""
    return bool(job["runs"]) and run == run_key(job)


def write_proof(fd, key, boot_id, status):
    private.atomic_at(fd, ".clean-" + key, encoded(dict(key=key, boot=boot_id, status=status)))


def proof(path, job):
    try:
        with private.open_file(path / (".clean-" + run_key(job)), "rb") as stream:
            result = json.load(stream)
    except FileNotFoundError:
        return None
    if result["key"] != run_key(job) or result["boot"] != job["guardian"]["boot"]:
        raise JobError("Cleanup proof belongs to another run")
    return result


def finalize(path, job):
    if not job.get("guardian"):
        return
    result = proof(path, job)
    if not result:
        return
    job.update(guardian=None, owner=None)
    batch = job["runs"][-1]
    batch["cleanup_verified"] = True
    proposal = batch.get("proposal")
    if batch["ended"]:
        save(path, job)
        return
    if stopping(path, job):
        stopped(path, job)
    elif result["status"] != 0 or not proposal:
        fail(path, job, "Supervisor exited unexpectedly", post=False)
    elif proposal["state"] == "failed":
        fail(path, job, proposal["error"] or "Supervisor failed", post=False)
    else:
        job.update(state=proposal["state"], error=proposal["error"])
        finish_run(path, job)
        event(path, job, "idle", outcome=job["state"])
    save(path, job)


def guardian_gone(path, job):
    try:
        with private.open_file(path / (".guard-" + run_key(job)), "rb") as stream, locked(stream.fileno(), 0):
            return True
    except Busy:
        return False


def recover_lost_guardian(path, job, deadline=None):
    # Called outside record and ledger locks. A retained owner prevents retirement.
    guardian = job.get("guardian")
    if not guardian or processes.alive(guardian):
        return True
    key = run_key(job)
    with private.directory(path) as fd, private.open_at(fd, ".guard-" + key, "rb") as lifetime:
        try:
            with locked(lifetime.fileno(), 0):
                # A normally exiting guardian writes its proof before unlocking.
                try:
                    with private.open_at(fd, ".clean-" + key, "rb"):
                        return True
                except FileNotFoundError:
                    pass
                if guardian["boot"] == processes.boot():
                    if not processes.MAC:
                        return True
                    group = guardian["coalition"]
                    if not group or processes.coalition(os.getpid()) == group:
                        raise JobError("Cleanup requires the verified coalition of another job")
                    sweep_end = time.monotonic() + 3
                    if not processes.sweep_coalition(guardian, min(deadline, sweep_end) if deadline is not None else sweep_end):
                        if deadline is not None and time.monotonic() >= deadline:
                            return False
                        raise JobError("Worker coalition cleanup is still pending")
                write_proof(fd, key, guardian["boot"], None)
        except Busy:
            pass
    return True


def pending_idle_stop(path, job):
    return (job["state"] not in BUSY and job["state"] != "stopped"
            and job["runs"][-1].get("cleanup_verified") and stopping(path, job))


def recover(path, job, *, post=True):
    if job["guardian"]:
        if job["guardian"]["boot"] != processes.boot():
            recover_lost_guardian(path, job)  # reboot is positive evidence; no process sweep
        finalize(path, job)
        if (job["guardian"] and not processes.MAC and job["state"] != "failed"
                and guardian_gone(path, job) and not proof(path, job)):
            fail(path, job, "Guardian lost: cleanup unverified", post=False)
    elif job["state"] in BUSY:
        # Another holder of the record lock still sees the prelaunch record.
        # The launcher never reached save-and-GO.
        job["runs"][-1]["cleanup_verified"] = True
        if stopping(path, job):
            stopped(path, job)
            save(path, job)
        else:
            fail(path, job, "Supervisor launch did not commit", post=False)
    if pending_idle_stop(path, job):
        stopped(path, job)
        save(path, job)
    if post and unposted(job):
        ledger(path, job)
        save(path, job)
    return job


class JobView:
    """Reuse an immutable snapshot between atomic replacements of job.json."""
    def __init__(self, path):
        self.file = path / "job.json"
        self.stat = None
        self.job = None

    def read(self):
        try:
            stat = private.metadata(self.file)
        except FileNotFoundError:
            return read(self.file.parent)  # distinguish a missing label from corrupt metadata
        if self.stat != (stat.st_ino, stat.st_mtime_ns, stat.st_size):
            with private.open_file(self.file, "rb") as stream:
                stat = os.fstat(stream.fileno())
                self.job = load_record(stream)
            self.stat = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        return self.job


def needs_recovery(path, job):
    if job["guardian"]:
        return (unposted(job) or private.exists(path / (".clean-" + run_key(job))) or
                (job["state"] in BUSY and not processes.alive(job["guardian"])))
    return unposted(job) or job["state"] in BUSY or pending_idle_stop(path, job)


@dataclass(frozen=True)
class Entry:
    path: Path
    dev: int
    ino: int

    def verify(self):
        try:
            st = self.path.lstat()
        except FileNotFoundError:
            raise EntryGone(self.path.name) from None
        if (st.st_dev, st.st_ino) != (self.dev, self.ino):
            raise EntryGone(self.path.name)

    @contextmanager
    def open(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            self.verify()
            raise
        try:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != (self.dev, self.ino):
                raise EntryGone(self.path.name)
            yield fd
        finally:
            os.close(fd)

    def read(self, fd):
        self.verify()
        try:
            with private.open_at(fd, "job.json", "rb") as f:
                job = load_record(f)
        except ValueError as exc:
            self.verify()
            raise JobError(f"Invalid job.json for {self.path.name}: {exc}") from None
        except FileNotFoundError:
            self.verify()
            raise JobError(f"Missing job.json for {self.path.name}") from None
        self.verify()
        return job


def snapshot_entry(entry, require_post=False):
    with entry.open() as fd:
        job = entry.read(fd)
        try:
            if job.get("guardian"):
                recover_lost_guardian(entry.path, job)
            if needs_recovery(entry.path, job):
                with locked(fd, 3):
                    job = entry.read(fd)
                    recover(entry.path, job, post=False)
                    if unposted(job):
                        ledger(entry.path, job, required=require_post)
                        save(entry.path, job)
        except (JobError, OSError):
            entry.verify()
            raise
        entry.verify()
    return job


def snapshot(path, view=None, expected=None, deadline=None):
    job = view.read() if view is not None else read(path)
    if expected and job["id"] != expected:
        raise JobError("The original job was retired")
    if job["guardian"] and not recover_lost_guardian(path, job, deadline):
        raise Busy("Worker coalition cleanup is still pending")
    if needs_recovery(path, job):
        timeout = 3 if deadline is None else max(0, min(3, deadline - time.monotonic()))
        with lock(path, timeout=timeout):
            current = read(path)
            if current["id"] != job["id"]:
                raise JobError("The original job was retired")
            return recover(path, current)
    return job


def caller():
    """The agent session that runs this command, as its environment names it, so a display can show its own jobs."""
    names = {"claude_session": "CLAUDE_CODE_SESSION_ID", "codex_thread": "CODEX_THREAD_ID"}
    return {key: os.environ[name] for key, name in names.items() if os.environ.get(name)}


def new(agent, label, lead, worktree, model, effort, sandbox, **extra):
    now = stamp()
    return dict(version=JOB_VERSION, id=uuid.uuid4().hex, agent=agent, label=label, lead=lead, worktree=worktree,
                model=model, effort=effort, sandbox=sandbox, state="starting", started=now,
                last_activity=now, thread_id=None, session_file=None, messages=[], requests=[], runs=[],
                turns=[], owner=None, guardian=None, error=None,
                token_total=tokens(), **extra)


def sum_tokens(turns):
    counts = [turn_tokens(turn) for turn in turns]
    return {k: sum(count[k] for count in counts) for k in FIELDS}


def summary(job):
    row = {k: job[k] for k in ("label", "agent", "lead", "state", "model", "effort", "sandbox",
                               "started", "last_activity")}
    row["asks"] = len(open_questions(job))
    row["quiet"] = (job["state"] in BUSY and not row["asks"]
                    and time.time() - epoch(job["last_activity"]) >= 1200)
    row["tokens"] = sum_tokens(job["turns"])
    return row


def run_tokens(job):
    """The current run's tokens alone (a continued job's earlier runs left out)."""
    return sum_tokens(t for t in job["turns"] if t.get("run") == len(job["runs"]))


@contextmanager
def edit(path, **lock_options):
    with lock(path, **lock_options):
        job = read(path)
        yield job
        save(path, job)
