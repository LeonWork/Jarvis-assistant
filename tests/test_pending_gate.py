"""Behavioral tests for the pending-action confirmation gate.

These exercise the REAL gate logic in voice/voice_assistant.py — staging,
exact-phrase confirm/cancel, and the time/turn TTL — backed by the REAL
tools.approval_store (a temp SQLite DB per test, not a mock), and mock ONLY the
executor side-effect (the irreversible action: archive_threads / send_message).
That boundary is the whole point: the gate decides *whether* to fire; the test
asserts on that decision, never on a faked gate or a faked store.

The fixture builds a VoiceAssistant via __new__ (no real __init__ → no Gmail,
Calendar, network, or model calls), points the approval store at a throwaway DB,
and injects a Mock executor for the `bulk_archive` kind. Fully deterministic and
fast: time-TTL expiry is simulated by back-dating the row's expires_at directly;
turn-TTL by really driving unrelated turns (or bumping the store's counter).

Run: pytest tests/test_pending_gate.py -v
"""

import os
import sqlite3
import sys
import time
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tools import approval_store
from voice.voice_assistant import VoiceAssistant


@pytest.fixture(autouse=True)
def _store_db(tmp_path, monkeypatch):
    """Back the approval store with a fresh temp DB for every test, so pending
    state never leaks between tests or touches the real jarvis.db."""
    db = tmp_path / "approvals.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(approval_store, "get_connection", _conn)
    approval_store._ensure_table()
    yield


def _make_gate(mock_executor=None):
    """A lightweight VoiceAssistant carrying only the pending-gate state.

    Real gate methods (_stage_pending_action / _pending_message_check /
    _pending_action_dispatch / _pending_expired) and the real approval_store run
    unchanged; only the bulk_archive executor is replaced with `mock_executor`.
    Every other field of the spec (the real _STRICT_CONFIRM/CANCEL phrase sets,
    the TTL) is the genuine production value.
    """
    va = VoiceAssistant.__new__(VoiceAssistant)
    va._pending_message_content_request = False
    va._pending_message_content_contact = None
    # Inject the spec cache so _pending_action_spec returns our mocked executor
    # for bulk_archive (and bulk_app_close) and None (→ the send branch) for the
    # message kinds.
    va._pending_specs_cache = {
        "bulk_archive": {
            "confirm": va._STRICT_CONFIRM_PHRASES,
            "cancel": va._STRICT_CANCEL_PHRASES,
            "executor": mock_executor or Mock(),
            "model": "gmail",
            "cancel_msg": "Okay, left them in your inbox.",
            "expired_msg": "That bulk archive expired — nothing was changed.",
        },
        "bulk_app_close": {
            "confirm": va._STRICT_CONFIRM_PHRASES,
            "cancel": va._STRICT_CANCEL_PHRASES,
            "executor": Mock(return_value="Closed your apps."),
            "model": "mac_automation",
            "cancel_msg": "Okay, leaving your apps open.",
            "expired_msg": "That close-everything request expired — nothing was closed.",
        },
    }
    return va


def _stage_archive(va):
    """Arm a bulk_archive action through the real staging primitive."""
    return va._stage_pending_action({"kind": "bulk_archive", "thread_ids": ["t1", "t2"]})


def _backdate_focus_time(seconds_past_ttl=1):
    """Push the current focus row's expires_at into the past, so the time-TTL
    fires deterministically without a clock mock."""
    row = approval_store.get_focus()
    conn = approval_store.get_connection()
    conn.execute(
        "UPDATE approvals SET expires_at = ? WHERE id = ?",
        (time.time() - seconds_past_ttl, row["id"]),
    )
    conn.commit()
    conn.close()


