"""Hybrid mode, controller side (``-n P --lanes M``): real xdist, virtual lanes.

The controller is xdist's own ``DSession``, with real worker processes, crash
detection and worker replacement. We wrap whatever scheduler
``pytest_xdist_make_scheduler`` returns in a ``LaneMux``:

* toward ``DSession``, the mux presents the P real workers;
* toward the scheduler, it presents P x M ``LaneProxy`` virtual nodes.

``LaneProxy.send_runtest_some()`` becomes a ``lanes_runtests`` command to the
worker process (handled in ``worker.py``), and ``mark_test_complete`` is routed
back to the lane that owns the item. ``send_steal()`` becomes ``lanes_steal``;
the worker answers with xdist's ``unscheduled`` event, which DSession hands to
``LaneMux.remove_pending_tests_from_node`` with the worker, and the mux gives it
to the lane that was asked (a worker answers its steals in order).

Touchpoints: X3 (``DSession.handle_crashitem``), X4 (the WorkerController
attributes that ``LaneProxy`` mirrors) and X5 (``DSession.worker_unscheduled``,
which brings a steal's answer back).
"""
from __future__ import annotations

import collections
import os
import sys
from types import SimpleNamespace

import pytest

from .scheduling import check_scheduler, keep_lanes_fed


class LaneProxy:
    """Virtual node: one lane inside one xdist worker process.

    Carries the worker-facing attributes of xdist's WorkerController, so that a
    custom scheduler (or a plugin) reading them sees a worker. ``workerinput`` is
    the process's own, with this lane's id and the total lane count.
    ``workerinfo`` and ``workeroutput`` are the process's.
    """

    def __init__(self, wc, lane: int, mux) -> None:
        self.wc = wc              # xdist's WorkerController for the process
        self.lane = lane
        self.mux = mux
        self.gateway = SimpleNamespace(id=f"{wc.gateway.id}.ln{lane}", spec=wc.gateway.spec)
        self.workerinput = {**wc.workerinput, "workerid": self.gateway.id,
                            "workercount": mux.total_lanes}
        self._shutting_down = False
        self.outstanding = 0      # given and not yet completed or stolen (keep_lanes_fed)
        self.sends = 0
        self.collected = False    # the scheduler has this lane's collection (add_node_collection)

    @property
    def shutting_down(self) -> bool:
        """Also when xdist knows the worker is down or told to shut down (its own
        ``shutting_down``): a completion still queued from a sibling lane must not make
        the scheduler send work to a dead worker (INTERNALERROR), or to one draining
        after ``--maxfail``."""
        return self._shutting_down or bool(getattr(self.wc, "shutting_down", False))

    @shutting_down.setter
    def shutting_down(self, value: bool) -> None:
        self._shutting_down = value

    @property
    def workerinfo(self):  # set on the WorkerController by DSession before add_node
        return {**self.wc.workerinfo, "id": self.gateway.id, "spec": self.gateway.spec}

    @property
    def workeroutput(self):  # like the WorkerController's: exists once the process finished
        return self.wc.workeroutput

    def send_runtest_some(self, indices) -> None:
        indices = list(indices)
        for i in indices:
            self.mux.owner[i] = self
        self.sends += 1
        self.outstanding += len(indices)
        if indices:
            self._send("lanes_runtests", lane=self.lane, indices=indices)

    def _send(self, name, **kwargs) -> None:
        """Send to the worker process; it may have died and xdist not know yet.

        A worker can die just after one lane's completion was sent: handling that
        completion gives the lane more work, and the send fails (OSError, seen as
        INTERNALERROR in crash stress runs; one process with several lanes busy makes
        it likelier than plain xdist's one test per process). xdist's own
        ``WorkerController.shutdown`` ignores OSError for the same reason. Its crash
        handling follows (``worker_errordown``, then ``LaneMux.remove_node``): the
        scheduler takes back this lane's work, as for any lane of a crashed process.
        """
        try:
            self.wc.sendcommand(name, **kwargs)
        except OSError:
            # The worker's channel is broken: every lane in this process is dead, so
            # stop feeding or stealing for any of them until worker_errordown arrives.
            for v in self.mux.vnodes.get(self.wc, ()):
                v._shutting_down = True

    def send_runtest_all(self) -> None:
        raise NotImplementedError("--dist each is not supported by lanes")

    def send_steal(self, indices) -> None:
        self.mux.steals[self.wc].append(self)   # a dead worker's are dropped in remove_node
        self._send("lanes_steal", lane=self.lane, indices=list(indices))

    def shutdown(self) -> None:
        if not self._shutting_down:
            self._shutting_down = True
            if not self.wc.shutting_down:
                self._send("lanes_shutdown", lane=self.lane)

    def __repr__(self) -> str:
        return f"<LaneProxy {self.gateway.id}>"


