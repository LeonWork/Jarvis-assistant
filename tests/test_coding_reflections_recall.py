"""Tests for the self-coder's coding_reflections COLD-START recall (Step 4).

At the start of a coding task, the self-coder should surface prior attempts that
did NOT cleanly succeed and are relevant to the current task, so the model does
not repeat known dead-ends. This is a direct SQL read + prompt prepend — no new
SDK/memory infrastructure.

Design notes pinned by these tests (see _recall_failed_attempts):
  • The real coding_reflections table has ZERO 'failed' rows — the actual
    "did not fully succeed" signal is 'partial' (hit iteration/budget limit).
    So recall queries outcome IN ('failed','partial'), never just 'failed',
    otherwise it would inject nothing.
  • 'passed' rows are never recalled (we surface mistakes, not successes).
  • Relevance-filtered by keyword overlap between the task and each row's
    task/files, capped at max_inject, so an UNRELATED task pulls in nothing
    (bounded prompt) — the prod rows are 10 near-identical "hit budget limit"
    routing fixes, which must not all be dumped into every prompt.
  • Any DB error returns "" — recall must never break execute_task.

These tests never mock the recall/relevance logic; they seed a real in-memory
sqlite with the real schema and exercise the actual method.

Run: pytest tests/test_coding_reflections_recall.py -v
"""

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents import self_coder
from agents.self_coder import SelfCoder


# ─────────────────────────────────────────────────────────────────────────────
# In-memory coding_reflections, mirroring memory.memory.get_connection's schema
# and row_factory (sqlite3.Row). We monkeypatch get_connection where the method
# imports it (memory.memory.get_connection).
# ─────────────────────────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE coding_reflections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT,
    task_description TEXT NOT NULL,
    files_changed TEXT,
    outcome TEXT NOT NULL,
    new_capability TEXT
)
"""


class _DB:
    """A temp-file sqlite whose get_connection() returns a FRESH connection each
    call (row_factory=sqlite3.Row), exactly like memory.memory.get_connection —
    so the method's conn.close() behaves as it does in production."""

    def __init__(self, path):
        self.path = str(path)
        c = self._connect()
        c.executescript(_SCHEMA)
        c.commit()
        c.close()

    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def seed(self, rows):
        c = self._connect()
        for r in rows:
            c.execute(
                "INSERT INTO coding_reflections "
                "(timestamp, task_description, files_changed, outcome, new_capability) "
                "VALUES (?,?,?,?,?)",
                (r["timestamp"], r["task"], r.get("files", ""), r["outcome"],
                 r.get("cap", "")),
            )
        c.commit()
        c.close()


@pytest.fixture
def db(monkeypatch, tmp_path):
    d = _DB(tmp_path / "reflections.db")
    import memory.memory as mem
    monkeypatch.setattr(mem, "get_connection", d._connect)
    return d


@pytest.fixture
def coder():
    # No __init__ → no SQLite/network side effects, matching test_self_coder.py.
    return SelfCoder.__new__(SelfCoder)


def _row(task, outcome, files="", cap="", timestamp="2026-06-15 06:00"):
    return {"task": task, "outcome": outcome, "files": files, "cap": cap,
            "timestamp": timestamp}


