"""A lane: one thread standing in for one xdist worker.

``ThreadNode`` holds both halves of what xdist splits across a process boundary:

* toward the scheduler, the members of xdist's ``WorkerController`` that the
  ``load*`` schedulers use: ``gateway``, ``shutting_down``,
  ``send_runtest_some()`` and ``shutdown()``;
* toward test execution, the state a worker process would own privately: its
  ``SetupState``, fixture caches, captured stdout/stderr, log handlers and
  basetemp.

Code running on a lane finds its node through the ``LANE`` contextvar. On the
main thread, ``LANE.get()`` is ``None``, and everything behaves as plain pytest.
"""
from __future__ import annotations

import collections
import contextlib
import contextvars
import io
import os
import platform
import sys
import threading
import weakref
from types import SimpleNamespace

LANE: contextvars.ContextVar = contextvars.ContextVar("pytest_threadlanes.lane", default=None)

#: Queue marker that ends a lane's loop, like xdist's "shutdown" command.
SHUTDOWN = object()


class _Gateway:
    """The parts of an execnet gateway that schedulers and reporters read."""

    def __init__(self, id_: str) -> None:
        self.id = id_
        self.spec = SimpleNamespace(id=id_, popen=False, execmodel="thread")


class LaneQueue:
    """A lane's queue of item indices: xdist's ``TestQueue`` (``xdist.remote``) for threads.

    Like the worker's queue, it can be inspected and changed while its lock is held,
    which is what a steal does: remove queued items, all or none (``ThreadNode.steal``).
    """

    def __init__(self) -> None:
        self._items: collections.deque = collections.deque()
        self._lock = threading.RLock()
        self._has_items = threading.Event()

    def get(self):
        while True:
            with self.lock() as items:
                if items:
                    return items.popleft()
            self._has_items.wait()

    def put(self, item) -> None:
        with self.lock() as items:
            items.append(item)

    def replace(self, iterable) -> None:
        with self.lock():
            self._items = collections.deque(iterable)

    @contextlib.contextmanager
    def lock(self):
        with self._lock:
            try:
                yield self._items
            finally:
                if self._items:
                    self._has_items.set()
                else:
                    self._has_items.clear()


class ThreadNode:
    """A lane: an xdist WorkerController look-alike plus its private execution state."""

    def __init__(self, id_: str, workerinput: dict, setupstate, log_handlers: dict) -> None:
        self.gateway = _Gateway(id_)
        # What config.workerinput / workeroutput are on this lane (isolation.py, P10), so
        # worker_id, testrun_uid and xdist.get_xdist_worker_id() name this lane.
        self.workerinput = workerinput
        self.workeroutput: dict = {}
        # Same keys as xdist.remote.getinfodict(); pytest's reports.getworkerinfoline reads them.
        self.workerinfo = {
            "id": id_, "spec": self.gateway.spec, "version": sys.version,
            "version_info": tuple(sys.version_info), "sysplatform": sys.platform,
            "platform": platform.platform(), "executable": sys.executable, "cwd": os.getcwd(),
        }

        # Scheduler-facing: item indices to run, then SHUTDOWN.
        self.shutting_down = False
        self.queue = LaneQueue()
        # What the scheduler gave this lane and has not had back (completed or stolen),
        # and how often it gave something: scheduling.keep_lanes_fed reads both.
        self.outstanding = 0
        self.sends = 0
        # Single-process mode: called with the indices a steal removed (runner.py posts
        # them to the main thread, as xdist's worker sends its "unscheduled" event).
        self.unscheduled = None

        # Execution-facing: what a worker process would own.
        self.setupstate = setupstate
        # Per-lane FixtureDef state (isolation.py, P2), keyed weakly: pytest 9 makes a
        # FixtureDef per test (for `request`), and strong keys kept every one alive.
        self.fixture_state = weakref.WeakKeyDictionary()   # FixtureDef -> [cached_result, finalizers]
        self.fixture_attrs = weakref.WeakKeyDictionary()   # FixtureDef -> {attr: value}
        self.fixture_scopes: list = []  # scopes of the fixtures being set up now (patch guard)
        # This lane's own values of PER_LANE_ENVIRON keys, as os.environ shows them on the
        # lane (isolation.py, P6); None: deleted. A key not here has its default.
        self.environ: dict = {}
        self.current_index = None       # the item index this lane runs or last ran (hybrid reports)
        self.out = io.StringIO()
        self.err = io.StringIO()
        # contextlib.redirect_stdout/stderr targets entered on this lane, innermost last
        # (capture.py, P13): the lane's writes go there instead of its buffers.
        self.redirects: dict = {"out": [], "err": []}
        # sys.stdout.fileno() on this lane: a capture file per stream, read into the
        # buffers after each phase (capture.py), as pytest's fd capture would.
        self.fd_files: dict = {}
        # bytes written to sys.stdout.buffer: decoded incrementally, so a character
        # split across writes is not mangled.
        self.decoders: dict = {}
        self.log_handlers = log_handlers
        self.tmp_path_factory = None  # this lane's basetemp, created on first use (isolation.py)
        self.current_item = None      # the item this lane is running, if any
        self.tearing_down = False     # after an exception: not interrupted again (runner.py)

    def send_runtest_some(self, indices) -> None:
        indices = list(indices)
        self.sends += 1
        self.outstanding += len(indices)
        if indices:
            with self.queue.lock() as items:
                items.extend(indices)

    def send_runtest_all(self) -> None:  # used only by --dist each
        raise NotImplementedError("--dist each is not supported by lanes")

    def send_steal(self, indices) -> None:
        """Single-process mode: steal at once, reply through ``unscheduled``."""
        self.unscheduled(self.steal(indices))

    def steal(self, indices) -> list:
        """Remove the requested items from the queue: all of them, or none if any has
        left it already (it runs now, or is the lane's lookahead), as xdist's worker does.
        Safe from any thread: the lane takes items only under the queue's lock."""
        if not indices:
            return []
        requested = collections.Counter(indices)
        with self.queue.lock() as items:
            present = collections.Counter(i for i in items if i in requested)
            if any(present[k] < count for k, count in requested.items()):
                return []
            stolen = []
            remaining = []
            to_take = requested.copy()
            for i in items:
                if to_take.get(i, 0) > 0:
                    to_take[i] -= 1
                    stolen.append(i)
                else:
                    remaining.append(i)
            self.queue.replace(remaining)
            return stolen

    def shutdown(self) -> None:
        if not self.shutting_down:
            self.shutting_down = True
            self.queue.put(SHUTDOWN)

    def __repr__(self) -> str:
        return f"<ThreadNode {self.gateway.id}>"