# ── Case 1: confirm with an exact phrase → executor fires ────────────────────
def test_exact_confirm_fires_executor():
    executor = Mock(return_value="Archived 2 threads.")
    va = _make_gate(executor)
    assert _stage_archive(va) is True

    reply = va._pending_message_check("confirm")   # exact strict-confirm phrase

    executor.assert_called_once()
    assert reply == "Archived 2 threads."
    assert va._pending_message is None             # cleared after firing


# ── Case 2: non-exact phrase → executor does NOT fire, draft stays pending ───
def test_non_exact_phrase_does_not_fire():
    executor = Mock(return_value="should not happen")
    va = _make_gate(executor)
    _stage_archive(va)

    # "yeah maybe" contains no exact confirm phrase; a bare "yeah" isn't even in
    # the STRICT set. It must NOT confirm a destructive action.
    reply = va._pending_message_check("yeah maybe later")

    executor.assert_not_called()
    assert reply is None                           # falls through to normal routing
    assert va._pending_message is not None         # draft survives
    assert va._pending_message["kind"] == "bulk_archive"


# ── Case 3: explicit cancel phrase → pending state clears, no fire ───────────
def test_explicit_cancel_clears_pending():
    executor = Mock()
    va = _make_gate(executor)
    _stage_archive(va)

    reply = va._pending_message_check("cancel")    # exact strict-cancel phrase

    executor.assert_not_called()
    assert va._pending_message is None
    assert reply == "Okay, left them in your inbox."


# ── Case 4: time-TTL exceeded → stale confirm rejected, executor does not fire ─
def test_time_ttl_rejects_stale_confirm():
    executor = Mock()
    va = _make_gate(executor)
    _stage_archive(va)

    # Back-date the staged row past the time TTL (deterministic, no clock mock).
    _backdate_focus_time()
    assert va._pending_expired() is True

    reply = va._pending_message_check("confirm")

    executor.assert_not_called()
    assert va._pending_message is None             # stale draft dropped
    assert reply == "That bulk archive expired — nothing was changed."


# ── Case 5: turn-TTL exceeded → stale confirm rejected, executor does not fire ─
def test_turn_ttl_rejects_stale_confirm():
    executor = Mock()
    va = _make_gate(executor)
    _stage_archive(va)

    # Simulate N unrelated turns elapsing past the turn TTL via the store.
    for _ in range(va._PENDING_TTL_TURNS + 1):
        approval_store.bump_turns()
    assert va._pending_expired() is True

    reply = va._pending_message_check("confirm")

    executor.assert_not_called()
    assert va._pending_message is None
    assert reply == "That bulk archive expired — nothing was changed."


def test_unrelated_turn_increments_counter_then_expires():
    """The turn TTL is reached by real unrelated utterances, not just a poked
    counter: each non-confirm/cancel command increments the store counter and
    falls through, and once it crosses the limit a later confirm is rejected."""
    executor = Mock()
    va = _make_gate(executor)
    _stage_archive(va)

    for _ in range(va._PENDING_TTL_TURNS + 1):      # 5 unrelated utterances
        assert va._pending_message_check("what's the weather") is None
    executor.assert_not_called()
    assert va._pending_expired() is True

    reply = va._pending_message_check("confirm")
    executor.assert_not_called()
    assert reply == "That bulk archive expired — nothing was changed."


# ── Case 6: same-kind guard + cross-kind COEXISTENCE (the fixed behavior) ─────
def test_same_kind_refused_cross_kind_coexists():
    """The store fixes the old single-slot cross-kind overwrite:

    - SAME-kind re-stage while one is armed & un-expired is REFUSED
      (_stage_pending_action returns False), original untouched — unchanged.
    - A DIFFERENT-kind stage now COEXISTS (also returns True) instead of silently
      clobbering the first. Both are independently pending; the LIFO focus is the
      most recent.
    """
    va = _make_gate(Mock())
    assert _stage_archive(va) is True

    # Same kind again, still armed → refused, original intact.
    second = va._stage_pending_action({"kind": "bulk_archive", "thread_ids": ["t9"]})
    assert second is False
    pending = approval_store.get_pending("bulk_archive")
    assert len(pending) == 1
    assert va._pending_message["thread_ids"] == ["t1", "t2"]

    # Different kind → coexists (returns True), does NOT drop the bulk_archive.
    third = va._stage_pending_action({"kind": "bulk_app_close", "keep": ["Finder"]})
    assert third is True
    kinds = {r["kind"] for r in approval_store.get_pending()}
    assert kinds == {"bulk_archive", "bulk_app_close"}
    # Focus is LIFO → the most recently staged kind.
    assert va._pending_message["kind"] == "bulk_app_close"


