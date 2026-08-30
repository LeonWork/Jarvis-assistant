"""Unit tests for core/service_health_monitor — launchd job health detection.

No launchctl calls and no real jarvis.db: parse_* is exercised against captured
`launchctl print` text, and check_once runs against an injected in-memory sqlite
connection with an injected parsed state, so the whole transition/logging path is
deterministic and offline (matches the $0-API constraint)."""
import sqlite3

import pytest

from core import service_health_monitor as shm

# ── Real `launchctl print` fragments (captured from the live job) ────────────
RUNNING_TEXT = """\
com.jarvis.assistant = {
	state = running
	program = /bin/bash
	runs = 1
	pid = 34656
	last exit code = (never exited)
}
"""

STOPPED_TEXT = """\
com.jarvis.assistant = {
	state = not running
	runs = 3
	last exit code = 1
}
"""

ABSENT_TEXT = "Could not find service \"com.jarvis.assistant\" in domain for login"


# ── parse_job_state ──────────────────────────────────────────────────────────
def test_parse_running():
    s = shm.parse_job_state(0, RUNNING_TEXT)
    assert s == {"present": True, "running": True, "pid": 34656, "last_exit": None}


def test_parse_stopped_with_exit_code():
    s = shm.parse_job_state(0, STOPPED_TEXT)
    assert s == {"present": True, "running": False, "pid": None, "last_exit": 1}


def test_parse_absent_on_nonzero_rc():
    # A non-zero return code means launchd has no such service, regardless of text.
    s = shm.parse_job_state(1, ABSENT_TEXT)
    assert s == {"present": False, "running": False, "pid": None, "last_exit": None}


# ── canonical_status ─────────────────────────────────────────────────────────
def test_canonical_running_includes_pid():
    assert shm.canonical_status({"present": True, "running": True, "pid": 42}) == "running:42"


def test_canonical_stopped_and_absent():
    assert shm.canonical_status({"present": True, "running": False, "pid": None}) == "stopped"
    assert shm.canonical_status({"present": False}) == "absent"


# ── classify_event ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("prev,new,expected", [
    (None, "running:1", "baseline"),
    (None, "absent", "baseline"),
    ("running:1", "stopped", "stopped"),
    ("running:1", "absent", "unloaded"),
    ("running:1", "running:2", "restarted"),
    ("stopped", "running:9", "recovered"),
    ("absent", "running:9", "recovered"),
])
def test_classify_event(prev, new, expected):
    assert shm.classify_event(prev, new) == expected


# ── check_once (injected conn + injected state) ──────────────────────────────
@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    yield c
    c.close()


def _rows(conn):
    return conn.execute(
        "SELECT event, status, pid, last_exit FROM service_health ORDER BY id"
    ).fetchall()


def test_first_observation_records_baseline_not_alert(conn):
    ev = shm.check_once(conn, state={"present": True, "running": True, "pid": 100})
    assert ev["event"] == "baseline"
    assert _rows(conn) == [("baseline", "running:100", 100, None)]


def test_steady_state_records_nothing(conn):
    st = {"present": True, "running": True, "pid": 100}
    shm.check_once(conn, state=st)               # baseline
    ev = shm.check_once(conn, state=dict(st))    # unchanged
    assert ev is None
    assert len(_rows(conn)) == 1  # no second row


def test_running_to_stopped_logs_stopped(conn):
    shm.check_once(conn, state={"present": True, "running": True, "pid": 100})
    ev = shm.check_once(conn, state={"present": True, "running": False,
                                     "pid": None, "last_exit": 1})
    assert ev["event"] == "stopped"
    assert _rows(conn)[-1] == ("stopped", "stopped", None, 1)


def test_running_to_absent_logs_unloaded(conn):
    shm.check_once(conn, state={"present": True, "running": True, "pid": 100})
    ev = shm.check_once(conn, state={"present": False})
    assert ev["event"] == "unloaded"
    assert _rows(conn)[-1][:2] == ("unloaded", "absent")


def test_pid_change_logs_restarted(conn):
    shm.check_once(conn, state={"present": True, "running": True, "pid": 100})
    ev = shm.check_once(conn, state={"present": True, "running": True, "pid": 200})
    assert ev["event"] == "restarted"
    assert _rows(conn)[-1] == ("restarted", "running:200", 200, None)


def test_recovery_after_stop_logs_recovered(conn):
    shm.check_once(conn, state={"present": True, "running": True, "pid": 100})
    shm.check_once(conn, state={"present": False})            # unloaded
    ev = shm.check_once(conn, state={"present": True, "running": True, "pid": 300})
    assert ev["event"] == "recovered"
