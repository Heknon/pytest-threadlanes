"""Getting a real xdist scheduler to drive lanes (touchpoints X1 and P5).

Lanes never make scheduling decisions of their own. They build the scheduler
the same way xdist does, through the ``pytest_xdist_make_scheduler`` hook, and
fall back to the built-in class named by ``--lanes-dist``. The same
user-supplied scheduler therefore works under ``-n``, ``--lanes`` and hybrid.
"""
from __future__ import annotations

import pytest

SUPPORTED_DIST = ("load", "loadscope", "loadfile", "loadgroup", "worksteal")


def builtin_dist(config) -> str:
    """The built-in scheduler to fall back to: --lanes-dist, else xdist's --dist, else load."""
    dist = config.getoption("lanes_dist") or config.getoption("dist", "no")
    if dist in (None, "no"):
        return "load"
    if dist not in SUPPORTED_DIST:
        raise pytest.UsageError(f"--dist {dist} is not supported by lanes "
                                f"(supported: {', '.join(SUPPORTED_DIST)})")
    return dist
UNSUPPORTED_SCHEDULERS = ("EachScheduling",)

#: X1: what lanes call on a scheduler. Probed on each instance, never by import
#: name (xdist 3.6.1 lacks some module-level helpers). A scheduler that steals
#: (``node.send_steal``) also needs ``remove_pending_tests_from_node``, as under xdist.
SCHEDULER_PROTOCOL = ("add_node", "add_node_collection", "schedule", "mark_test_complete",
                      "remove_node", "tests_finished", "collection_is_completed", "has_pending",
                      "nodes")


def check_scheduler(sched) -> None:
    """X1, on the scheduler instance (custom schedulers too), and the unsupported modes."""
    missing = [m for m in SCHEDULER_PROTOCOL if not hasattr(sched, m)]
    if missing:
        raise pytest.UsageError(f"pytest-threadlanes: scheduler {type(sched).__name__} lacks {missing}")
    reject_unsupported(sched)


def reject_unsupported(sched) -> None:
    """Refuse each schedulers, subclasses included (by the class hierarchy's
    names: xdist's classes are not importable by one path on every version)."""
    names = {cls.__name__ for cls in type(sched).__mro__}
    unsupported = names & set(UNSUPPORTED_SCHEDULERS)
    if unsupported:
        raise pytest.UsageError(f"{type(sched).__name__} ({', '.join(sorted(unsupported))}) "
                                f"is not supported by lanes")


def keep_lanes_fed(sched, nodes) -> None:
    """Never leave a lane holding one queued test it cannot start.

    A lane, like an xdist worker, starts a test only once it knows the next one (or
    that there is none), because that decides what to tear down. So a lane that is
    not shutting down and was given at most one test it has not finished waits until
    the scheduler gives it more. xdist's schedulers give more only when a node finishes
    a test, so such a lane can wait for good. That happens when a crashed worker's
    lanes are replaced: loadscope puts the crashed worker's whole workload back on its
    queue (finished scopes too), and ``schedule()`` gives each new lane one scope,
    which may hold one remaining test or none. The run then hung, with work queued.

    Here the scheduler is asked again, with ``schedule()``, which after the first
    distribution only tops nodes up or shuts them down, and which DSession itself calls
    whenever a node joins. Repeated while it gives out or shuts down anything.
    ``nodes``: the live lanes; each counts ``outstanding`` and ``sends``.
    """
    collection = getattr(sched, "collection", None)
    n_items = len(collection) if isinstance(collection, (list, tuple)) else 0
    limit = max(4 * len(nodes) + 64, n_items + len(nodes) + 64)
    for _ in range(limit):     # each round hands out a scope or a shutdown
        if not sched.collection_is_completed:
            return
        if not any(n.outstanding <= 1 and not n.shutting_down for n in nodes):
            return
        before = [(n.sends, n.shutting_down) for n in nodes]
        sched.schedule()
        if [(n.sends, n.shutting_down) for n in nodes] == before:
            return


def make_scheduler(config, numnodes: int):
    """Build the run's scheduler for ``numnodes`` lanes in this process."""
    from xdist.remote import Producer
    from xdist.scheduler import (
        LoadFileScheduling,
        LoadGroupScheduling,
        LoadScheduling,
        LoadScopeScheduling,
        WorkStealingScheduling,
    )

    builtin = {"load": LoadScheduling, "loadscope": LoadScopeScheduling,
               "loadfile": LoadFileScheduling, "loadgroup": LoadGroupScheduling,
               "worksteal": WorkStealingScheduling}
    opt = config.option
    # xdist schedulers size themselves from --tx: present N lanes as N nodes, then restore.
    saved = getattr(opt, "tx", None)
    opt.tx = [f"{numnodes}*popen"]
    try:
        log = Producer("lanessched", enabled=False)
        sched = config.hook.pytest_xdist_make_scheduler(config=config, log=log)
        if sched is None:
            sched = builtin[builtin_dist(config)](config, log)
    finally:
        opt.tx = saved

    check_scheduler(sched)
    sched.numnodes = numnodes
    return sched


class _Loadgroup:
    """The one config value xdist's worker hook reads: ``--dist loadgroup`` is on."""

    @staticmethod
    def getvalue(name):
        return name == "loadgroup"


def add_group_suffix(items) -> None:
    """P5: append ``@group`` to xdist_group-marked nodeids with xdist's own worker code
    (``WorkerInteractor.pytest_collection_modifyitems``, which does not use ``self``), so
    nodeids match an ``-n --dist loadgroup`` run of the installed xdist: 3.6 takes the
    closest mark, 3.8 every mark."""
    from xdist.remote import WorkerInteractor

    WorkerInteractor.pytest_collection_modifyitems(None, _Loadgroup(), items)
