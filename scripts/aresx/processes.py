"""OS-owned job membership. Working directories and command names never identify a worker."""
import ctypes
import errno
import json
import os
from pathlib import Path
import plistlib
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, suppress
from functools import lru_cache

from . import private

MAC = sys.platform == "darwin"
# Internal commands (_bootstrap, _guard, _supervise, _limits_server) run this package as a script, for every agent.
ENTRY = str(Path(__file__).resolve().parent)
PYTHON = [sys.executable, "-E", "-s"]  # as python.sh starts aresx, for the processes it starts itself
LABEL_PREFIX = "local.aresx."
LIB = ctypes.CDLL("/usr/lib/libproc.dylib" if MAC else None, use_errno=True)
agent_umask = -1  # inherit the current mask if called outside an entry point


def private_umask():
    """Keep the caller's mask for agent subprocesses while aresx creates private files."""
    global agent_umask
    agent_umask = os.umask(0o077)


class JobError(Exception):
    pass


class Disconnected(JobError):
    """The request may already have taken effect. Retire this connection."""


class Rejected(JobError):
    """The agent explicitly rejected the request, so it was not delivered."""


def clean_env(keep=()):
    """The caller's environment without the calling session's identity. `keep` names CLAUDE* variables to pass on."""
    return {k: v for k, v in os.environ.items()
            if (not k.startswith("CLAUDE") or k in keep)
            and k not in ("CODEX_SESSION_ID", "CODEX_THREAD_ID", "CODEX_TOOL_CALL_ID")}


# Environment variables that likely hold a credential. Review agents and sandboxed Claude jobs run without them.
CREDENTIAL_SUFFIXES = ("_TOKEN", "_API_KEY", "_SECRET", "_PASSWORD", "_PRIVATE_KEY", "_ACCESS_KEY")
CREDENTIAL_NAMES = {"TOKEN", "API_KEY", "SECRET", "PASSWORD", "AWS_ACCESS_KEY_ID",
                    "GOOGLE_APPLICATION_CREDENTIALS", "SSH_AUTH_SOCK"}


def credential(name):
    name = name.upper()
    return name in CREDENTIAL_NAMES or name.endswith(CREDENTIAL_SUFFIXES)


def without_credentials(env, keep=()):
    return {k: v for k, v in env.items() if k in keep or not credential(k)}


@lru_cache(maxsize=1)
def boot():
    if MAC:
        return subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], text=True).strip()
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def info(pid):
    """(parent, start time, Darwin pidversion); zombies have finished executing."""
    if MAC:
        # XNU PROC_PIDT_BSDINFOWITHUNIQID, a single snapshot of both structures.
        buf = ctypes.create_string_buffer(192)
        if LIB.proc_pidinfo(pid, 18, 0, buf, len(buf)) != len(buf):
            return None
        status, _, current, parent = struct.unpack_from("=4I", buf, 4)
        sec, usec = struct.unpack_from("=2Q", buf, 120)
        if current == pid and status != 5:
            return parent, sec * 1000000 + usec, struct.unpack_from("=I", buf, 168)[0]
    else:
        try:
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
            if fields[0] not in (b"Z", b"X"):
                return int(fields[1]), int(fields[19]), 0
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            pass
    return None


def coalition(pid):
    ids = (ctypes.c_uint64 * 5)()
    if LIB.proc_pidinfo(pid, 20, 0, ids, ctypes.sizeof(ids)) == ctypes.sizeof(ids):
        return ids[0]


def alive(owner):
    if not owner or owner["boot"] != boot():
        return False
    current = info(owner["pid"])
    return bool(current and current[1] == owner["start"] and
                (not MAC or (owner["coalition"] and coalition(owner["pid"]) == owner["coalition"])))


def checked_kill(pid, start, group=None, sig=signal.SIGKILL):
    """Send `sig` to `pid` only while it is the process that started at `start` (and, on macOS, is in `group`'s
    coalition when one is given), never to a process that took its number since. Answers whether it was sent."""
    if MAC:
        current = info(pid)
        if current and current[1] == start and (group is None or coalition(pid) == group):
            # XNU checks pidversion inside the syscall, including across an exec race.
            token = (ctypes.c_uint32 * 8)()
            token[5], token[7] = pid, current[2]
            if LIB.proc_signal_with_audittoken(token, sig) == 0:
                return True
            error = ctypes.get_errno()
            # EPERM: a member we may not signal (a setuid program). It stays counted, so sweeps time out.
            if error not in (errno.ESRCH, errno.EPERM):
                raise OSError(error, os.strerror(error))
        return False
    try:
        fd = os.pidfd_open(pid)
        try:
            current = info(pid)
            if current and current[1] == start:
                signal.pidfd_send_signal(fd, sig)
                return True
        finally:
            os.close(fd)
    except ProcessLookupError:
        pass
    return False