# ── Case 7: two different-kind actions both resolve correctly, independently ──
def test_two_kinds_resolve_independently():
    arch = Mock(return_value="Archived.")
    va = _make_gate(arch)
    _stage_archive(va)                                              # bulk_archive
    assert va._stage_pending_action({"kind": "bulk_app_close"}) is True

    # Confirm the focus (bulk_app_close, most recent) — bulk_archive must survive.
    reply = va._pending_message_check("confirm")
    assert reply == "Closed your apps."
    arch.assert_not_called()                                       # other not touched
    remaining = approval_store.get_pending()
    assert [r["kind"] for r in remaining] == ["bulk_archive"]

    # Now confirm the still-pending bulk_archive.
    reply2 = va._pending_message_check("confirm")
    arch.assert_called_once()
    assert reply2 == "Archived."
    assert approval_store.get_pending() == []


# ── Case 8: history records resolved entries across multiple cycles ───────────
def test_history_after_multiple_cycles():
    va = _make_gate(Mock(return_value="Archived."))
    # Cycle 1: stage + confirm.
    _stage_archive(va)
    va._pending_message_check("confirm")
    # Cycle 2: stage + cancel.
    _stage_archive(va)
    va._pending_message_check("cancel")
    # Cycle 3: stage + let it expire on read.
    _stage_archive(va)
    _backdate_focus_time()
    approval_store.get_pending()   # lazy-expire pass flips it to 'expired'

    hist = approval_store.get_history()
    statuses = [r["status"] for r in hist]
    # Most-recent-first; one of each terminal status.
    assert statuses.count("confirmed") == 1
    assert statuses.count("cancelled") == 1
    assert statuses.count("expired") == 1
    assert approval_store.get_pending() == []


# ── Case 9: expired actions show status='expired' on query, no sweeper ───────
def test_expired_status_on_query_without_sweeper():
    va = _make_gate(Mock())
    _stage_archive(va)
    _backdate_focus_time()

    # No background process — the lazy expiry happens purely on the read.
    assert approval_store.get_pending() == []
    hist = approval_store.get_history()
    assert len(hist) == 1
    assert hist[0]["status"] == "expired"
    assert hist[0]["kind"] == "bulk_archive"


# ── Bonus: the SEND gate (looser phrase set, _confirm_pending_send path) ─────
def test_send_kind_exact_confirm_fires_send(monkeypatch):
    """The message-send kinds use the looser _CONFIRM_PHRASES and route through
    _confirm_pending_send → _send_pending_imessage. Mock ONLY the real send
    side-effect (tools.imessage.send_message)."""
    import tools.imessage as imsg
    sent = Mock(return_value="Sent to Mom.")
    monkeypatch.setattr(imsg, "send_message", sent)

    va = _make_gate(Mock())
    va._stage_pending_message({"kind": "imessage", "contact": "Mom", "message": "hi"})

    reply = va._pending_message_check("send it")    # exact loose-confirm phrase

    sent.assert_called_once_with("Mom", "hi")
    assert reply == "Sent to Mom."
    assert va._pending_message is None


