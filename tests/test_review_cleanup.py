"""What is left of a review's Claude turn when its review dies, and that a later command finishes the cleanup."""
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from aresx import processes  # noqa: E402

# A review process that runs one isolated turn and dies at STEP. Its command starts a descendant in its own session.
OWNER = '''
import os, signal, sys, threading, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from aresx import processes
base, step = Path(sys.argv[2]), sys.argv[3]

def die(*_args, **_kwargs):
    os.kill(os.getpid(), signal.SIGKILL)

def after(name, count=1):
    """Die once this function has returned for the count-th time."""
    original, calls = getattr(processes, name), []
    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(1)
        if len(calls) == count:
            die()
        return result
    setattr(processes, name, wrapped)

if step == "marker written":
    after("write_turn_marker", 1)
elif step == "loader recorded":
    after("write_turn_marker", 2)
elif step == "while loading":
    original = processes.run_authorized
    def slow(argv, authorize, timeout):
        threading.Timer(.5, die).start()
        return original(["/bin/sh", "-c", 'sleep 1.5; exec "$@"', "sh", *argv], authorize, timeout)
    processes.run_authorized = slow
elif step == "service loaded":
    after("load_service")
elif step == "service verified":
    after("verified_service")
elif step == "worker recorded":
    after("write_turn_marker", 3)
elif step == "command sent":
    after("send_packet")
elif step == "sweep timed out":
    processes.sweep_coalition = lambda *_: False

child = "import os, time; os.setsid(); open('descendant.new', 'w').write(str(os.getpid())); " \\
        "os.rename('descendant.new', 'descendant'); time.sleep(120)"
command = ["/bin/sh", "-c", '"$0" -c "$1" & wait', sys.executable, child]
(base / "prompt").write_text("")
launcher = [sys.executable, str(Path(sys.argv[1]) / "review-verify"), "--internal-claude-turn"]
with processes.isolated_turn(base, launcher, command, base, dict(os.environ), base / "prompt", base / "stderr",
                             base / "markers") as (control, output):
    while not (base / "descendant").exists():
        time.sleep(.02)
    if step == "sweep timed out":
        # The worker would clean up itself; without it only the coalition still names its processes.
        import json
        [marker] = (base / "markers").iterdir()
        os.kill(json.loads(marker.read_text())["worker"]["pid"], signal.SIGKILL)
    else:
        die()
'''


