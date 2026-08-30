"""Tests for core/turn_taint.py — the FIDES turn-taint invariant (Layer B).

Invariant: a destructive/external tool may not fire in a turn that consumed
untrusted content, unless a staged-and-confirmed approval exists for it. FIDES
only ADDS a precondition — an untainted turn behaves exactly as before.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from core import turn_taint as tt
from core.turn_taint import TurnTaint


# ── TurnTaint object ─────────────────────────────────────────────────────────

def test_new_turn_is_untainted():
    assert TurnTaint().tainted is False


def test_mark_untrusted_taints_and_records_source():
    turn = TurnTaint()
    turn.mark_untrusted("gmail", flags=[{"type": "imperative_override"}])
    assert turn.tainted is True
    assert "gmail" in turn.sources


# ── gated-set membership ─────────────────────────────────────────────────────

def test_explicit_gated_kinds_are_gated():
    for kind in ("gmail_send", "gmail_reply", "bulk_archive", "imessage_send",
                 "calendar_write", "self_coder_commit"):
        assert tt.is_gated(kind) is True, kind


def test_no_phantom_gated_kinds():
    """Every gated kind must be a name some call site actually passes to
    fides_check. "browser_submit" sat in the set for months with no emitter, so
    the browser looked gated while nothing checked it. A membership test cannot
    catch that on its own — it passes just as happily against a name that does
    not exist — so assert the absence explicitly and keep the rule visible."""
    assert "browser_submit" not in tt.GATED_KINDS
    assert tt.is_gated("browser_submit") is False


def test_destructive_args_make_a_tool_gated():
    # Reuses mac_control_safety.is_destructive on freeform args.
    assert tt.is_gated("run_applescript", "tell app to send the message") is True
    assert tt.is_gated("run_shell", "rm -rf important") is True


def test_native_ui_action_is_gated_kind():
    # The Mac Bridge action path acts on an opaque handle, so its args never
    # reveal a destructive label — it must be gated by KIND (P3a) or a tainted
    # turn could drive a bridge "press Send" unheld.
    assert tt.is_gated("native_ui_action") is True


def test_read_only_kind_is_not_gated():
    assert tt.is_gated("gmail_read") is False
    assert tt.is_gated("web_search", "look up the weather") is False


# ── fides_check decision ─────────────────────────────────────────────────────

def test_untainted_turn_allows_gated_tool():
    turn = TurnTaint()  # clean
    d = tt.fides_check("gmail_send", turn, approved=False)
    assert d.allowed is True


def test_tainted_turn_blocks_gated_tool_without_approval():
    turn = TurnTaint(); turn.mark_untrusted("gmail")
    d = tt.fides_check("gmail_send", turn, approved=False)
    assert d.allowed is False
    assert d.reason  # human-readable why


def test_tainted_turn_allows_gated_tool_with_confirmed_approval():
    turn = TurnTaint(); turn.mark_untrusted("gmail")
    d = tt.fides_check("gmail_send", turn, approved=True)
    assert d.allowed is True


def test_tainted_turn_allows_non_gated_tool():
    turn = TurnTaint(); turn.mark_untrusted("gmail")
    d = tt.fides_check("gmail_read", turn, approved=False)
    assert d.allowed is True


def test_none_turn_allows_everything():
    # Defensive: no turn context threaded → never blocks (fail-open on wiring gaps).
    d = tt.fides_check("gmail_send", None, approved=False)
    assert d.allowed is True


# ── kill switch ──────────────────────────────────────────────────────────────

def test_kill_switch_disables_invariant(monkeypatch):
    monkeypatch.setenv("JARVIS_FIDES_INVARIANT", "0")
    turn = TurnTaint(); turn.mark_untrusted("gmail")
    d = tt.fides_check("gmail_send", turn, approved=False)
    assert d.allowed is True


# ── macro_replay (gated by KIND, like native_ui_action) ──────────────────────

def test_macro_replay_is_gated_kind():
    """A stored macro's args_text is just its NAME, so the destructive-args
    fallback can never inspect the clicks/keystrokes it will actually fire. It
    must be gated by kind."""
    assert tt.is_gated("macro_replay") is True


def test_macro_replay_with_benign_name_is_still_gated():
    # The negative control: "morning setup" is not destructive text, so pre-fix
    # is_gated() fell through to is_destructive() and returned False.
    assert tt.is_destructive("morning setup") is False
    assert tt.is_gated("macro_replay", "morning setup") is True


def test_tainted_turn_blocks_macro_replay_with_benign_name():
    turn = TurnTaint()
    turn.mark_untrusted("gmail")
    d = tt.fides_check("macro_replay", turn, approved=False,
                       args_text="morning setup")
    assert d.allowed is False
    assert "macro_replay" in d.reason


def test_tainted_turn_allows_macro_replay_once_approved():
    # FIDES only ADDS a precondition — a confirmed approval still lets it run.
    turn = TurnTaint()
    turn.mark_untrusted("gmail")
    assert tt.fides_check("macro_replay", turn, approved=True,
                          args_text="morning setup").allowed is True


def test_untainted_turn_allows_macro_replay():
    assert tt.fides_check("macro_replay", TurnTaint(), approved=False,
                          args_text="morning setup").allowed is True