def prepare():
    if not MAC:
        if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            raise JobError("Linux job cleanup needs pidfd support")
        os.close(os.pidfd_open(os.getpid()))
        # PR_SET_CHILD_SUBREAPER: orphaned grandchildren come here, even after setsid.
        if LIB.prctl(36, 1, 0, 0, 0):
            raise JobError("Cannot adopt orphaned worker processes")


def members(owner):
    # launchd assigns each submitted service a fresh resource coalition. The
    # kernel tracks its members across exec, reparenting and session changes.
    size = LIB.proc_listallpids(None, 0) + 64
    while True:
        pids = (ctypes.c_int * size)()
        count = LIB.proc_listallpids(pids, ctypes.sizeof(pids))
        if count <= 0:
            raise JobError("Cannot list worker processes")
        if count < size:
            break
        size *= 2
    found = {}
    for pid in pids[:count]:
        if coalition(pid) != owner["coalition"]:
            continue
        current = info(pid)
        if current and pid == owner["pid"] and current[1] == owner["start"]:
            continue
        if current and coalition(pid) == owner["coalition"]:
            found[str(pid)] = current[1]
    return found


def coalition_count(group):
    # XNU's coalition_resource_usage begins with tasks_started and tasks_exited.
    # Both counters come from one kernel snapshot. They include reparented tasks.
    counts = (ctypes.c_uint64 * 2)()
    if LIB.coalition_info_resource_usage(ctypes.c_uint64(group), counts, ctypes.sizeof(counts)):
        error = ctypes.get_errno()
        if error == errno.ESRCH:  # the kernel has retired this coalition
            return 0
        raise OSError(error, os.strerror(error))
    return counts[0] - counts[1]


def sweep_coalition(owner, deadline):
    group = owner["coalition"]
    while coalition_count(group) != 0:
        remaining_time = deadline - time.monotonic()
        if remaining_time <= 0:
            return False
        for pid, start in members(owner).items():
            checked_kill(int(pid), start, group)
        time.sleep(min(.025, remaining_time))
    return True


@contextmanager
def in_directory(directory):
    # bind/connect a short relative Unix socket name on macOS, even in a long TMPDIR.
    old = os.getcwd()
    with private.directory(directory) as fd:
        os.fchdir(fd)
    try:
        yield
    finally:
        os.chdir(old)


def identity(pid=None):
    pid = pid or os.getpid()
    return dict(pid=pid, start=info(pid)[1], boot=boot(), coalition=coalition(pid) if MAC else None)


def eligible():
    if MAC:
        # Before start touches the job store: as root it would create a root-owned store that then refuses
        # the user, and launchd would load the worker into the system domain.
        if os.getuid() == 0:
            raise JobError("Run jobs as your own user, not as root")
        return
    refusal = "Start this job from the lead session"
    if os.environ.get("ARESX_JOB_WORKER"):
        raise JobError(refusal)
    # Reparenting is possible between any two /proc reads. Validate the whole
    # chain before accepting it, including the incarnation of the next parent.
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        chain = {}
        pid = os.getpid()
        try:
            while pid not in chain:
                current = info(pid)
                if not current:
                    break
                chain[pid] = current
                proc = Path("/proc", str(pid))
                if (proc / "comm").read_bytes().strip() == b"aresx-guard":
                    raise JobError(refusal)
                if pid == 1:
                    if all(info(p) == ident for p, ident in chain.items()):
                        return
                    break
                pid = current[0]
        except FileNotFoundError:
            pass
        time.sleep(.02)
    raise JobError("Cannot verify worker ancestry. " + refusal)


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise JobError("Worker startup timed out")
    return left


def packet(sock, deadline):
    line = bytearray()
    while not line.endswith(b"\n") and len(line) <= 1024 * 1024:
        sock.settimeout(remaining(deadline))
        chunk = sock.recv(65536)
        if not chunk:
            raise JobError("Worker startup connection closed")
        line.extend(chunk)
    if len(line) > 1024 * 1024:
        raise JobError("Worker startup frame too large")
    return json.loads(line)


