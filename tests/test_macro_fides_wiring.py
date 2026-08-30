"""Tests that macro replay is actually WIRED to the FIDES invariant.

The distinction this file exists to enforce: tests/test_turn_taint.py proves
`macro_replay` is in GATED_KINDS, i.e. that the GATE would say no. It says
nothing about whether anything ever ASKS the gate. That was the real defect —
`macro_replay` sat in GATED_KINDS while the macro path never called
fides_check at all.

So these drive the REAL path — VoiceAssistant._handle_macro ->
route_macro_command -> fides_check — against the REAL approval store (temp DB),
and assert on observable outcomes (was the replay staged?) rather than on the
gate's return value. A test that called fides_check directly would repeat the
original mistake.
"""
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.turn_taint import TurnTaint
from tools import approval_store
from tools import macro_recorder as mr
from tools.macro_recorder import MacroRecorder
from voice.voice_assistant import VoiceAssistant

MACRO_NAME = "morning setup"
COMMAND = f"run my {MACRO_NAME} macro"


@pytest.fixture
def va(tmp_path, monkeypatch):
    """A VoiceAssistant built via __new__ (no real __init__ → no Gmail, network
    or model calls), with the approval store AND the macros table on throwaway
    DBs. Only the pieces _handle_macro actually touches are populated."""
    approvals_db = tmp_path / "approvals.db"
    macros_db = tmp_path / "macros.db"

    def _conn(path):
        def make():
            c = sqlite3.connect(path)
            c.row_factory = sqlite3.Row
            return c
        return make

    monkeypatch.setattr(approval_store, "get_connection", _conn(approvals_db))
    approval_store._ensure_table()
    monkeypatch.setattr(mr, "get_connection", _conn(macros_db))
    monkeypatch.setattr(mr, "log_task", lambda *a, **k: None)

    # Seed one real macro row, so _load() finds it through the real query.
    conn = sqlite3.connect(macros_db)
    conn.execute("""CREATE TABLE macros (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL,
        app_context TEXT, events TEXT NOT NULL, event_count INTEGER DEFAULT 0,
        duration REAL DEFAULT 0, run_count INTEGER DEFAULT 0,
        created_at TEXT DEFAULT (datetime('now')), last_run TEXT,
        window_bounds TEXT)""")
    conn.execute(
        "INSERT INTO macros (name, app_context, events, event_count, duration) "
        "VALUES (?, ?, ?, ?, ?)",
        (MACRO_NAME, "TextEdit",
         json.dumps([{"type": "click", "x": 10, "y": 10, "delay": 0.1}]), 1, 0.1),
    )
    conn.commit()
    conn.close()

    assistant = VoiceAssistant.__new__(VoiceAssistant)
    assistant.macro_recorder = MacroRecorder()
    assistant._emit_ui = lambda *a, **k: None
    return assistant


def _staged_replays():
    return approval_store.get_pending("macro_replay")


# ── the wiring ───────────────────────────────────────────────────────────────

def test_tainted_turn_blocks_macro_replay_through_the_real_path(va):
    """THE regression test for the wiring gap. Drives _handle_macro, not
    fides_check."""
    turn = TurnTaint()
    turn.mark_untrusted("gmail")

    result = va._handle_macro(COMMAND, turn=turn)

    assert "holding that macro" in result.lower()
    assert "FIDES" in result
    # The outcome that actually matters: nothing was armed for confirmation, so
    # a "go ahead" cannot run it.
    assert _staged_replays() == []


def test_held_replay_does_not_consume_the_single_approval_slot(va):
    """macro_replay refuses same-kind restaging, so a held injection attempt must
    not occupy the slot — otherwise blocking becomes a denial-of-service against
    the operator's own legitimate replay."""
    tainted = TurnTaint()
    tainted.mark_untrusted("gmail")
    va._handle_macro(COMMAND, turn=tainted)
    assert _staged_replays() == []

    # Same assistant, a later clean turn — must still be able to stage.
    result = va._handle_macro(COMMAND, turn=TurnTaint())
    assert "ready to replay" in result.lower()
    assert len(_staged_replays()) == 1


# ── FIDES only ADDS a precondition ───────────────────────────────────────────

def test_untainted_turn_still_stages_normally(va):
    result = va._handle_macro(COMMAND, turn=TurnTaint())  # clean
    assert "ready to replay" in result.lower()
    assert len(_staged_replays()) == 1


def test_no_turn_threaded_fails_open(va):
    """None turn = "no turn context was threaded". Documented fail-open, and the
    state every caller is in today."""
    result = va._handle_macro(COMMAND, turn=None)
    assert "ready to replay" in result.lower()
    assert len(_staged_replays()) == 1


def test_kill_switch_disables_the_hold(va, monkeypatch):
    monkeypatch.setenv("JARVIS_FIDES_INVARIANT", "0")
    turn = TurnTaint()
    turn.mark_untrusted("gmail")
    result = va._handle_macro(COMMAND, turn=turn)
    assert "ready to replay" in result.lower()
    assert len(_staged_replays()) == 1


# ── non-replay macro verbs are unaffected ────────────────────────────────────

def test_tainted_turn_does_not_block_listing_macros(va):
    """Only the replay is gated — listing is read-only and must stay available."""
    turn = TurnTaint()
    turn.mark_untrusted("gmail")
    result = va._handle_macro("what macros do i have", turn=turn)
    assert MACRO_NAME in result