class TestRecallFailedAttempts:
    def test_empty_table_returns_empty(self, coder, db):
        assert coder._recall_failed_attempts("add a spotify shuffle feature") == ""

    def test_passed_rows_are_never_recalled(self, coder, db):
        db.seed([_row("add spotify shuffle playback control", "passed",
                      files="tools/spotify.py", cap="done")])
        assert coder._recall_failed_attempts("add spotify shuffle feature") == ""

    def test_relevant_partial_row_is_injected(self, coder, db):
        db.seed([_row("add spotify shuffle and queue control to the player",
                      "partial", files="tools/spotify.py",
                      cap="Hit iteration/budget limit.")])
        out = coder._recall_failed_attempts("add a spotify shuffle feature")
        assert out != ""
        assert "spotify" in out.lower()
        assert "PARTIAL" in out

    def test_failed_outcome_is_recalled_too(self, coder, db):
        db.seed([_row("wire up the calendar sync reminder flow", "failed",
                      files="tools/calendar.py", cap="tests failed")])
        out = coder._recall_failed_attempts("fix the calendar sync reminder bug")
        assert "FAILED" in out
        assert "calendar" in out.lower()

    def test_irrelevant_rows_are_excluded(self, coder, db):
        # A partial row about routing has no overlap with a spotify task.
        db.seed([_row("read voice_assistant routing for 'wait for her reply'",
                      "partial", files="voice/voice_assistant.py",
                      cap="Hit iteration/budget limit.")])
        assert coder._recall_failed_attempts("add a spotify shuffle feature") == ""

    def test_bounded_to_max_inject(self, coder, db):
        # Ten relevant partial rows must not all be injected.
        db.seed([
            _row(f"improve spotify playback control variant {i}", "partial",
                 files="tools/spotify.py", cap="Hit iteration/budget limit.",
                 timestamp=f"2026-06-15 06:{i:02d}")
            for i in range(10)
        ])
        out = coder._recall_failed_attempts("add spotify playback control",
                                            max_inject=3)
        # One bullet per injected row.
        assert out.count("\n- ") <= 3

    def test_db_error_returns_empty(self, coder, monkeypatch):
        import memory.memory as mem
        def boom():
            raise sqlite3.OperationalError("db locked")
        monkeypatch.setattr(mem, "get_connection", boom)
        # Must never raise — recall failing cannot break the coding loop.
        assert coder._recall_failed_attempts("anything") == ""

    def test_output_is_bounded_and_labelled(self, coder, db):
        db.seed([_row("add spotify shuffle control to the player ui", "partial",
                      files="tools/spotify.py", cap="Hit iteration/budget limit.")])
        out = coder._recall_failed_attempts("spotify shuffle player")
        # A clear, bounded header so the model reads it as guidance, not as task.
        assert out.lower().startswith(("past", "⚠️ past", "note")) or "do not repeat" in out.lower()
        assert len(out) < 4000


# ─────────────────────────────────────────────────────────────────────────────
# Wiring: execute_task prepends the recall block on the BUILD path, and NOT on
# the read-only inspect path. Drives the real loop with a faked call_claude
# (mirrors test_self_coder.py's harness) and captures the first user turn.
# ─────────────────────────────────────────────────────────────────────────────

class _Usage:
    input_tokens = 1
    output_tokens = 1
    cache_read_input_tokens = 0
    cache_creation_input_tokens = 0


class _TextBlock:
    type = "text"
    def __init__(self, text):
        self.text = text


class _EndTurn:
    stop_reason = "end_turn"
    usage = _Usage()
    def __init__(self):
        self.content = [_TextBlock("done")]


class TestRecallWiredIntoExecuteTask:
    def _drive(self, monkeypatch, db, read_only):
        db.seed([_row("add spotify shuffle and queue control to the player",
                      "partial", files="tools/spotify.py",
                      cap="Hit iteration/budget limit.")])
        captured = {}

        # The recall block is prepended to the prompt BEFORE the agentic loop is
        # entered, so capture it at that seam — _run_agentic_task's `prompt` — and
        # short-circuit the loop with a canned result (no CLI, no API billed).
        async def fake_run(self_, prompt, **kwargs):
            captured.setdefault("first_user", prompt)
            return {"input_tokens": 1, "output_tokens": 1, "cache_read": 0,
                    "cache_write": 0, "final_text": "done",
                    "over_budget": False, "is_error": False}
        monkeypatch.setattr(SelfCoder, "_run_agentic_task", fake_run)
        monkeypatch.setattr(self_coder.langfuse_tracing, "record_generation",
                            lambda *a, **k: None)
        sc = SelfCoder.__new__(SelfCoder)
        sc.model = self_coder.MODEL_COMPLEX
        sc.jarvis_dir = self_coder.JARVIS_DIR
        sc._today_spend = lambda: 0.0
        sc._record_spend = lambda amount=0.0: 0.0
        sc.execute_task("add a spotify shuffle feature", read_only=read_only,
                        _log_reflection=False, max_iterations=1)
        return captured["first_user"]

    def test_build_task_gets_recall_prepended(self, db, monkeypatch):
        first_user = self._drive(monkeypatch, db, read_only=False)
        assert "do not repeat" in first_user.lower()
        assert "spotify" in first_user.lower()
        # The actual task still follows the prepended guidance.
        assert first_user.strip().endswith("add a spotify shuffle feature")

    def test_read_only_task_gets_no_recall(self, db, monkeypatch):
        first_user = self._drive(monkeypatch, db, read_only=True)
        assert "do not repeat" not in first_user.lower()
        assert first_user == "add a spotify shuffle feature"
