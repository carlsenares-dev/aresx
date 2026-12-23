"""Read local usage, retention and installation health."""
import asyncio
import json
import os
from pathlib import Path
import re
import uuid
import stat
import subprocess
import tempfile
import time

from . import claude, private, processes, protocol, store
from .processes import JobError

DAY = 86400


def since(value):
    if not value:
        return 0
    match = re.fullmatch(r"(\d+)([dhw])", value)
    if not match:
        raise JobError("Use a period such as 12h, 7d or 2w")
    return time.time() - int(match[1]) * {"h": 3600, "d": DAY, "w": 7 * DAY}[match[2]]


def live_entries(base, errors=None):
    with os.scandir(base) as entries:
        for ent in sorted(entries, key=lambda e: e.name):
            if not re.fullmatch(store.LABEL, ent.name):
                continue
            try:
                st = ent.stat(follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode):
                    continue
                entry = store.Entry(base / ent.name, st.st_dev, st.st_ino)
                # Pin the observed inode across the yield. Linux can immediately
                # recycle its number after unlink if no descriptor remains open.
                with entry.open():
                    yield entry
            except (FileNotFoundError, store.EntryGone):
                continue
            except OSError as exc:
                if errors is None:
                    raise
                errors.append(f"{ent.name}: {exc}")


def retire(entry, root_fd, dry):
    path = entry.path
    with entry.open() as fd, store.locked(fd, 0):
        job = entry.read(fd)
        if not dry:
            store.recover(path, job)
        if (job["state"] in store.BUSY or job["owner"] or job.get("guardian")
                or store.epoch(job["last_activity"]) >= time.time() - 84 * DAY):
            return False
        if not job["runs"][-1].get("cleanup_verified"):
            return False
        if processes.service_targets(path):
            if dry:
                return False
            processes.clean_services(path)
        if store.unposted(job):
            raise store.Busy("ledger post pending")
        if not dry:
            tomb = f".prune-{uuid.UUID(job['id']).hex}-{uuid.uuid4().hex}"
            os.rename(path.name, tomb, src_dir_fd=root_fd, dst_dir_fd=root_fd)
        return True


def empty_directory(fd):
    for name in os.listdir(fd):
        try:
            if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    empty_directory(child)
                finally:
                    os.close(child)
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            continue


def prune(dry):
    base = store.root()
    removed, expired, deferred, tombs, errors = [], [], [], [], []
    with private.directory(base) as root_fd:
        for entry in live_entries(base, errors):
            try:
                if retire(entry, root_fd, dry):
                    removed.append(entry.path.name)
            except store.EntryGone:
                continue
            except store.Busy:
                deferred.append(entry.path.name)
            except (OSError, ValueError, KeyError, TypeError, JobError) as exc:
                errors.append(f"{entry.path.name}: {exc}")
        try:
            with store.locked(root_fd, 0):
                file = base / "ledger.jsonl"
                if private.exists(file):
                    keep = bytearray()
                    with private.open_file(file, "rb") as stream:
                        for line in stream:
                            row = json.loads(line)
                            if store.epoch(row["time"]) < time.time() - 400 * DAY:
                                expired.append((row["time"], row["label"], row["turn"]))
                            else:
                                keep.extend(line)
                    if expired and not dry:
                        store.atomic(file, keep)
        except store.Busy:
            deferred.append("ledger")
        except (OSError, ValueError, KeyError, TypeError, JobError) as exc:
            errors.append(f"ledger: {exc}")
        for name in sorted(os.listdir(root_fd)):
            if not re.fullmatch(r"\.prune-[a-f0-9]{32}-[a-f0-9]{32}", name):
                continue
            try:
                with private.directory(base / name) as fd, store.locked(fd, 0):
                    if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=root_fd, follow_symlinks=False)):
                        continue
                    tombs.append(name)
                    if not dry:
                        empty_directory(fd)
                        os.rmdir(name, dir_fd=root_fd)
            except FileNotFoundError:
                continue
            except store.Busy:
                deferred.append(name)
            except OSError as exc:
                errors.append(f"{name}: {exc}")
    if errors:
        raise JobError("\n".join(errors))
    return removed, expired, deferred, tombs


def backwards(path):
    """Read large rollouts from the end, without loading the transcript into RAM."""
    with path.open("rb") as stream:
        pos = stream.seek(0, os.SEEK_END)
        partial = []
        while pos:
            size = min(pos, 65536)
            pos -= size
            stream.seek(pos)
            lines = stream.read(size).split(b"\n")
            partial.append(lines.pop())
            if lines:
                yield b"".join(reversed(partial))
                partial = [lines.pop(0)]
                yield from reversed(lines)
        yield b"".join(reversed(partial))


def fallback():
    newest, snapshot = 0, None
    files = []
    for file in (protocol.home() / "sessions").rglob("*.jsonl"):
        try:
            files.append((file.stat().st_mtime, file))
        except FileNotFoundError:
            continue
    for mtime, file in sorted(files, reverse=True):
        if mtime + 1 < newest:
            break
        try:
            for raw in backwards(file):
                if b'"rate_limits"' not in raw:
                    continue
                try:
                    row = json.loads(raw)
                    data = (row.get("payload") or {}).get("rate_limits")
                    when = store.epoch(row["timestamp"])
                except (ValueError, KeyError, TypeError):
                    continue
                if isinstance(data, dict) and (data.get("primary") or data.get("secondary")):
                    if when > newest:
                        newest, snapshot = when, data
                    break
        except FileNotFoundError:
            continue
    return snapshot, max(0, int(time.time() - newest)) if snapshot else None


