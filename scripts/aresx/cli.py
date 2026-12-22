"""Command line entry points for leads and watchers."""
import argparse
import asyncio
from collections import deque
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from . import claude, codex, overview, private, processes, protocol, queries, store, terminal, worker
from .processes import JobError

AGENTS = {"codex": codex, "claude": claude}

MODES = ("read-only", "workspace-write", "danger-full-access")
# Initialize, up to two model/list pages, thread start or resume, and turn/start.
STARTUP_ACK_TIMEOUT = 4 * protocol.START_TIMEOUT + protocol.THREAD_TIMEOUT
CONTROL_ACK_TIMEOUT = 40
WAIT_ACK_TIMEOUT = 5  # With --wait, hand off to the run waiter after this window.
# How long `stop --run` waits for the job's record lock (a launch holds it) before it refuses and writes nothing.
STOP_LOCK_TIMEOUT = 3
# The states in which a run can still be stopped: "finishing" has sealed its outcome, which a stop must not replace.
STOPPABLE = ("starting", "running")


def arguments(argv, kind="codex"):
    agent = AGENTS[kind]
    p = argparse.ArgumentParser(prog=f"{kind}-job", description=f"Control {agent.NAME} jobs on macOS and Linux. "
                                "On Windows, run it inside WSL2. One job store holds Codex and Claude jobs.")
    sub = p.add_subparsers(dest="action", required=True)

    def command(name, help, label=True):
        c = sub.add_parser(name, help=help, description=help)
        if label:
            c.add_argument("label")
        return c

    def turn(c, first=False):
        default = agent.model_from_env() if first else None
        c.add_argument("-m", "--model", default=default,
                       help="override the default model" if first else "override the job's model")
        c.add_argument("--effort")
        c.add_argument("-s", "--sandbox", choices=MODES, help="default workspace-write" if first else None)
        c.add_argument("--time-limit", type=float, metavar="SECONDS",
                       help="stop the job's run (this turn and its queue) if it is still going after SECONDS")
        if kind == "claude":
            c.add_argument("--background-wait", type=float, metavar="SECONDS", default=worker.BACKGROUND_WAIT,
                           help="how long the run waits for what Claude left running in the background, counted from "
                           "the last turn, the last task that started or ended, or a subagent's last step (default "
                           "%(default)s, 0: end at once)")
        c.add_argument("--wait", action="store_true", help="wait for the turn and queued follow-ups")

    start = command("start", "Start a job from a brief, prompt or standard input.")
    turn(start, True)
    start.add_argument("-C", dest="worktree", required=True, metavar="DIR")
    source = start.add_mutually_exclusive_group(required=True)
    source.add_argument("--brief", metavar="FILE", type=Path)
    source.add_argument("--prompt")
    source.add_argument("-", dest="stdin", action="store_true", help="read the prompt from stdin")
    start.add_argument("--add-dir", action="append", default=[], metavar="DIR")
    start.add_argument("--lead")
    if kind == "codex":
        start.add_argument("-c", dest="config", action="append", default=[], metavar="KEY=VALUE")
        start.add_argument("-p", "--profile")
        start.add_argument("-a", "--ask-for-approval", "--approval-policy", default="never",
                           metavar="never", help="jobs support only never")
    else:
        start.set_defaults(config=[], profile=None, ask_for_approval="never")

    send = command("send", "Steer the active turn or start a turn on an idle job.")
    send.add_argument("text", nargs="?")
    send.add_argument("--file", type=Path)
    send.add_argument("--after", action="store_true", help="queue a separate turn")
    command("redirect", "Interrupt, then start a turn with new instructions.").add_argument("text")
    command("interrupt", "Interrupt the current turn.")
    stop = command("stop", "Stop the worker and its descendants, and drop queued messages.")
    for c in (send, stop):
        # A display acts on the run it shows: a run that ended since is left alone, and send starts none.
        c.add_argument("--run", metavar="KEY", help="act only while KEY (a run's key, as overview prints it) "
                       "names the job's current run and that run is still running")
    cont = command("continue", "Reopen an idle or stopped job.")
    cont.add_argument("text", nargs="?", default="Continue the work.")
    turn(cont)
    wait = command("wait", "Wait for the current turn and queued follow-ups.")
    wait.add_argument("--timeout", type=float, metavar="SECONDS")
    listing = command("list", "List this lead's jobs.", False)
    scope = listing.add_mutually_exclusive_group()
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--lead")
    listing.add_argument("--running", action="store_true")
    listing.add_argument("--since", metavar="7d")
    status = command("status", "Read the full job record.")
    logs = command("logs", "Read job progress.")
    logs.add_argument("--tail", type=int)
    logs.add_argument("--follow", action="store_true")
    report = command("report", "Read the final agent message.")
    report.add_argument("--turn", type=int)
    usage = command("usage", f"Read {'Codex limits and ' if kind == 'codex' else ''}per-turn token use "
                    f"of {agent.NAME} jobs.", False)
    usage.add_argument("--since", metavar="7d")
    usage.add_argument("--by", choices=("job", "lead", "model"), default="job")
    usage.add_argument("--limits-only", action="store_true",
                       help="read only the limits and leave the job store alone (for displays that poll them)")
    view = command("overview", "Jobs and reviews for a display: those running and those that ended in the last "
                   "--within seconds, of every lead.", False)
    view.add_argument("--within", type=float, default=3600, metavar="SECONDS")
    for c in (wait, listing, status, usage, logs, report, view):
        c.add_argument("--json", action="store_true", help="print machine-readable JSON")
    command("prune", "Remove expired history.", False).add_argument("--dry-run", action="store_true")
    command("doctor", "Check the installation.", False).add_argument(
        "--live", action="store_true", help=f"exercise one real job using {agent.NAME} allowance")
    if argv and argv[0] in sub.choices:
        selected = sub.choices[argv[0]]
        selected.set_defaults(action=argv[0])
        return selected.parse_intermixed_args(argv[1:])
    return p.parse_args(argv)