def send_packet(sock, value):
    sock.sendall(json.dumps(value).encode() + b"\n")


def supervisor_gate(fd):
    with socket.socket(fileno=fd) as sock:
        if not MAC and LIB.prctl(1, signal.SIGKILL, 0, 0, 0):
            raise JobError("Cannot bind supervisor lifetime to its guardian")
        send_packet(sock, identity())
        return sock.recv(1) == b"G"


def direct_children():
    pid = os.getpid()
    native = Path(f"/proc/self/task/{pid}/children")
    if native.is_file():
        return [int(p) for p in native.read_text().split()]
    return [int(p) for p in os.listdir("/proc") if p.isdecimal() and (info(int(p)) or (0,))[0] == pid]


def kill_child(pid):
    try:
        fd = os.pidfd_open(pid)
        try:
            if (info(pid) or (0,))[0] == os.getpid():
                signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)
    except ProcessLookupError:
        pass


SWEEP_TIMEOUT = 10  # after the supervisor exits, how long its coalition may take to empty


def guard_children(guardian, supervisor, stopping, grace=2):
    status = stop_at = sweep_end = None
    while True:
        try:
            pid, result = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            if status is None:
                raise JobError("Guardian lost its supervisor wait status")
            if not MAC:
                return status
            pid = 0
        if pid:
            if pid == supervisor["pid"]:
                status = result
            continue
        if status is not None:
            if MAC:
                for pid, start in members(guardian).items():
                    checked_kill(int(pid), start, guardian["coalition"])
                if coalition_count(guardian["coalition"]) == 1 and alive(guardian):
                    return status
                if sweep_end is None:
                    sweep_end = time.monotonic() + SWEEP_TIMEOUT
                elif time.monotonic() >= sweep_end:
                    # No proof of cleanup: the job's next command retries the sweep and reports it pending.
                    raise JobError("Worker coalition cleanup did not finish")
            else:
                for pid in direct_children():
                    kill_child(pid)
        elif stopping():
            if stop_at is None:
                stop_at = time.monotonic() + grace
            if time.monotonic() >= stop_at:
                if MAC:
                    checked_kill(supervisor["pid"], supervisor["start"], guardian["coalition"])
                else:
                    kill_child(supervisor["pid"])
        time.sleep(.025)


def guard(directory, key, fd, deadline):
    from . import store
    prepare()
    if not MAC and LIB.prctl(15, b"aresx-guard", 0, 0, 0):
        raise JobError("Cannot mark worker guardian")
    ident = identity()
    with private.directory(directory) as pinned, private.open_at(pinned, ".guard-" + key, "ab") as lifetime, \
            store.locked(lifetime.fileno(), 0), socket.socket(fileno=fd) as control:
        parent, child = socket.socketpair()
        with parent, child:
            proc = subprocess.Popen([*PYTHON, ENTRY, "_supervise", str(directory), str(child.fileno())],
                                    pass_fds=(child.fileno(),), env=dict(os.environ, ARESX_JOB_WORKER="1"))
            child.close()
            committed = False
            try:
                supervisor = packet(parent, deadline)
                if supervisor["pid"] != proc.pid or not alive(supervisor):
                    raise JobError("Supervisor identity changed during startup")
                send_packet(control, [ident, supervisor])
                control.settimeout(remaining(deadline))
                if control.recv(1) == b"G":
                    parent.sendall(b"G")
                    committed = True
            finally:
                parent.close()
                control.close()
                if not committed:
                    # A suspended gated child cannot observe EOF. It is still
                    # our unreaped direct child; authorization needs no sweep.
                    if MAC:
                        current = info(proc.pid)
                        if current and current[0] == os.getpid():
                            checked_kill(proc.pid, current[1], ident["coalition"])
                    else:
                        kill_child(proc.pid)
                    _, status = os.waitpid(proc.pid, 0)
                    proc.returncode = os.waitstatus_to_exitcode(status)
                    store.write_proof(pinned, key, ident["boot"], status)
        if committed:
            status = guard_children(ident, supervisor, lambda: private.exists(directory / (".stop-" + key)))
            proc.returncode = os.waitstatus_to_exitcode(status)
            store.write_proof(pinned, key, ident["boot"], status)
        try:
            with store.lock(directory, timeout=0):
                job = store.read(directory)
                if store.run_key(job) == key:
                    store.finalize(directory, job)
        except (store.Busy, store.EntryGone, FileNotFoundError):
            pass