def windows(data):
    result = {"five_hour": None, "weekly": None}
    for key in ("primary", "secondary"):
        w = (data or {}).get(key)
        if not w:
            continue
        minutes = w.get("windowDurationMins", w.get("window_minutes"))
        name = {300: "five_hour", 10080: "weekly"}.get(minutes)
        if name:
            result[name] = {"used_percent": w.get("usedPercent", w.get("used_percent")),
                            "resets_at": w.get("resetsAt", w.get("resets_at"))}
    return result


async def fresh_limits():
    async with protocol.connect(os.getcwd(), standalone=True) as rpc:
        result = await rpc.call("account/rateLimits/read", {}, timeout=4)
        return (result.get("rateLimitsByLimitId") or {}).get("codex") or result["rateLimits"]


def limits(kind="codex"):
    """Codex's five-hour and weekly limits from a short-lived app-server (no tokens used), else from the newest
    session file that holds them."""
    error = None
    if kind != "codex":
        data, age, source = None, None, "unsupported"
        error = ("Not read for Claude jobs. A job's logs show the rate_limits events Claude Code sends; "
                 "/usage in Claude Code shows the rest.")
    else:
        try:
            data = asyncio.run(asyncio.wait_for(fresh_limits(), 7))
            source, age = "app-server", 0
        except (OSError, JobError, asyncio.TimeoutError, KeyError) as exc:
            error = str(exc) or "Codex timed out"
            data, age = fallback()
            source = "session" if data else "unavailable"
    return dict(windows(data), source=source, age_seconds=age, error=error)


def usage(by, period, kind="codex", limits_only=False):
    """Limits and the ledger's token use by job, lead or model. `limits_only` leaves the job store alone."""
    found = limits(kind)
    if limits_only:
        return {"version": 2, "limits": found}
    groups = {}
    base, cutoff = store.root(), since(period)
    for entry in live_entries(base):
        try:
            store.snapshot_entry(entry, require_post=True)
        except store.EntryGone:
            continue
    with store.lock(base, timeout=3):
        file = base / "ledger.jsonl"
        if private.exists(file):
            with private.open_file(file, "rb") as stream:
                for line in stream:
                    row = json.loads(line)
                    if store.epoch(row["time"]) >= cutoff and row.get("agent", "codex") == kind:
                        key = row["job_id" if by == "job" else by]
                        group = groups.setdefault(key, dict(store.tokens(), turns=0))
                        if by == "job":
                            group["label"] = row["label"]
                        for k in store.FIELDS:
                            group[k] += row[k]
                        group["turns"] += 1
                        if not row.get("tokens_known", True):
                            group["incomplete_turns"] = group.get("incomplete_turns", 0) + 1
    return {"version": 2, "by": by, "groups": groups, "limits": found}


CLAUDE_FLAGS = ("--input-format", "--output-format", "--verbose", "--session-id", "--resume", "--permission-mode",
                "--permission-prompts", "--setting-sources", "--strict-mcp-config", "--mcp-config", "--settings", "--add-dir",
                "--effort", "--dangerously-skip-permissions", "--name")


def doctor(kind="codex"):
    if kind == "claude":
        exe = claude.binary()
        env = processes.clean_env(claude.KEEP)
        version = subprocess.check_output([exe, "--version"], text=True, timeout=15, env=env).strip()
        print("Binary:", Path(exe).name, version, flush=True)
        text = subprocess.check_output([exe, "--help"], text=True, timeout=15, env=env)
        missing = [flag for flag in CLAUDE_FLAGS if not re.search(re.escape(flag) + r"\b", text)]
        if missing:
            raise JobError("Missing Claude Code flags: " + ", ".join(missing))
        print("Flags: all required flags present", flush=True)
    else:
        codex_protocol()
    jobs_folder()


def codex_protocol():
    exe = protocol.binary()
    version = subprocess.check_output([exe, "--version"], text=True, timeout=5, env=processes.clean_env()).strip()
    print("Binary:", Path(exe).name, version, flush=True)
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run([exe, "app-server", "generate-json-schema", "--out", directory],
                       check=True, timeout=15, stdout=subprocess.DEVNULL, env=processes.clean_env())
        for name, needed in (("ClientRequest", protocol.METHODS),
                             ("ServerNotification", protocol.NOTIFICATIONS),
                             ("ClientNotification", {"initialized"})):
            schema = json.loads((Path(directory) / (name + ".json")).read_bytes())
            actual = {method for variant in schema["oneOf"]
                      for method in variant["properties"]["method"]["enum"]}
            missing = needed - actual
            if missing:
                raise JobError("Missing protocol methods: " + ", ".join(sorted(missing)))
    print("Protocol: all required methods and notifications present", flush=True)
    total = 0
    sessions = protocol.home() / "sessions"
    for path in sessions.rglob("*"):
        try:
            if path.is_file():
                total += path.stat().st_size
        except FileNotFoundError:
            continue
    print(f"Codex sessions: {total:,} bytes", flush=True)


def jobs_folder():
    base = store.root()
    with store.lock(base):
        for path in [base, *base.rglob("*")]:
            if path.is_symlink() or path.stat().st_uid != os.getuid():
                raise JobError(f"Check ownership of {path.name}")
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                raise JobError(f"Check private permissions on {path.name}")
    print("Jobs folder: private and writable", flush=True)
    for entry in live_entries(base):
        if processes.service_targets(entry.path):
            with entry.open() as fd, store.locked(fd, 0):
                processes.clean_services(entry.path)
    pending = processes.clean_turn_services(base / ".review-services")
    if pending:
        raise JobError("\n".join([
            f"Cleanup of earlier reviews' Claude turns is pending; their records are in {base / '.review-services'}:",
            *(f"  {line}" for line in pending),
            "Run doctor again to retry. If one stays, check `launchctl print TARGET` and Activity Monitor for leftover "
            "claude processes of a review that is over, end them, and delete its record file."]))