def lead(explicit, kind=None):
    name = explicit if explicit is not None else (os.environ.get("ARESX_LEAD") or "local")
    if not re.fullmatch(r"[a-z0-9-]{1,60}", name):
        raise JobError("Lead names need 1 to 60 lowercase letters, digits or hyphens")
    return name


def existing_dir(text):
    path = Path(text).expanduser().resolve()
    if not path.is_dir():
        raise JobError(f"No such directory: {path}")
    return str(path)


def check_text(text):
    if not text or not text.strip():
        raise JobError("Supply a non-empty message")
    return text


def time_limit(args):
    limit = getattr(args, "time_limit", None)
    if limit is not None and (not math.isfinite(limit) or limit <= 0):
        raise JobError("The time limit must be a positive number of seconds")
    return limit


def background_wait(args):
    wait = getattr(args, "background_wait", None)
    if wait is not None and (not math.isfinite(wait) or wait < 0):
        raise JobError("The background wait must be zero or a positive number of seconds")
    return wait


def prepare_run(job, limit=None, background=None):
    job.update(state="starting", error=None, owner=None, guardian=None)
    job["runs"].append({"started": store.stamp(), "ended": None})
    if limit is not None:
        job["runs"][-1]["deadline"] = time.time() + limit  # the supervisor stops the run then
    if background is not None:
        job["runs"][-1]["background_wait"] = background
    req = job["requests"][-1]
    req["run"] = len(job["runs"])
    if req["message"]:
        job["messages"][req["message"] - 1]["run"] = req["run"]