def spawn_guard(directory, key, sock, deadline, env):
    with private.open_file(directory / "supervisor.log", "ab", buffering=0) as log:
        return subprocess.Popen([*PYTHON, ENTRY, "_guard", str(directory), key, str(sock.fileno()), str(deadline)],
                                pass_fds=(sock.fileno(),), env=env, cwd=directory, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log)


def bootstrap(directory, name, deadline, target):
    with in_directory(directory), socket.socket(socket.AF_UNIX) as bootstrap_sock:
        try:
            bootstrap_sock.settimeout(remaining(deadline))
            bootstrap_sock.connect(name)
            key, env = packet(bootstrap_sock, deadline)
            with socket.socket(socket.AF_UNIX) as control:
                control.connect(name)
                spawn_guard(directory, key, control, deadline, env)
            bootstrap_sock.settimeout(remaining(deadline))
            bootstrap_sock.recv(1)
        finally:
            # Also release the launchd job (domain/label) and socket if the launching CLI died. Booting out
            # its own job ends this process; the guardian has its own session and stays.
            Path(name).unlink(missing_ok=True)
            os.execl("/bin/launchctl", "launchctl", "bootout", target)


def verified_service(name, group, deadline):
    def output(*args):
        return subprocess.run(["/bin/launchctl", "print", *args], capture_output=True, text=True,
                              timeout=remaining(deadline)).stdout
    domains = [f"gui/{os.getuid()}", f"user/{os.getuid()}", "system"]
    asid = re.search(r"\basid = (\d+)", output(f"pid/{os.getpid()}"))
    if asid:
        domains.append("login/" + asid[1])
    for domain in domains:
        match = re.search(r"resource coalition = \{\s+ID = (\d+)[^}]*name = (\S+)", output(domain + "/" + name))
        if match and int(match[1]) == group and match[2] == name:
            return True
    return False


def launch_domain(deadline):
    """The caller's own launchd context, where `launchctl submit` put jobs: a GUI login's processes load into
    gui/<uid> (session type Aqua), background ones, for example over SSH, into user/<uid> (Background). launchd
    refuses a plist whose LimitLoadToSessionType does not match the domain; the default is Aqua.
    Any other context is refused rather than guessed, because a job in another session would still start."""
    if os.getuid() == 0:
        raise JobError("Run jobs as your own user, not as root")
    result = subprocess.run(["/bin/launchctl", "managername"], capture_output=True, text=True,
                            timeout=remaining(deadline))
    manager = result.stdout.strip() if result.returncode == 0 else ""
    if manager == "Aqua":
        return f"gui/{os.getuid()}", "Aqua"
    if manager == "Background":
        return f"user/{os.getuid()}", "Background"
    detail = manager or (result.stderr.strip().partition("\n")[0] or f"exit {result.returncode}")
    raise JobError(f"Cannot start a worker from launchd session {detail!r}; use a GUI login or SSH")


def run_authorized(argv, authorize, timeout):
    """Run a command only once authorize(its identity) has returned. If this process dies before that, the command
    never begins; if it dies later, whoever cleans up knows which process to wait for."""
    with subprocess.Popen(["/bin/sh", "-c", 'read -r go && exec "$@"', "sh", *argv], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            authorize(identity(proc.pid))
            out, err = proc.communicate("go\n", timeout=timeout)
        except BaseException:
            proc.kill()
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def load_service(directory, domain, session, name, arguments, deadline, authorize=None):
    """Load a one-shot launchd job that gets its own resource coalition. `authorize` is called with the identity of
    the launchctl process before that begins (see run_authorized).

    Not `launchctl submit`: launchd gives a job without a ProcessType "light resource limits" (utility
    priority 20, throttled disk I/O), and submit cannot set one. On a busy machine the throttled worker
    could take longer than the initialize timeout to start Codex. Interactive jobs run with the same
    limits as apps. The job has no KeepAlive, so one that dies before `bootstrap` removes it is not relaunched.
    """
    plist = directory / (".launch-" + uuid.uuid4().hex + ".plist")
    # Binary: an XML plist would turn a carriage return in a path into a newline and refuses control characters.
    private.atomic(plist, plistlib.dumps({"Label": name, "ProgramArguments": arguments, "ProcessType": "Interactive",
                                          "RunAtLoad": True, "LimitLoadToSessionType": session},
                                         fmt=plistlib.FMT_BINARY))
    try:
        argv = ["/bin/launchctl", "bootstrap", domain, str(plist)]
        if authorize:
            result = run_authorized(argv, authorize, remaining(deadline))
        else:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=remaining(deadline))
    finally:
        plist.unlink(missing_ok=True)  # launchd keeps its own copy once loaded
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().partition("\n")[0] or f"exit {result.returncode}"
        raise JobError(f"launchd did not load the worker job into {domain}: {detail}")


