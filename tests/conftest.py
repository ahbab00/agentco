"""Per-test isolation. Nothing one test starts or changes may reach the next test.

Found while chasing a flaky timer test: a send countdown (a daemon threading.Timer) armed by an earlier test was
still alive when later tests ran, and background threads from earlier tests kept logging after their test ended.
After every test this fixture:
  * stops every send countdown and every sending-switch expiry timer still armed (and reports which tests left one);
  * waits briefly for background threads the test started (Check mail, scoring, draft jobs) to finish;
  * restores AGENTCO_* environment variables, the config module, the approvals clock and the network resolver.
"""
from __future__ import annotations

import os
import socket
import threading
import time

import httplib2
import pytest

from agentco import approvals, config, net, sendcontrol
from agentco import sender as sender_mod

LEFT_RUNNING: list[tuple[str, int]] = []
THREAD_WAIT = 5.0          # seconds a test's own background threads get to finish after it


# ---- the real data folder is off limits ------------------------------------------------------------------------------
# Every test gets a temporary data dir (below), and this audit hook makes ANY open of a path under the real data/
# folder (read or write, files or SQLite) fail at once while tests run. Violations are also collected and fail the run.
REAL_DATA = os.path.normcase(os.path.abspath(str(config.ROOT / "data")))
DATA_VIOLATIONS: list[str] = []
_GUARD = {"on": False, "expected": 0}


def _under_real_data(path) -> str | None:
    if isinstance(path, int) or path is None:
        return None
    try:
        p = os.fsdecode(path)
    except TypeError:
        return None
    if p.startswith("file:"):                           # sqlite URIs
        p = p[5:].split("?", 1)[0]
    if p in ("", ":memory:"):
        return None
    full = os.path.normcase(os.path.abspath(p))
    return full if full == REAL_DATA or full.startswith(REAL_DATA + os.sep) else None


def _guard_hook(event, args):
    if not _GUARD["on"] or event not in ("open", "sqlite3.connect", "shutil.copyfile", "os.remove", "os.rename"):
        return
    hit = next((h for h in (_under_real_data(a) for a in args[:2]) if h), None)
    if hit:
        if not _GUARD["expected"]:
            DATA_VIOLATIONS.append(hit)
        raise PermissionError(f"a test tried to open the real data folder: {hit}")


import sys  # noqa: E402

sys.addaudithook(_guard_hook)


def pytest_sessionstart(session):
    _GUARD["on"] = True


def pytest_sessionfinish(session, exitstatus):
    _GUARD["on"] = False
    if DATA_VIOLATIONS:
        session.exitstatus = 1


class expect_real_data_refused:
    """Only for the guard's own test: the refusal is expected, so it is not recorded as a violation."""

    def __enter__(self):
        _GUARD["expected"] += 1

    def __exit__(self, *exc):
        _GUARD["expected"] -= 1
        return False


@pytest.fixture(autouse=True)
def _temp_data_dir(tmp_path, monkeypatch):
    """Every test gets its own data dir: the database, the log file and the attachment library all live in tmp."""
    data = tmp_path / "_data"
    data.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "DB_PATH", data / "agentco.db")
    monkeypatch.setattr(config, "LOG_PATH", data / "agentco.log.jsonl")
    monkeypatch.setattr(config, "ATTACH_DIR", tmp_path / "_attachments")
    monkeypatch.setenv("AGENTCO_DB", str(data / "agentco.db"))
    yield data


@pytest.fixture(autouse=True)
def _isolate_each_test(request, _temp_data_dir):
    env = {k: v for k, v in os.environ.items() if k.startswith("AGENTCO_")}
    cfg = {k: getattr(config, k) for k in dir(config) if k.isupper()}
    now_fn = approvals._now
    gai, retries = socket.getaddrinfo, httplib2.RETRIES
    threads_before = set(threading.enumerate())
    yield
    # 1. countdowns and expiry timers this test left armed
    left = sum(ps.cancel_all() for ps in list(sender_mod.LIVE_PENDING))
    for sw in list(sendcontrol.LIVE_SWITCHES):
        sw._cancel_timer()
    if left:
        LEFT_RUNNING.append((request.node.nodeid, left))
    # 2. background threads this test started
    deadline = time.monotonic() + THREAD_WAIT
    for t in threading.enumerate():
        if t in threads_before or t is threading.current_thread():
            continue
        if isinstance(t, threading.Timer):
            t.cancel()
        t.join(timeout=max(0.0, deadline - time.monotonic()))
    # 3. module-level state
    for k in [k for k in os.environ if k.startswith("AGENTCO_") and k not in env]:
        del os.environ[k]
    os.environ.update(env)
    for k, v in cfg.items():
        setattr(config, k, v)
    approvals._now = now_fn
    if net.ipv4_resolver_active():
        net.uninstall_ipv4_resolver()
    socket.getaddrinfo, httplib2.RETRIES = gai, retries




# ---- a manual scheduler and clock for timer tests: no real sleeps ----------------------------------------------------
class ManualJob:
    def __init__(self, delay, fn, args):
        self.delay, self.fn, self.args, self.cancelled, self.runs = delay, fn, args, False, 0

    def cancel(self):
        self.cancelled = True

    def run(self):
        self.runs += 1
        return self.fn(*self.args)


class ManualScheduler:
    """Stands in for ThreadScheduler: records each countdown; the test decides when (and whether) it fires."""

    def __init__(self):
        self.jobs: list[ManualJob] = []

    def schedule(self, delay, fn, *args):
        job = ManualJob(delay, fn, args)
        self.jobs.append(job)
        return job

    def fire_all(self):
        """Fire every countdown that was not cancelled, like time passing past all of them."""
        return [j.run() for j in list(self.jobs) if not j.cancelled]


class FakeUTC:
    """approvals._now replacement: a fixed UTC time that only moves when the test says so."""

    def __init__(self):
        from datetime import datetime, timezone
        self.t = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        from datetime import timedelta
        self.t = self.t + timedelta(seconds=seconds)


@pytest.fixture
def manual_scheduler():
    return ManualScheduler()


@pytest.fixture
def fake_utc(monkeypatch):
    clock = FakeUTC()
    monkeypatch.setattr(approvals, "_now", clock)
    return clock


def pytest_terminal_summary(terminalreporter):          # noqa: F811  (extends the summary above)
    if LEFT_RUNNING:
        terminalreporter.write_line(
            f"isolation: {len(LEFT_RUNNING)} test(s) left send countdowns armed; they were stopped after the test "
            f"(first: {LEFT_RUNNING[0][0]})")
    if DATA_VIOLATIONS:
        terminalreporter.write_line(
            f"DATA GUARD: {len(DATA_VIOLATIONS)} attempt(s) to open the real data folder; the run FAILS. "
            f"First: {DATA_VIOLATIONS[0]}", red=True)