def begin(path, job, deadline=None):
    try:
        processes.clean_services(path)
        env = AGENTS[job["agent"]].environment()
        env["ARESX_AGENT_UMASK"] = str(processes.agent_umask)
        with processes.prepare_launch(path, store.run_key(job), env, deadline) as (guardian, owner, commit):
            job.update(owner=owner, guardian=guardian)
            store.save(path, job)
            commit()
    except Exception as exc:
        if not job.get("guardian"):
            job["runs"][-1]["cleanup_verified"] = True  # never passed the startup gate
            store.fail(path, job, str(exc))
        raise


def start(args, kind="codex"):
    processes.eligible()
    path = store.directory(args.label)
    AGENTS[kind].check_options(args.model, args.effort)
    limit, background = time_limit(args), background_wait(args)
    if args.ask_for_approval != "never":
        raise JobError("Jobs support only approval policy never")
    for pair in args.config:
        key, sep, val = pair.partition("=")
        if not sep or not key.strip():
            raise JobError("Use -c key=value")
        if key.strip().strip('"\'') == "approval_policy" and val.strip().strip('"\'') != "never":
            raise JobError("Jobs support only approval policy never")
    if args.profile and not re.fullmatch(r"[A-Za-z0-9_-]+", args.profile):
        raise JobError("Invalid Codex profile name")
    sandbox = args.sandbox or "workspace-write"
    permissions = codex.profile_name(args.config)
    if permissions is not None:
        # The Codex permission profile decides what the job may read and write; an -s mode would replace it.
        if args.sandbox or not re.fullmatch(r"[A-Za-z0-9:_.-]+", permissions):
            raise JobError("Use either -s or -c default_permissions=NAME (a valid profile name)")
        sandbox = codex.PROFILE + permissions
    job = store.new(kind, args.label, lead(args.lead, kind), existing_dir(args.worktree), args.model, args.effort,
                    sandbox, add_dirs=[existing_dir(p) for p in args.add_dir], config=args.config,
                    profile=args.profile, brief=None, caller=store.caller(), agent_home=AGENTS[kind].home())
    job["defaults"] = {k: job[k] for k in ("model", "effort", "sandbox")}
    if args.brief:
        file = args.brief.expanduser().resolve()
        raw = file.read_bytes()
        text = raw.decode("utf-8")
        job["brief"] = dict(original=str(file), copy=str(path / "brief.md"),
                            sha256=hashlib.sha256(raw).hexdigest())
    else:
        text = sys.stdin.read() if args.stdin else args.prompt
    check_text(text)
    staging = Path(tempfile.mkdtemp(prefix=".start-", dir=path.parent))
    try:
        with store.lock(staging):
            if path.exists() or path.is_symlink():
                raise JobError(f"{path.name} is taken. Use continue or choose a new label.")
            if args.brief:
                store.atomic(staging / "brief.md", raw)
            req = store.request(staging, job, "start", text)
            prepare_run(job, limit, background)
            store.save(staging, job)
            try:
                staging.rename(path)
            except OSError as exc:
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                    raise JobError(f"{path.name} is taken. Use continue or choose a new label.") from None
                raise
            begin(path, job)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    timeout = WAIT_ACK_TIMEOUT if args.wait else STARTUP_ACK_TIMEOUT
    return acknowledge(path, job["id"], req["number"], args.wait, timeout)


@contextmanager
def command_lock(path, deadline):
    try:
        with store.lock(path, timeout=max(0, deadline - time.monotonic())):
            yield
    except store.Busy:
        raise JobError("Job is busy. Command was not recorded.") from None