def test_send_kind_non_exact_does_not_send(monkeypatch):
    import tools.imessage as imsg
    sent = Mock()
    monkeypatch.setattr(imsg, "send_message", sent)

    va = _make_gate(Mock())
    va._stage_pending_message({"kind": "imessage", "contact": "Mom", "message": "hi"})

    # A longer sentence that merely contains "send" must not confirm.
    reply = va._pending_message_check("actually can you send something else entirely later")

    sent.assert_not_called()
    assert va._pending_message is not None          # draft survives


def test_send_kind_freely_restages_same_kind(monkeypatch):
    """Send drafts may re-stage the SAME kind to update the draft (allow_restage),
    unlike the destructive kinds which refuse a same-kind second stage."""
    va = _make_gate(Mock())
    va._stage_pending_message({"kind": "imessage", "contact": "Mom", "message": "first"})
    va._stage_pending_message({"kind": "imessage", "contact": "Mom", "message": "second"})

    # Only the latest draft is pending; the superseded one isn't.
    pending = approval_store.get_pending("imessage")
    assert len(pending) == 1
    assert va._pending_message["message"] == "second"


# ── History readout: default 7-day window + cap, and an explicit window ──────
def _seed_history(kind, status, resolved_ago):
    """Insert a resolved row directly so history tests don't depend on wall time."""
    now = time.time()
    conn = approval_store.get_connection()
    conn.execute(
        """INSERT INTO approvals
               (kind, payload, staged_at, expires_at, turn_count, max_turns,
                status, resolved_at, confirm_phrases, cancel_phrases)
           VALUES (?, '{}', ?, ?, 0, 4, ?, ?, '[]', '[]')""",
        (kind, now - resolved_ago - 5, now - resolved_ago - 5 + 120,
         status, now - resolved_ago),
    )
    conn.commit()
    conn.close()


def test_history_readout_default_window_and_cap():
    """No window named → last 7 days. Entries older than 7 days are excluded,
    and the spoken response is capped at 10 with an '…and N more' suffix."""
    va = _make_gate()
    # 12 recent resolved approvals (within 7 days) + 1 stale (10 days ago).
    for i in range(12):
        _seed_history("bulk_archive", "confirmed", resolved_ago=i * 3600)  # 0..11h ago
    _seed_history("macro_replay", "cancelled", resolved_ago=10 * 86400)    # 10 days ago

    out = va._approval_history_readout("show approval history")
    # 12 in-window (the 10-day-old one excluded), capped at 10 spoken + 2 more.
    assert out.startswith("12 approvals in the last 7 days:")
    assert "…and 2 more" in out
    assert out.count("—") == 10                     # exactly 10 entries read back
    assert "confirmed" in out


def test_history_readout_explicit_window():
    """An explicit 'last N days' window is parsed and bounds the query."""
    va = _make_gate()
    _seed_history("bulk_archive", "confirmed", resolved_ago=1 * 86400)   # 1 day ago
    _seed_history("calendar_create", "expired", resolved_ago=5 * 86400)  # 5 days ago

    # 2-day window → only the 1-day-old one qualifies.
    out = va._approval_history_readout("what did i approve in the last 2 days")
    assert out.startswith("1 approval in the last 2 days:")
    assert "bulk email archive — confirmed" in out
    assert "calendar" not in out

    # Wider 7-day window → both the 1-day and 5-day rows qualify.
    wide = va._approval_history_readout("what did i approve in the last 7 days")
    assert wide.startswith("2 approvals in the last 7 days:")
    assert "expired" in wide


def test_history_readout_empty_window():
    """Nothing resolved in the window → a friendly nothing-found message."""
    va = _make_gate()
    out = va._approval_history_readout("show approval history")
    assert out == ("No approvals in the last 7 days — nothing was confirmed, "
                   "cancelled, or expired.")


def test_history_query_detection():
    va = _make_gate()
    assert va._is_history_query("show approval history") is True
    assert va._is_history_query("what did I approve last week") is True
    assert va._is_history_query("what was approved today") is True
    assert va._is_history_query("what's pending") is False
    assert va._is_history_query("send a text to Mom") is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
