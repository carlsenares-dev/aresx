"""Background reads: everything the display reads from disk or runs happens here, never in a status-line read.

Answering Codex formats only values already held in memory. Each kind of read (the settings file, the job store, the
usage cache, the usage pass, the checkout's git files) is one Background: draws ask for it with want(), it starts at
most once per its own `every` seconds, and never while its previous run is still going. So a read that hangs (a
FIFO, a stalled volume, a file still being downloaded) stalls only its own thread, never a draw, and is never
started twice. As only one run goes at a time, the last to finish is also the last begun.

A held value leaves only through view(), together with its state (docs/freshness.md, rule 2). No lock: want() runs
on the request thread only, a run publishes its result with one assignment, and view() reads that one tuple.
"""
from typing import NamedTuple
import threading
import time

from .freshness import CURRENT_FOR, ahead

PAUSE = 5.0
"""A gap between wants longer than this means the read was not wanted for a while (Codex stopped reading, or the
part was switched off): its `since` starts again."""
CURRENT, WAITING, STALE = "current", "waiting", "stale"


class View(NamedTuple):
    """A held value with its state: `current` (a trusted time within CURRENT_FOR seconds), `waiting` (not current, but
    wanted only for CURRENT_FOR seconds or less: a fresh read is on its way) or `stale`. `age` is how old the value
    is; with no value, or one whose time lies ahead of now, how long it has been wanted."""
    value: object
    at: object
    state: str
    age: float
    error: object


class Background:
    """One kind of background read and its newest result: the value, the time its run began, the last error."""

    def __init__(self, name, work, every, clock):
        self.name = name
        self.work = work
        self.every = every
        self.clock = clock
        self._result = (None, None, None)  # (value, at, error), replaced whole by the run that finished last
        self.thread = None
        self.last_start = None
        self.last_wanted = None
        self.since = None

    def want(self, *args):
        """Start a run with `args` when one is due and none is going; never waits. True when one started."""
        now = self.clock()
        if self.last_wanted is None or not 0 <= now - self.last_wanted <= PAUSE:
            self.since = now
        self.last_wanted = now
        if self.thread is not None and self.thread.is_alive():
            return False
        if self.last_start is not None and 0 <= now - self.last_start < self.every:
            return False  # (a clock that went back makes it due at once)
        self.last_start = now
        thread = threading.Thread(target=self._run, args=(now, args), name=f"aresx {self.name}", daemon=True)
        previous, self.thread = self.thread, thread  # held before start(): a start a signal cuts short is joined
        try:
            thread.start()
        except Exception as exc:  # no thread could be started: say so, and try again after `every`
            self.thread = previous
            value, at, _ = self._result
            self._result = (value, at, f"{exc.__class__.__name__}: the read could not start")
            return False
        return True

    def _run(self, began, args):
        try:
            self._result = (self.work(*args), began, None)
        except Exception as exc:  # a failed run keeps the held value, which then shows its age
            value, at, _ = self._result
            self._result = (value, at, f"{exc.__class__.__name__}: {exc}")

    def view(self, now):
        """The held value with its time, state, age and last error (View)."""
        value, at, error = self._result
        since = now if self.since is None else self.since
        trusted = value is not None and not ahead(at, now)
        age = max(0.0, now - at) if trusted else max(0.0, now - since)
        if trusted and age <= CURRENT_FOR:
            state = CURRENT
        elif now - since <= CURRENT_FOR:
            state = WAITING
        else:
            state = STALE
        return View(value, at, state, age, error)

    def wanted_for(self, now):
        """How long the read has been wanted without a gap longer than PAUSE (0 when it never was)."""
        return 0.0 if self.since is None else max(0.0, now - self.since)

    def join(self, timeout):
        """Wait up to `timeout` seconds for the run going now, also one whose start() a signal cut short (its
        thread may not have reported itself started yet)."""
        thread = self.thread
        if thread is None:
            return
        deadline = time.monotonic() + timeout
        while True:
            try:
                thread.join(max(0.0, deadline - time.monotonic()))
                return
            except RuntimeError:  # "cannot join thread before it is started": its start is still under way
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.01)