def submit(args):
    path = store.directory(args.label)
    action = args.action
    if action == "stop":
        return stop_job(path, args.run)
    text = getattr(args, "text", None)
    opts = {k: getattr(args, k) for k in ("model", "effort", "sandbox") if getattr(args, k, None)}
    if action == "send":
        if (args.file is None) == (text is None):
            raise JobError("Supply text or --file FILE")
        text = args.file.read_text(encoding="utf-8") if args.file is not None else text
        if args.after:
            action = "after"
    if text is not None:
        check_text(text)
    limit, background = time_limit(args), background_wait(args)
    original = store.read(path)
    wait = getattr(args, "wait", False)
    if wait:
        timeout = WAIT_ACK_TIMEOUT
    elif action == "continue":
        timeout = STARTUP_ACK_TIMEOUT
    else:
        timeout = CONTROL_ACK_TIMEOUT
    deadline = time.monotonic() + timeout
    while True:
        current = store.read(path)
        same_job(current, original["id"])
        store.recover_lost_guardian(path, current)
        if current["state"] == "finishing":
            time.sleep(.025)
        with command_lock(path, deadline):
            job = store.read(path)
            if job["id"] != original["id"]:
                raise JobError("The original job was retired before the command was recorded")
            AGENTS[job["agent"]].check_options(opts.get("model"), opts.get("effort"))
            store.recover(path, job)
            if job["state"] == "finishing":
                if time.monotonic() >= deadline:
                    raise JobError("Run is finishing. Command was not recorded.")
                continue
            busy = job["state"] in store.BUSY
            if getattr(args, "run", None) is not None and not (busy and store.is_current_run(job, args.run)):
                raise JobError(f"Run {args.run} of {path.name} is no longer running; nothing was sent")
            if job.get("guardian") and not busy:
                raise JobError(job["error"] or "cleanup unverified")
            if not busy and action != "interrupt" and (action == "continue" or job["state"] != "stopped"):
                processes.eligible()
            if time.monotonic() >= deadline:
                raise JobError("Control deadline expired. Command was not recorded.")
            req = store.request(path, job, action, text, opts)
            problem = None
            if action == "interrupt" and not busy:
                problem = "No turn is running"
            elif action == "continue" and busy:
                problem = "A turn is running. Use send or redirect."
            elif action != "continue" and (store.stopping(path, job) or job["state"] == "stopped"):
                problem = "Job is stopping or stopped. Use continue to reopen it."
            if problem:
                store.receipt(path, job, req, False, problem)
                store.save(path, job)
                raise JobError(problem)
            if not busy:
                prepare_run(job, limit, background)
            store.save(path, job)
            if not busy:
                begin(path, job, deadline)
            break
    return acknowledge(path, job["id"], req["number"], wait, max(0, deadline - time.monotonic()))


def acknowledge(path, job_id, number, wait, timeout):
    end = time.monotonic() + timeout
    view = store.JobView(path)
    while True:
        job = store.snapshot(path, view, expected=job_id)
        req = job["requests"][number - 1]
        if req["state"] == "failed":
            if wait and req.get("run"):
                return wait_for(path, None, False, req["run"], job_id)
            raise JobError(req["result"])
        if req["state"] == "accepted":
            if not wait:
                terminal.print_line(f"{path.name}: {req['result']}", flush=True)
                return 0
            return wait_for(path, None, False, req.get("run"), job_id)
        if time.monotonic() >= end:
            if wait:
                return wait_for(path, None, False, req.get("run"), job_id)
            raise JobError(f"{path.name}: request {number} is still pending. Check status.")
        time.sleep(.04)


def mark_run_stopped(path, run):
    """`stop --run KEY`: write the stop marker only while KEY's run is still the current one and has sealed no outcome.

    The check and the marker are made under the job's record lock, the lock the worker seals a run's outcome under.
    So either the seal came first (the run is over: nothing is written, and its outcome stands), or the marker did
    (the stop came first, and the run ends stopped). Answers the record as it stood."""
    try:
        with store.lock(path, timeout=STOP_LOCK_TIMEOUT):
            job = store.read(path)
            current = job["runs"][-1] if job["runs"] else {}
            if not (job["state"] in STOPPABLE and store.is_current_run(job, run) and not current.get("proposal")):
                raise JobError(f"Run {run} of {path.name} is no longer running; it was not stopped")
            with private.directory(path) as fd, private.open_at(fd, store.stop_file(path, job).name, "ab"):
                pass
            return job
    except store.Busy:
        raise JobError(f"{path.name} is busy (a run is starting); it was not stopped. Press Stop again.") from None


