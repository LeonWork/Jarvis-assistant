"""Error-visibility fix: the bare except in core/jarvis.py must log the real
exception (with traceback) and return a generic, mode-specific message instead of
raw exception text. Real code paths — call_brain is monkeypatched to raise, which
is exactly what a post-retry API failure does."""
import logging
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))


class _Capture(logging.Handler):
    """Attach directly to the jarvis.brain logger (propagate=False blocks caplog)."""
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def brain_capture():
    from core.brain_logging import get_brain_logger
    log = get_brain_logger()
    cap = _Capture()
    log.addHandler(cap)
    try:
        yield cap
    finally:
        log.removeHandler(cap)


def _make_brain(monkeypatch):
    import core.jarvis as jarvis_mod
    # call_brain raising is exactly the real failure mode (API error after retries).
    def _boom(**kwargs):
        raise ValueError("upstream 400 raw detail SHOULD NOT REACH USER")
    monkeypatch.setattr(jarvis_mod, "call_brain", _boom)
    return jarvis_mod.JarvisBrain()


def test_voice_error_returns_generic_message_not_raw(monkeypatch, brain_capture):
    brain = _make_brain(monkeypatch)
    out = brain._think("what's the weather", voice_mode=True)
    assert "SHOULD NOT REACH USER" not in out
    assert "ValueError" not in out
    assert "logged" in out.lower()  # graceful, acknowledges it was recorded


def test_text_error_returns_different_generic_message(monkeypatch, brain_capture):
    brain = _make_brain(monkeypatch)
    voice = brain._think("hi", voice_mode=True)
    text = brain._think("hi", voice_mode=False)
    assert voice != text  # mode-specific
    assert "SHOULD NOT REACH USER" not in text


def test_error_logged_at_error_level_with_traceback(monkeypatch, brain_capture):
    brain = _make_brain(monkeypatch)
    brain._think("hi", voice_mode=False)
    errs = [r for r in brain_capture.records if r.levelno == logging.ERROR]
    assert errs, "an ERROR record must be logged"
    r = errs[0]
    assert r.exc_info is not None, "traceback must be captured (logger.exception)"
    assert r.exc_info[0] is ValueError
    msg = r.getMessage()
    assert "text" in msg  # route context present


def _seed_api_errors_db(tmp_path, monkeypatch):
    """Point api_error_monitor at a temp jarvis.db with an api_errors table."""
    import core.api_error_monitor as mon
    db = tmp_path / "jarvis.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(mon, "get_connection", _conn)
    conn = _conn()
    conn.execute("""CREATE TABLE IF NOT EXISTS api_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
        error_type TEXT NOT NULL, model TEXT NOT NULL, detail TEXT DEFAULT '')""")
    conn.commit(); conn.close()
    return mon


def _insert_error(mon, error_type, model):
    conn = mon.get_connection()
    conn.execute("INSERT INTO api_errors (timestamp, error_type, model, detail) "
                 "VALUES ('2026-08-03T00:00:00Z', ?, ?, '')", (error_type, model))
    conn.commit(); conn.close()


def test_check_once_reports_and_advances(tmp_path, monkeypatch, brain_capture):
    mon = _seed_api_errors_db(tmp_path, monkeypatch)
    _insert_error(mon, "overloaded_error", "claude-opus-4-8")
    count, hw = mon.check_once(0)
    assert count == 1 and hw >= 1
    errs = [r for r in brain_capture.records if r.levelno == logging.ERROR]
    assert errs and "overloaded_error" in errs[-1].getMessage()
    assert "claude-opus-4-8" in errs[-1].getMessage()


def test_check_once_quiet_when_no_new_rows(tmp_path, monkeypatch, brain_capture):
    mon = _seed_api_errors_db(tmp_path, monkeypatch)
    _insert_error(mon, "APIError", "claude-sonnet-5")
    count1, hw1 = mon.check_once(0)
    before = len(brain_capture.records)
    count2, hw2 = mon.check_once(hw1)
    assert count2 == 0 and hw2 == hw1
    assert len(brain_capture.records) == before, "no new rows → no new log line"


def test_current_high_water_empty_is_zero(tmp_path, monkeypatch):
    mon = _seed_api_errors_db(tmp_path, monkeypatch)
    assert mon.current_high_water() == 0
    _insert_error(mon, "APIError", "m")
    assert mon.current_high_water() == 1


def test_api_errors_write_path_still_lands(tmp_path, monkeypatch):
    """(c) The api_errors write mechanism is unchanged and still records a row —
    exercises the REAL core.api_client._log_error against a temp DB."""
    import core.api_client as api
    db = tmp_path / "jarvis.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(api, "get_connection", _conn)
    api._log_error("APIError", "claude-opus-4-8", "boom detail")
    conn = _conn()
    rows = conn.execute("SELECT error_type, model FROM api_errors").fetchall()
    conn.close()
    assert len(rows) == 1 and rows[0]["error_type"] == "APIError"
