"""Tests for the self-coder's cold-start REUSE loop (_recall_prior_wins).

Companion to test_coding_reflections_recall.py. Where that suite covers the
NEGATIVE signal (relevant prior FAILURES → "don't repeat dead-ends"), this
suite covers the POSITIVE signal added by the reuse loop:

  • relevant prior SUCCESSES ('passed') are surfaced, keyword-filtered exactly
    like the failed-recall, so an UNRELATED task pulls in nothing (bounded);
  • recent auto_fixes are surfaced by RECENCY (a different domain — voice
    phrase→action_type self-healing — so no keyword filter applies);
  • empty tables (the real current state: 0 reflections, 0 auto_fixes) return
    "" gracefully — never an error;
  • the block is actually INJECTED into the prompt execute_task hands to the
    agentic loop (we capture the real `prompt`, not infer from code reading).

These tests seed a real in-memory sqlite with the real schema and exercise the
actual methods — no mocking of the recall/relevance logic.

Run: pytest tests/test_coding_reflections_reuse.py -v
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents.self_coder import SelfCoder


_SCHEMA = """
CREATE TABLE coding_reflections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT,
    task_description TEXT NOT NULL,
    files_changed TEXT,
    outcome TEXT NOT NULL,
    new_capability TEXT
);
CREATE TABLE auto_fixes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT,
    original_phrase TEXT NOT NULL,
    action_type_guessed TEXT,
    patch_applied TEXT,
    outcome TEXT NOT NULL,
    restart_triggered INTEGER DEFAULT 0
);
"""


class _DB:
    """Temp-file sqlite whose _connect() returns a FRESH sqlite3.Row connection
    each call, exactly like memory.memory.get_connection — so the methods'
    conn.close() behaves as in production."""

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

    def seed_reflections(self, rows):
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

    def seed_auto_fixes(self, rows):
        c = self._connect()
        for r in rows:
            c.execute(
                "INSERT INTO auto_fixes "
                "(timestamp, original_phrase, action_type_guessed, patch_applied, outcome) "
                "VALUES (?,?,?,?,?)",
                (r["timestamp"], r["phrase"], r.get("action_type", ""),
                 r.get("patch", ""), r["outcome"]),
            )
        c.commit()
        c.close()


@pytest.fixture
def db(monkeypatch, tmp_path):
    d = _DB(tmp_path / "reuse.db")
    import memory.memory as mem
    monkeypatch.setattr(mem, "get_connection", d._connect)
    return d


@pytest.fixture
def coder():
    # No __init__ → no SQLite/network side effects, matching the recall suite.
    return SelfCoder.__new__(SelfCoder)


# ── Relevant successful builds ───────────────────────────────────────────────

def test_relevant_success_is_recalled(db, coder):
    db.seed_reflections([
        {"timestamp": "2026-07-20 10:00", "task": "add spotify shuffle playback control",
         "files": "tools/spotify.py", "outcome": "passed",
         "cap": "wired shuffle toggle into the spotify tool"},
    ])
    out = coder._recall_prior_wins("add a spotify shuffle feature to the player")
    assert "SUCCEEDED" in out
    assert "spotify" in out.lower()
    assert "tools/spotify.py" in out


def test_unrelated_task_recalls_no_success(db, coder):
    db.seed_reflections([
        {"timestamp": "2026-07-20 10:00", "task": "add spotify shuffle playback control",
         "files": "tools/spotify.py", "outcome": "passed", "cap": "shuffle toggle"},
    ])
    # No content-word overlap with the seeded spotify row → bounded, nothing.
    assert coder._recall_prior_wins("adjust the calendar reminder timezone offset") == ""


def test_failed_rows_are_not_recalled_as_wins(db, coder):
    # 'passed' only — a partial/failed row must not show up in the wins block.
    db.seed_reflections([
        {"timestamp": "2026-07-20 10:00", "task": "add spotify shuffle playback control",
         "files": "tools/spotify.py", "outcome": "partial", "cap": "hit budget limit"},
    ])
    assert coder._recall_prior_wins("add a spotify shuffle feature") == ""


# ── auto_fixes (recency) ─────────────────────────────────────────────────────

def test_recent_auto_fixes_surface_by_recency(db, coder):
    db.seed_auto_fixes([
        {"timestamp": "2026-07-25 09:00", "phrase": "dim the lights",
         "action_type": "smart_home", "outcome": "fixed"},
    ])
    # Even a task with no keyword relation surfaces auto_fixes (recency domain).
    out = coder._recall_prior_wins("something totally unrelated xyzzy")
    assert "routing self-fixes" in out
    assert "dim the lights" in out
    assert "smart_home" in out


# ── Graceful empty state (the real current DB state) ─────────────────────────

def test_empty_tables_return_empty_string(db, coder):
    assert coder._recall_prior_wins("add a spotify shuffle feature") == ""


def test_missing_keywords_still_checks_auto_fixes(db, coder):
    # A task with no content words (all stopwords/short) skips the wins query but
    # must still not crash and still surface auto_fixes if present.
    db.seed_auto_fixes([
        {"timestamp": "2026-07-25 09:00", "phrase": "play jazz",
         "action_type": "spotify", "outcome": "fixed"},
    ])
    out = coder._recall_prior_wins("the it a")  # all stopwords/too-short
    assert "play jazz" in out


# ── Injection into the real execute_task prompt ──────────────────────────────

def test_wins_block_injected_into_execute_task_prompt(db, coder, monkeypatch):
    """The pulled rows must actually reach the prompt execute_task hands to the
    agentic loop — capture the real `prompt`, don't infer from code reading."""
    db.seed_reflections([
        {"timestamp": "2026-07-20 10:00", "task": "add spotify shuffle playback control",
         "files": "tools/spotify.py", "outcome": "passed", "cap": "shuffle toggle wired"},
    ])
    db.seed_auto_fixes([
        {"timestamp": "2026-07-25 09:00", "phrase": "shuffle my music",
         "action_type": "spotify", "outcome": "fixed"},
    ])

    captured = {}

    async def _fake_run(self, prompt, model, max_tokens, max_turns, read_only,
                        max_cost_usd, progress_callback=None, transport=None,
                        budget_tracker=None):
        captured["prompt"] = prompt
        return {"input_tokens": 1, "output_tokens": 1, "cache_read": 0,
                "cache_write": 0, "final_text": "done", "over_budget": False,
                "is_error": False}

    # Neutralize bookkeeping so we exercise only the context assembly + loop entry.
    monkeypatch.setattr(SelfCoder, "_run_agentic_task", _fake_run)
    monkeypatch.setattr(SelfCoder, "_today_spend", lambda self: 0.0)
    monkeypatch.setattr(SelfCoder, "_record_spend", lambda self, c: 0.0)
    monkeypatch.setattr(SelfCoder, "_write_reflection", lambda self, *a, **k: None)
    import agents.self_coder as sc
    monkeypatch.setattr(sc.langfuse_tracing, "record_generation",
                        lambda **k: None)
    coder.model = "test-model"
    coder._DAILY_CAP = 100.0

    coder.execute_task("add a spotify shuffle feature to the player",
                       _log_reflection=False)

    prompt = captured["prompt"]
    assert "SUCCEEDED" in prompt              # wins block present
    assert "tools/spotify.py" in prompt       # the actual pulled row content
    assert "routing self-fixes" in prompt     # auto_fixes block present
    assert "shuffle my music" in prompt
    # The task itself is still there, after the recall preamble.
    assert "add a spotify shuffle feature to the player" in prompt