def stop_job(path, run=None):
    if run is None:
        # A plain stop works while a run holds the record lock, and also closes an idle job.
        with private.directory(path) as fd:
            with private.open_at(fd, "job.json", "rb") as record:
                original = store.load_record(record)
            with private.open_at(fd, store.stop_file(path, original).name, "ab"):
                pass
    else:
        original = mark_run_stopped(path, run)
    deadline = time.monotonic() + 5
    key = store.run_key(original)
    run = len(original["runs"])
    while time.monotonic() < deadline:
        job = store.read(path)
        same_job(job, original["id"])
        if store.run_key(job) != key:
            if not job["runs"][run - 1].get("cleanup_verified"):
                raise JobError(f"Cleanup unverified for {key}")
            break
        store.recover_lost_guardian(path, job, deadline)
        try:
            with store.lock(path, timeout=0):
                job = store.read(path)
                same_job(job, original["id"])
                if store.run_key(job) != key:
                    continue
                store.recover(path, job)
                if job["state"] == "stopped":
                    break
                if job["guardian"] and job["state"] == "failed":
                    raise JobError(job["error"])
        except store.Busy:
            if job["guardian"] and store.proof(path, job):
                break  # durable intent and matching proof; a reader can finalize
        time.sleep(.04)
    else:
        raise JobError(f"Stop pending for run {key}")
    if processes.service_targets(path):
        with store.lock(path, timeout=1):
            same_job(store.read(path), original["id"])
            processes.clean_services(path)
    print(f"{path.name}: Stopped", flush=True)
    return 0


def emit(data, *, indent=None):
    # JSON's default ASCII encoding escapes C1 controls too, preserving the original values.
    print(json.dumps(data, indent=indent), flush=True)


def same_job(job, job_id):
    if job["id"] != job_id:
        raise JobError("The original job was retired")


def wait_for(path, timeout, as_json, run=None, job_id=None):
    if timeout is not None and (timeout < 0 or not math.isfinite(timeout)):
        raise JobError("Timeout must be a finite, nonnegative number")
    end = time.monotonic() + timeout if timeout is not None else None
    view = store.JobView(path)
    job = view.read()
    same_job(job, job_id or job["id"])
    job_id = job["id"]
    run = run if run is not None else len(job["runs"])
    while True:
        job = view.read()
        same_job(job, job_id)
        contended = False
        if run == len(job["runs"]):
            try:
                job = store.snapshot(path, view, expected=job_id, deadline=end)
            except store.Busy:
                # A continuation can publish its run while recovery waits for the lock.
                job = view.read()
                same_job(job, job_id)
                contended = run == len(job["runs"])
        batch = job["runs"][run - 1]
        state = batch.get("state", job["state"])
        pending = contended or state in store.BUSY
        remaining = None if end is None else end - time.monotonic()
        if not pending or (remaining is not None and remaining <= 0):
            code = 3 if pending else store.CODES[state]
            report = store.run_report(job, batch)
            error = batch.get("error", job["error"])
            unfinished = batch.get("unfinished", [])
            if as_json:
                emit(dict(label=path.name, state=state, exit_code=code, report=report, error=error,
                          unfinished=unfinished))
            else:
                left = ""
                if unfinished and not pending:
                    ended = " (what ran ended with the job)" if batch.get("cleanup_verified") else ""
                    left = (f", but background work was still running or not reported on yet{ended}: "
                            f"{'; '.join(unfinished)}")
                terminal.print_line(f"{path.name}: {'timed out' if pending else state}{left}. "
                                    f"Report: {report or '(none)'}")
                if error:
                    print(terminal.escape(error, multiline=True), file=sys.stderr)
            return code
        time.sleep(.12 if remaining is None else min(.12, remaining))


