# Changelog

Versions follow [semantic versioning](https://semver.org). The version lives in
`pyproject.toml` only; merging a new version into `master` releases it and tags it
`vX.Y.Z` (see README → Releasing).

## 0.2.0

- Work stealing in every mode: `--dist worksteal` (and `--lanes-dist worksteal`), and
  custom schedulers that steal. A lane's queue is a port of xdist's worker queue; a
  steal is all or none, and never takes the running test or its lookahead. In hybrid
  mode a steal is a `lanes_steal` command answered with xdist's own `unscheduled` event
  (new probe: X5, `DSession.worker_unscheduled`).
- Fixed: a hybrid run could hang for good after a worker crashed late in the run.
  loadscope puts the crashed worker's whole workload back, finished scopes too, and the
  replacement's lanes each got one scope holding one remaining test or none: a lane
  cannot start its only test (it waits to learn the next one), and nothing asked for
  more. Lanes now ask the scheduler again while such a lane exists.
- Fixed: in hybrid mode, a worker crash while a replacement worker was still collecting
  could fail the run with INTERNALERROR (`KeyError` in loadscope, or DSession's
  `assert not crashitem` when the worker later finished). The scheduler now meets a
  worker's lanes only together with their collection.
- Fixed: in hybrid mode, a worker that died just after sending a lane's completion could
  fail the run with INTERNALERROR (`OSError: cannot send`): handling the completion
  sent that lane more work. The failed send is ignored and marks the dead worker's
  lanes shutting down so no further work or steals are sent to it before xdist's crash
  handling takes the work back. Plain `-n` is unchanged (it hangs the same way: an
  upstream candidate, CLAUDE.md backlog 8).
- Fixed: `monkeypatch.setitem`/`delitem` on shared dicts in `lanes_exclusive` or
  `lanes_allow_patches` tests corrupted the key name; `ReadWriteLock.exclusive()` could
  deadlock if interrupted while waiting; `StdioWatch` could false-positive when an
  exclusive test restored stdio concurrently; hardened error-list locking and early
  Ctrl-C event handling.

## 0.1.0

First release.

- Three modes from one xdist scheduler: `-n P` (plain xdist), `--lanes N` (one process,
  N thread lanes) and `-n P --lanes M` (P xdist processes × M lanes).
- A lane behaves like an xdist worker: xdist's own scheduler decides, fixtures of every
  scope are cached per lane, reporters see xdist's hook split, and with `--lanes` alone
  every lane is a node for xdist's controller hooks (`pytest_configure_node`,
  `pytest_testnodeready`, `pytest_xdist_node_collection_finished`, `pytest_testnodedown`). Report-log output is
  identical in all three modes.
- Fail closed: every pytest, pluggy and xdist internal used is probed at startup.
- Run-time integrity check: a report stream that does not match what the lanes ran fails
  the run (INTERNALERROR), in every mode.
- Per-lane state: output and log capture, `contextlib.redirect_stdout`, basetemp,
  `worker_id`/`workerinput`, `PYTEST_CURRENT_TEST` and `PYTEST_XDIST_WORKER`.
- Patch guard: a process-wide patch (mock, monkeypatch, direct environment writes,
  `os.chdir`) in a test that is not `lanes_exclusive` fails with instructions;
  `--lanes-allow-patches` opts out.
- Ctrl-C interrupts the running tests and runs their teardown, as pytest does. The
  interrupt lands only in the tests' own code, never inside a library lock.
- `--lanes-detect`: a sequential run that reports which tests and fixtures change
  process-wide state.
- Requires Python 3.12 or later. Compatible with pytest 8.0–9.x and pytest-xdist 3.6–3.x;
  tested on CPython 3.12, 3.13, 3.14 and 3.14t with pytest 8.0.2, 8.3.5, 8.4.2 and 9.1.1 and
  pytest-xdist 3.6.1, 3.7.0 and 3.8.0.
- MIT licence.