def remove_service(target):
    try:
        result = subprocess.run(["/bin/launchctl", "bootout", target], capture_output=True, timeout=2)
        return result.returncode in (0, errno.ESRCH)
    except (OSError, subprocess.SubprocessError):
        return False


def service_targets(directory):
    return sorted(directory.glob(".launch-target-" + LABEL_PREFIX + "*"))


def clean_service(marker):
    with private.open_file(marker, "r") as stream:
        target = stream.read().strip()
    name = marker.name.removeprefix(".launch-target-")
    if not re.fullmatch(re.escape(LABEL_PREFIX) + r"[a-f0-9]{32}", name) or target not in (
            f"gui/{os.getuid()}/{name}", f"user/{os.getuid()}/{name}"):
        raise JobError(f"Invalid launchd target in {marker.name}")
    if not remove_service(target):
        return target
    marker.unlink(missing_ok=True)


def clean_services(directory):
    pending = [target for marker in service_targets(directory) if (target := clean_service(marker))]
    if pending:
        raise JobError("launchd cleanup pending for " + ", ".join(pending))


# A review's Claude turn (isolated_turn) has a marker file from before its launchd service is loaded until nothing of it
# is left, so that a later review or `doctor` can finish the cleanup if the review dies:
#   target  the launchd service
#   owner   the process running the review; while it lives, the turn is its business
#   loader  the launchctl process that loads the service, recorded before it begins. None: nothing was loaded.
#   worker  the service's process, recorded before it gets its command. None: it never got one, so removing the
#           service is enough. Otherwise the command's processes are in the worker's coalition, also after the service
#           is gone, and the marker stays until that coalition is empty.
TURN_MARKER = ".turn-target-"
TURN_VERSION = 1
LOADER_TIMEOUT = 5
TURN_SWEEP_TIMEOUT = 5


def turn_target(name):
    return f"gui/{os.getuid()}/{name}", f"user/{os.getuid()}/{name}"


def check_identity(value, what):
    valid = isinstance(value, dict) and set(value) == {"pid", "start", "boot", "coalition"} and all(
        type(value[k]) is int and value[k] > 0 for k in ("pid", "start", "coalition")) and isinstance(
        value["boot"], str) and re.fullmatch(r"[0-9A-Fa-f-]{36}", value["boot"])
    if not valid:
        raise JobError(f"invalid {what}")


def read_turn_marker(marker):
    """The marker's record, with every field checked. Nothing acts on a record that does not pass."""
    with private.open_file(marker, "rb") as stream:
        record = json.load(stream)
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != TURN_VERSION:
        raise JobError("unknown version")
    if set(record) != {"version", "target", "owner", "loader", "worker"}:
        raise JobError("unexpected fields")
    name = marker.name[len(TURN_MARKER):]
    if not re.fullmatch(re.escape(LABEL_PREFIX) + r"[a-f0-9]{32}", name) or record["target"] not in turn_target(name):
        raise JobError("invalid target")
    present = [k for k in ("owner", "loader", "worker") if k == "owner" or record[k] is not None]
    for who in present:
        check_identity(record[who], who)
    if len({record[who]["boot"] for who in present}) != 1:
        raise JobError("its processes are from different boots")
    if record["worker"] and (not record["loader"] or record["worker"]["coalition"] == record["owner"]["coalition"]):
        raise JobError("invalid worker")
    return record


def write_turn_marker(marker, record):
    if marker is not None:
        private.atomic(marker, json.dumps(record).encode())