def print_event(row, as_json):
    if as_json:
        emit(row)
        return
    fields = []
    for key, value in row.items():
        if key in ("time", "type") or value is None:
            continue
        text = terminal.escape(value)
        if key == "output" and len(text) > 240:
            text = text[:240] + " [truncated]"
        fields.append(f"{terminal.escape(key)}={text}")
    print(terminal.escape(row["time"]), terminal.escape(row["type"]), *fields, flush=True)


def logs(path, args):
    if args.tail is not None and args.tail < 0:
        raise JobError("Tail must be nonnegative")
    job_id = store.snapshot(path)["id"]
    with private.open_file(path / "events.jsonl", "r", encoding="utf-8") as stream:
        with store.lock(path):
            lines = list(stream) if args.tail is None else deque(stream, maxlen=args.tail)
        for line in lines:
            print_event(json.loads(line), args.json)
        while args.follow:
            job = store.snapshot(path)
            same_job(job, job_id)
            for line in stream:
                print_event(json.loads(line), args.json)
            if job["state"] not in store.BUSY:
                break
            time.sleep(.15)


def live(kind):
    label = "doctor-" + uuid.uuid4().hex[:12]
    path = store.directory(label)
    def run(*args):
        code = dispatch(arguments(list(args), kind), kind)
        if code:
            raise JobError(f"Live doctor failed at {args[0]} (exit {code})")
    def ended(expected):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            job = store.snapshot(path)
            if job["state"] not in store.BUSY:
                if job["state"] != expected:
                    raise JobError(f"Live job ended {job['state']}: {job['error'] or ''}")
                print(f"Turn {len(job['turns'])}: {expected}", flush=True)
                return
            time.sleep(.1)
        raise JobError(f"Timed out waiting for live job to be {expected}")

    prompt = "Run sleep 30 in the shell, then reply OK. Do nothing else."
    with tempfile.TemporaryDirectory() as cwd:
        try:
            model = os.environ.get(f"{kind.upper()}_JOB_MODEL") or AGENTS[kind].LIVE_MODEL
            run("start", label, "-C", cwd, "-m", model, "--lead", "doctor", "-s", "read-only",
                "--prompt", prompt)
            thread = store.snapshot(path)["thread_id"]
            run("send", label, "After the sleep, reply with just OK.")
            run("interrupt", label)
            ended("interrupted")
            run("continue", label, prompt)
            if store.snapshot(path)["thread_id"] != thread:
                raise JobError("Continue changed the thread")
            run("stop", label)
            ended("stopped")
            print("Live check passed", flush=True)
        finally:
            if path.exists() and store.snapshot(path)["state"] in store.BUSY:
                run("stop", label)