@unittest.skipUnless(processes.MAC, "launchd")
class ReviewCleanup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")  # short: the turn's socket is in it
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.markers = self.base / "markers"

    def own(self, step):
        proc = subprocess.run([sys.executable, "-c", OWNER, str(ROOT / "scripts"), str(self.base), step],
                              capture_output=True, text=True, timeout=40)
        file = self.base / "descendant"
        pid = int(file.read_text()) if file.exists() else None
        if pid:
            self.addCleanup(self.kill, pid)
        return proc, pid

    @staticmethod
    def kill(pid):
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)

    def files(self):
        return sorted(self.markers.iterdir())

    def loaded(self, target):
        return subprocess.run(["/bin/launchctl", "print", target], capture_output=True, timeout=10).returncode == 0

    def test_the_owner_dies_between_any_two_steps(self):
        recorded = {"marker written": set(), "loader recorded": {"loader"}, "while loading": {"loader"},
                    "service loaded": {"loader"}, "service verified": {"loader"},
                    "worker recorded": {"loader", "worker"}, "command sent": {"loader", "worker"},
                    "command running": {"loader", "worker"}}
        for step, expected in recorded.items():
            with self.subTest(step):
                proc, pid = self.own(step)
                self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr)
                [marker] = self.files()
                record = processes.read_turn_marker(marker)
                self.assertEqual({k for k in ("loader", "worker") if record[k]}, expected)
                if step == "while loading":
                    self.assertTrue(processes.alive(record["loader"]))  # it outlived its review
                    self.assertFalse(self.loaded(record["target"]))
                self.assertEqual(processes.clean_turn_services(self.markers), [])
                self.assertEqual(self.files(), [])
                if step == "while loading":
                    time.sleep(2)  # past the moment the loader would have loaded it
                self.assertFalse(self.loaded(record["target"]))
                self.assertTrue(pid is None or processes.info(pid) is None)
                if record["worker"]:
                    self.assertEqual(processes.coalition_count(record["worker"]["coalition"]), 0)
            for file in self.base.iterdir():
                if file.is_file() or file.is_socket():
                    file.unlink()

    def test_a_loader_that_does_not_end_keeps_the_marker(self):
        self.own("while loading")
        with mock.patch.object(processes, "LOADER_TIMEOUT", 0), mock.patch.object(processes, "remove_service") as remove:
            [problem] = processes.clean_turn_services(self.markers)
        self.assertIn("still loading", problem)
        remove.assert_not_called()
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(processes.clean_turn_services(self.markers), [])

    def test_a_sweep_that_timed_out_is_finished_before_the_marker_goes(self):
        proc, pid = self.own("sweep timed out")
        self.assertIn("some of its processes are still running", proc.stderr)
        self.assertIsNotNone(processes.info(pid))  # the descendant outlived its service and its review
        [marker] = self.files()
        record = processes.read_turn_marker(marker)
        self.assertFalse(self.loaded(record["target"]))
        with mock.patch.object(processes, "sweep_coalition", side_effect=OSError("cannot look")):
            [problem] = processes.clean_turn_services(self.markers)
        self.assertIn("cannot look", problem)
        self.assertTrue(marker.exists())
        sweep, seen = processes.sweep_coalition, []

        def watched(*args):
            result = sweep(*args)
            seen.append((result, marker.exists(), processes.info(pid)))
            return result
        with mock.patch.object(processes, "sweep_coalition", side_effect=watched):
            self.assertEqual(processes.clean_turn_services(self.markers), [])
        self.assertEqual(seen, [(True, True, None)])
        self.assertFalse(marker.exists())

    def record(self, letter, **changes):
        """A marker of a review that is gone, with nothing left of its turn."""
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        name = processes.LABEL_PREFIX + letter * 32
        gone = dict(processes.identity(), pid=dead.pid)
        record = dict(version=1, target=f"gui/{os.getuid()}/{name}", owner=gone, loader=gone, worker=None)
        record.update(changes)
        self.markers.mkdir(exist_ok=True)
        marker = self.markers / (processes.TURN_MARKER + name)
        marker.write_text(json.dumps(record))
        return marker

    def test_invalid_records_are_reported_and_left_alone(self):
        me = processes.identity()
        worker = dict(me, coalition=me["coalition"] + 1)
        cases = {
            "owner missing": lambda m: m.pop("owner"), "owner null": lambda m: m.update(owner=None),
            "owner without start": lambda m: m["owner"].pop("start"),
            "owner with a text pid": lambda m: m["owner"].update(pid="1"),
            "owner with a true pid": lambda m: m["owner"].update(pid=True),
            "owner with no coalition": lambda m: m["owner"].update(coalition=None),
            "owner with a number as boot": lambda m: m["owner"].update(boot=1),
            "owner with an extra field": lambda m: m["owner"].update(extra=1),
            "worker as list": lambda m: m.update(worker=[]),
            "worker without boot": lambda m: m.update(worker={k: v for k, v in worker.items() if k != "boot"}),
            "worker from another boot": lambda m: m.update(worker=dict(worker, boot="0" * 36)),
            "worker in its owner's coalition": lambda m: m.update(worker=me),
            "worker but no loader": lambda m: m.update(worker=worker, loader=None),
            "other target": lambda m: m.update(target="system/elsewhere"),
            "other version": lambda m: m.update(version=2), "true as version": lambda m: m.update(version=True),
            "older record": lambda m: [m.pop(k) for k in ("version", "loader", "worker")],
        }
        for case, change in cases.items():
            with self.subTest(case):
                valid, bad = self.record("b"), self.record("a")
                record = json.loads(bad.read_text())
                change(record)
                bad.write_text(json.dumps(record))
                removed = []
                with mock.patch.object(processes, "remove_service", side_effect=lambda t: removed.append(t) or True), \
                        mock.patch.object(processes, "sweep_coalition") as sweep:
                    [problem] = processes.clean_turn_services(self.markers)
                self.assertIn(bad.name, problem)
                self.assertTrue(bad.exists())
                self.assertFalse(valid.exists())
                self.assertEqual(removed, [f"gui/{os.getuid()}/{processes.LABEL_PREFIX + 'b' * 32}"])
                sweep.assert_not_called()
        bad.write_text("{")
        self.assertIn(bad.name, processes.clean_turn_services(self.markers)[0])
        link = self.markers / (processes.TURN_MARKER + processes.LABEL_PREFIX + "c" * 32)
        link.symlink_to(bad)
        self.assertEqual(len(processes.clean_turn_services(self.markers)), 2)

    def test_a_marker_of_another_boot_or_a_running_review(self):
        old = dict(processes.identity(), boot="0" * 36)
        stale = self.record("a", owner=old, loader=old, worker=dict(old, coalition=old["coalition"] + 1))
        running = self.record("b", owner=processes.identity())
        with mock.patch.object(processes, "remove_service") as remove, \
                mock.patch.object(processes, "sweep_coalition") as sweep:
            self.assertEqual(processes.clean_turn_services(self.markers), [])
        remove.assert_not_called()
        sweep.assert_not_called()
        self.assertEqual(self.files(), [running])
        self.assertFalse(stale.exists())

    def test_never_sweeps_its_own_coalition(self):
        me = processes.identity()
        other = dict(me, pid=self.dead(), coalition=me["coalition"] + 1)
        marker = self.record("a", owner=other, loader=other, worker=me)
        with mock.patch.object(processes, "sweep_coalition") as sweep:
            [problem] = processes.clean_turn_services(self.markers)
        self.assertIn("this command's own", problem)
        sweep.assert_not_called()
        self.assertTrue(marker.exists())

    @staticmethod
    def dead():
        proc = subprocess.Popen(["/usr/bin/true"])
        proc.wait()
        return proc.pid

    def test_a_command_begins_only_once_authorized(self):
        script = ("import os, sys; sys.path.insert(0, sys.argv[1]); from aresx import processes\n"
                  "processes.run_authorized(['/usr/bin/touch', sys.argv[2]], lambda _: os._exit(9), 5)")
        self.assertEqual(subprocess.run([sys.executable, "-c", script, str(ROOT / "scripts"), str(self.base / "ran")],
                                        timeout=20).returncode, 9)
        time.sleep(.3)
        self.assertFalse((self.base / "ran").exists())
        seen = []
        thread = threading.Thread(target=lambda: (time.sleep(.5), seen.append(processes.alive(seen[0]))))

        def authorize(loader):
            seen.append(loader)
            thread.start()
        result = processes.run_authorized(["/bin/sleep", "1"], authorize, 5)
        thread.join()
        self.assertEqual((result.returncode, seen[1], processes.alive(seen[0])), (0, True, False))

    def test_doctor_explains_what_is_pending(self):
        from aresx import queries
        jobs = self.base / "jobs"
        with mock.patch.dict(os.environ, {"ARESX_JOBS_DIR": str(jobs)}):
            jobs.mkdir(mode=0o700)
            self.markers = jobs / ".review-services"
            self.markers.mkdir(mode=0o700)
            marker = self.record("a", version=9)
            marker.chmod(0o600)
            with self.assertRaisesRegex(processes.JobError, f"(?s){marker.name}.*delete its record file"):
                queries.jobs_folder()


if __name__ == "__main__":
    unittest.main()