class LaneMux:
    """Presents real xdist workers to DSession, and P x M lanes to the real scheduler."""

    def __init__(self, inner, lanes_per_worker: int, config) -> None:
        self.inner = inner
        self.m = lanes_per_worker
        self.config = config
        self.vnodes: dict = {}   # WorkerController -> [LaneProxy]
        self.owner: dict = {}    # item index -> LaneProxy that is running it
        self.steals = collections.defaultdict(collections.deque)  # WorkerController -> asked lanes
        self._scheduled = False  # DSession's first schedule() has happened
        inner.numnodes = self.total_lanes = inner.numnodes * lanes_per_worker

    # --- the DSession-facing surface (every attribute DSession reads) ---
    @property
    def nodes(self):
        return list(self.vnodes)

    @property
    def collection_is_completed(self):
        return self.inner.collection_is_completed

    @property
    def tests_finished(self):
        return self.inner.tests_finished

    @property
    def has_pending(self):
        return self.inner.has_pending

    def add_node(self, wc) -> None:
        """A worker is up: its lanes join the scheduler with its collection.

        xdist adds a node at workerready and its collection at collectionfinish. A
        replacement worker's lanes known to the scheduler in between got work there:
        after another worker crashed, loadscope's ``remove_node`` rescheduled onto every
        node, assigned a scope to an uncollected lane, then raised KeyError (no
        collection yet). DSession's ``worker_errordown`` ignores that KeyError, and the
        scope stayed assigned and never sent: the worker later finished cleanly and
        DSession failed ``assert not crashitem``. ``schedule()`` in that window raised
        the same KeyError (INTERNALERROR). So the scheduler meets a lane only once it
        can be given work.
        """
        self.vnodes[wc] = [LaneProxy(wc, i, self) for i in range(self.m)]

    def add_node_collection(self, wc, ids) -> None:
        for v in self.vnodes[wc]:
            self.inner.add_node(v)
            self.inner.add_node_collection(v, ids)
            v.collected = True

    def schedule(self) -> None:
        self.inner.schedule()
        self._scheduled = True
        self._keep_fed()

    def mark_test_complete(self, wc, item_index, duration=0) -> None:
        lane = self.owner[item_index]
        lane.outstanding -= 1
        self.inner.mark_test_complete(lane, item_index, duration)
        self._keep_fed()

    def _keep_fed(self) -> None:
        """scheduling.keep_lanes_fed over the lanes the scheduler knows (collected:
        see add_node); DSession then sees tests_finished as usual and shuts the
        workers down."""
        lanes = [v for vs in self.vnodes.values() for v in vs if v.collected]
        if self._scheduled:
            keep_lanes_fed(self.inner, lanes)

    def remove_node(self, wc):
        """A worker process died: remove all its lanes from the scheduler."""
        lanes = self.vnodes.pop(wc)
        self.steals.pop(wc, None)          # a dead worker answers no steal
        # All of them are dead: mark them first, or removing one lets the scheduler
        # reschedule its tests onto a dead sibling (send fails: INTERNALERROR, run over).
        for v in lanes:
            v.shutting_down = True
        live = set(self.inner.nodes)
        crashes = [c for c in (self.inner.remove_node(v) for v in lanes if v in live) if c]
        if len(crashes) > 1:
            # DSession reports one crashed item per worker; report the other lanes' ourselves.
            dsession = self.config.pluginmanager.get_plugin("dsession")
            for c in crashes[1:]:
                dsession.handle_crashitem(c, wc)                                     # X3
        self._keep_fed()
        return crashes[0] if crashes else None

    def remove_pending_tests_from_node(self, wc, indices) -> None:
        """A worker's answer to the oldest steal sent to it (DSession.worker_unscheduled)."""
        lane = self.steals[wc].popleft()
        lane.outstanding -= len(indices)
        self.inner.remove_pending_tests_from_node(lane, indices)
        self._keep_fed()

    def __getattr__(self, name):
        return getattr(self.inner, name)


#: Interpreter flags lanes depend on, with the environment variable that sets each one
#: in a new interpreter. xdist starts its workers without the controller's -X options.
PROPAGATED_FLAGS = (("context_aware_warnings", "PYTHON_CONTEXT_AWARE_WARNINGS"),
                    ("thread_inherit_context", "PYTHON_THREAD_INHERIT_CONTEXT"))


def propagate_interpreter_flags() -> dict:
    """Set the environment so xdist's workers get the controller's flags.

    Returns the previous values, for ``restore_environment``. Without this,
    ``python -X context_aware_warnings=1 -m pytest -n 2 --lanes 4`` had every
    worker refuse to run: the flag reached the controller only.
    """
    previous = {}
    for flag, variable in PROPAGATED_FLAGS:
        if getattr(sys.flags, flag, False):
            previous[variable] = os.environ.get(variable)
            os.environ[variable] = "1"
    return previous


def restore_environment(previous: dict) -> None:
    for variable, value in previous.items():
        if value is None:
            os.environ.pop(variable, None)
        else:
            os.environ[variable] = value


class LanesController:
    """Plugin registered on the hybrid controller: wraps the scheduler in a LaneMux.

    It passes the controller's interpreter flags to the workers
    (``propagate_interpreter_flags``), and makes a worker's INTERNALERROR fail the run. xdist's controller prints
    it (via ``pytest_internalerror``) and carries on, and the run can still exit 0
    (xdist 3.8.0). A worker's lanes report a failed integrity check that way
    (integrity.py), and such a run must not look green.
    """

    def __init__(self, config) -> None:
        self.m = config.getoption("lanes")
        self.internal_error = False
        self._environment = propagate_interpreter_flags()

    def pytest_unconfigure(self, config):
        restore_environment(self._environment)

    def pytest_internalerror(self, excrepr, excinfo):
        self.internal_error = True

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session):
        if self.internal_error:
            session.exitstatus = pytest.ExitCode.INTERNAL_ERROR

    @pytest.hookimpl(wrapper=True)
    def pytest_xdist_make_scheduler(self, config, log):
        sched = yield                       # whatever xdist or your conftest returned
        check_scheduler(sched)
        return LaneMux(sched, self.m, config)