def dispatch(args, kind="codex"):
    action = args.action
    if action == "start":
        return start(args, kind)
    if action in ("send", "continue", "redirect", "stop", "interrupt"):
        return submit(args)
    if action == "doctor":
        if args.live:
            processes.eligible()
        queries.doctor(kind)
        if args.live:
            live(kind)
    elif action == "list":
        name = None if args.all else lead(args.lead, kind)
        cutoff = queries.since(args.since)
        base = store.root()
        result = []
        for entry in queries.live_entries(base):
            try:
                result.append(store.summary(store.snapshot_entry(entry)))
            except store.EntryGone:
                continue
        result = [r for r in result if (not name or r["lead"] == name)
                  and (not args.running or r["state"] in store.BUSY)
                  and store.epoch(r["last_activity"]) >= cutoff]
        if args.json:
            emit(result)
        else:
            print("LABEL AGENT LEAD STATE MODEL EFFORT SANDBOX STARTED LAST_ACTIVITY TOKENS")
            for r in result:
                print(*(r[k] or "-" for k in ("label", "agent", "lead", "state", "model", "effort", "sandbox",
                                               "started", "last_activity")),
                      r["tokens"]["input"] + r["tokens"]["output"], "quiet" if r["quiet"] else "")
    elif action == "prune":
        removed, expired_rows, deferred, tombs = queries.prune(args.dry_run)
        print("Would remove" if args.dry_run else "Removed", f"{len(removed)} jobs and {len(expired_rows)} ledger rows")
        for name in deferred:
            print("Deferred:", name)
        if args.dry_run:
            for name in tombs:
                print("Pending deletion:", name)
        for name in removed:
            print(name)
        if args.dry_run:
            for when, label, number in expired_rows:
                print(f"{when} {label} turn {number}")
    elif action == "overview":
        if not math.isfinite(args.within) or args.within < 0:
            raise JobError("--within must be a finite, nonnegative number of seconds")
        data = overview.overview(args.within)
        if args.json:
            emit(data)
        else:
            print("KIND NAME AGENT STATE ENDED")
            for job in data["jobs"]:
                print("job", job["label"], job["agent"], job["state"], job["ended"] or "-")
            for review in data["reviews"]:
                print("review", review["id"], "-", review["state"], review["ended"] or "-")
            for error in data["errors"]:
                print("Unreadable:", error, file=sys.stderr)
    elif action == "usage":
        data = queries.usage(args.by, args.since, kind, args.limits_only)
        if args.json:
            emit(data)
        else:
            limits = data["limits"]
            if limits["source"] == "unsupported":
                print(f"Limits: {limits['error']}")
            else:
                print(f"Limits from {limits['source']} (age in seconds: {limits['age_seconds']})")
            for name in ("five_hour", "weekly"):
                if limits[name]:
                    reset = limits[name]["resets_at"]
                    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(reset)) if reset else "unknown"
                    print(f"{name}: {limits[name]['used_percent']}% used, resets {when}")
            for name, values in data.get("groups", {}).items():
                print(name, *(f"{k}={v}" for k, v in values.items()))
    else:
        path = store.directory(args.label)
        if action == "wait":
            return wait_for(path, args.timeout, args.json)
        if action == "logs":
            logs(path, args)
        elif action == "status":
            job = store.snapshot(path)
            emit(job, indent=None if args.json else 2)
        elif action == "report":
            turns = store.snapshot(path)["turns"]
            ended = [t for t in turns if t["report"] and (args.turn is None or t["number"] == args.turn)]
            if not ended:
                raise JobError("No report for that turn")
            turn = ended[-1]
            with private.open_file(store.report_file(path, turn), "r", encoding="utf-8", newline="") as stream:
                text = stream.read()
            if args.json:
                emit(dict(label=path.name, turn=turn["number"], report=turn["report"], text=text))
            else:
                sys.stdout.write(terminal.escape(text, multiline=True))
    return 0


def internal(argv):
    """The shared job machinery, started by processes.py for jobs of every agent."""
    try:
        if argv[:1] == ["_limits_server"]:
            return processes.linux_server(int(argv[1]), argv[3:], int(argv[2]))
        if argv[:1] == ["_bootstrap"]:
            processes.bootstrap(Path(argv[1]), argv[2], float(argv[3]), argv[4])
            return 0
        if argv[:1] == ["_guard"]:
            processes.guard(Path(argv[1]), argv[2], int(argv[3]), float(argv[4]))
            return 0
        if argv[:1] == ["_supervise"]:
            # The launchd bootstrap does not inherit the terminal's mask. The launcher passes it through the
            # same private channel as the agent environment. Remove it before starting the agent.
            processes.agent_umask = int(os.environ.pop("ARESX_AGENT_UMASK", str(processes.agent_umask)))
            if processes.supervisor_gate(int(argv[2])):
                asyncio.run(worker.supervise(Path(argv[1])))
            return 0
        print(f"aresx: unknown internal command {argv[:1]}", file=sys.stderr)
        return 2
    except (JobError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"aresx: {error}", file=sys.stderr)
        return 1


def main(kind="codex"):
    try:
        return dispatch(arguments(sys.argv[1:], kind), kind)
    except (JobError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(terminal.escape(f"{kind}-job: {error}", multiline=True), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