def release_turn(record, marker=None):
    """Remove everything an isolated turn may have left, then its marker. Returns what is still pending, or None."""
    target, worker = record["target"], record["worker"]
    if record["owner"]["boot"] == boot():  # after a reboot nothing is left, and the coalition id is another's
        end = time.monotonic() + LOADER_TIMEOUT
        while alive(record["loader"]):  # it could still load the service after we removed it
            if time.monotonic() >= end:
                return f"{target}: launchctl is still loading it"
            time.sleep(.05)
        removed = remove_service(target)
        if worker:
            try:
                if worker["coalition"] == coalition(os.getpid()):
                    raise JobError("its coalition is this command's own")
                # pid=-1: the worker itself is ended too, should it have outlived its service.
                if not sweep_coalition(dict(worker, pid=-1), time.monotonic() + TURN_SWEEP_TIMEOUT):
                    raise JobError("some of its processes are still running")
            except (OSError, JobError) as error:
                return f"{target}: {error}"
        if not removed and not remove_service(target):
            return f"{target}: launchd did not remove it"
    if marker is not None:
        marker.unlink(missing_ok=True)
    return None


def clean_turn_services(markers):
    """Finish the cleanup of isolated turns whose owner is gone. Returns a line for each that is still pending."""
    pending = []
    for marker in sorted(markers.glob(TURN_MARKER + "*")) if markers.is_dir() else []:
        try:
            record = read_turn_marker(marker)
        except FileNotFoundError:
            continue  # another command finished it
        except (OSError, ValueError, JobError) as error:
            pending.append(f"{marker.name}: not a valid record, left alone ({error})")
            continue
        try:
            problem = None if alive(record["owner"]) else release_turn(record, marker)
        except (OSError, JobError, subprocess.SubprocessError) as error:
            problem = f"{record['target']}: {error}"
        if problem:
            pending.append(problem)
    return pending


@contextmanager
def launch_channel(directory, key, env, deadline):
    if not MAC:
        parent, child = socket.socketpair()
        with parent, child:
            proc = spawn_guard(directory, key, child, deadline, env)
            child.close()
            yield parent, proc.pid, None
        return
    name = LABEL_PREFIX + uuid.uuid4().hex
    short = ".launch-" + uuid.uuid4().hex
    marker = None
    with in_directory(directory), socket.socket(socket.AF_UNIX) as listener:
        listener.bind(short)
        try:
            os.chmod(short, 0o600, follow_symlinks=False)
            listener.listen(2)
            domain, session = launch_domain(deadline)
            # Persist before loading: launchd may keep the service even if bootstrap times out or the CLI dies.
            target = f"{domain}/{name}"
            marker = Path(directory) / (".launch-target-" + name)
            private.atomic(marker, target.encode())
            load_service(Path(directory), domain, session, name,
                         [*PYTHON, ENTRY, "_bootstrap", str(directory), short, str(deadline), target], deadline)
            listener.settimeout(remaining(deadline))
            with listener.accept()[0] as bootstrap_sock:
                bootstrap_sock.settimeout(remaining(deadline))
                send_packet(bootstrap_sock, [key, env])
                listener.settimeout(remaining(deadline))
                with listener.accept()[0] as control:
                    def release(group):
                        if not group or group == coalition(os.getpid()) or not verified_service(name, group, deadline):
                            raise JobError("launchd did not assign a private worker coalition")
                        bootstrap_sock.sendall(b"R")
                        while coalition_count(group) != 2:
                            remaining(deadline)
                            time.sleep(.01)
                    yield control, None, release
        finally:
            Path(short).unlink(missing_ok=True)
            if marker is not None and private.exists(marker):
                clean_service(marker)


@contextmanager
def prepare_launch(directory, key, env, command_deadline=None):
    deadline = time.monotonic() + 5
    if command_deadline is not None:
        deadline = min(deadline, command_deadline)
    with launch_channel(directory, key, env, deadline) as (sock, pid, release):
        guardian, supervisor = packet(sock, deadline)
        if (pid is not None and guardian["pid"] != pid or not alive(guardian) or not alive(supervisor)
                or (info(supervisor["pid"]) or (None,))[0] != guardian["pid"] or guardian["coalition"] != supervisor["coalition"]):
            raise JobError("Worker identities changed during startup")
        if release:
            release(guardian["coalition"])
        if not alive(supervisor) or not alive(guardian):
            raise JobError("Worker exited before startup committed")
        def commit():
            sock.settimeout(remaining(deadline))
            sock.sendall(b"G")
        yield guardian, supervisor, commit


@contextmanager
def isolated_turn(directory, launcher, command, cwd, env, prompt, stderr, markers=None):
    """Run a bounded command under a private launchd coalition or a Linux subreaper. On macOS the folder `markers` holds
    a record of it for as long as something of it may exist (see TURN_MARKER)."""
    deadline = time.monotonic() + 5
    address = str(directory / "control")
    argv = [*launcher, address, str(deadline)]
    output = directory / "stdout"
    worker = record = marker = None
    with socket.socket(socket.AF_UNIX) as listener, stderr.open("wb") as error_log:
        listener.bind(address)
        listener.listen(1)
        try:
            if MAC:
                domain, session = launch_domain(deadline)
                name = LABEL_PREFIX + uuid.uuid4().hex
                record = dict(version=TURN_VERSION, target=f"{domain}/{name}", owner=identity(), loader=None, worker=None)
                if markers is not None:
                    markers.mkdir(mode=0o700, parents=True, exist_ok=True)
                    marker = markers / (TURN_MARKER + name)
                write_turn_marker(marker, record)

                def authorize(loader):
                    record["loader"] = loader
                    write_turn_marker(marker, record)
                load_service(directory, domain, session, name, argv, deadline, authorize)
            else:
                worker = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=error_log, start_new_session=True)
            listener.settimeout(remaining(deadline))
            with listener.accept()[0] as control:
                ident = packet(control, deadline)
                if not alive(ident) or (MAC and (ident["coalition"] == coalition(os.getpid())
                                                or not verified_service(name, ident["coalition"], deadline))) \
                        or (worker and ident["pid"] != worker.pid):
                    raise JobError("Could not verify private Claude worker")
                if record:
                    record["worker"] = ident
                    write_turn_marker(marker, record)
                send_packet(control, [command, str(cwd), env, str(prompt), str(output), str(stderr), agent_umask])
                try:
                    yield control, output
                finally:
                    with suppress(OSError):
                        control.shutdown(socket.SHUT_WR)
                    end = time.monotonic() + 5
                    while True:
                        control.settimeout(remaining(end))
                        if not control.recv(4096):
                            break
        finally:
            if record and (problem := release_turn(record, marker)):
                raise JobError(f"Claude worker cleanup is still pending for {problem}")
            if worker:
                worker.wait(timeout=5)


def run_isolated_turn(address, deadline):
    """Wait for authorization before starting Claude. EOF from the caller cancels the turn."""
    prepare()
    with socket.socket(socket.AF_UNIX) as control:
        control.settimeout(remaining(deadline))
        control.connect(address)
        ident = identity()
        send_packet(control, ident)
        command, cwd, env, prompt, output, stderr, umask = packet(control, deadline)
        try:
            with open(prompt, "rb") as stdin, open(output, "wb") as stdout, open(stderr, "ab") as error_log:
                proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=error_log,
                                        umask=umask)
                current = info(proc.pid)
                supervisor = dict(pid=proc.pid, start=current[1] if current else None)
                status = guard_children(ident, supervisor, lambda: bool(select.select([control], [], [], 0)[0]), grace=0)
                proc.returncode = os.waitstatus_to_exitcode(status)
            send_packet(control, {"exit": proc.returncode})
        except (OSError, JobError) as error:
            send_packet(control, {"error": str(error)})


def linux_server(parent, argv, status_fd):
    """Keep the server's orphans under a living reaper even if the supervisor crashes."""
    prepare()
    stopping = False

    def stop(_sig, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    # PR_SET_PDEATHSIG plus the parent recheck closes the startup/death race.
    if LIB.prctl(1, signal.SIGTERM, 0, 0, 0) or os.getppid() != parent:
        return 1
    child = subprocess.Popen(argv, close_fds=True, umask=agent_umask)
    try:
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return child.returncode if child.returncode is not None else 1
            if pid == child.pid:
                child.returncode = os.waitstatus_to_exitcode(status)
                if status_fd is not None:
                    os.close(status_fd)  # EOF reports actual child exit before any sweep.
                    status_fd = None
            if pid:
                continue
            if stopping or child.returncode is not None:
                for candidate in direct_children():
                    kill_child(candidate)
            time.sleep(.025)
    finally:
        if status_fd is not None:
            os.close(status_fd)
