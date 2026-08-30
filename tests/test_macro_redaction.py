"""Tests for capture-time keystroke redaction in tools/macro_recorder.py.

macOS Secure Event Input already shields the tap for SYSTEM password fields, but
not for custom login forms or a bank page in a browser. These cover the
conservative blocklist backstop: keystroke characters are dropped at capture time
in a sensitive app/window, and those steps are skipped (never typed) on replay.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from tools.macro_recorder import MacroRecorder, is_sensitive_context
from tools.mac_control_safety import BLOCKED_CONTEXTS, FINANCIAL


# ── the pure predicate ───────────────────────────────────────────────────────

@pytest.mark.parametrize("app, title", [
    ("Keychain Access", ""),
    ("System Settings", ""),
    ("System Preferences", ""),
    ("Google Chrome", "RBC Online Banking"),
    ("Safari", "PayPal - Send Money"),
    ("Safari", "Wealthsimple — Transfer"),
    ("Firefox", "Coinbase | Buy & Sell"),
])
def test_sensitive_contexts_are_detected(app, title):
    assert is_sensitive_context(app, title) is True


@pytest.mark.parametrize("app, title", [
    ("Code", "macro_recorder.py — jarvis"),
    ("Terminal", ""),
    ("Slack", "general — Acme"),
    ("TextEdit", "grocery list.txt"),
])
def test_benign_contexts_are_not_flagged(app, title):
    assert is_sensitive_context(app, title) is False


def test_app_name_alone_is_enough_when_title_unreadable():
    # Reading kCGWindowName needs Screen Recording; without it the title is "".
    # The app name must still gate — fail-open on the TITLE, never on the app.
    assert is_sensitive_context("Keychain Access", "") is True


def test_predicate_uses_the_shared_vocabulary_not_a_fork():
    # Drift guard: if someone adds a term to mac_control_safety, the recorder
    # must pick it up automatically rather than needing a parallel edit.
    for term in list(BLOCKED_CONTEXTS) + list(FINANCIAL):
        assert is_sensitive_context("SomeApp", f"a {term} window") is True


def test_empty_context_is_not_flagged():
    assert is_sensitive_context("", "") is False


# ── verdict caching ──────────────────────────────────────────────────────────

def test_verdict_recomputes_immediately_when_the_app_changes(monkeypatch):
    """A TTL alone would let keystrokes leak for up to _CTX_TTL after switching
    into a sensitive app. Changing app must invalidate the cache at once."""
    import tools.macro_recorder as mr
    monkeypatch.setattr(mr, "_focused_window_title", lambda: "")
    r = MacroRecorder()
    assert r._sensitive_now("TextEdit") is False
    # Same tick, different app → must NOT reuse the cached False.
    assert r._sensitive_now("Keychain Access") is True


def test_sensitivity_check_fails_closed(monkeypatch):
    """If we cannot tell where we are, redact."""
    import tools.macro_recorder as mr

    def boom():
        raise RuntimeError("window server said no")

    monkeypatch.setattr(mr, "_focused_window_title", boom)
    r = MacroRecorder()
    assert r._sensitive_now("Some App") is True


# ── replay behaviour ─────────────────────────────────────────────────────────

def test_redacted_key_step_is_skipped_not_typed(monkeypatch):
    """The stored step has no characters, so replay must no-op it rather than
    typing an empty string or a placeholder into the focused window."""
    import tools.macro_recorder as mr
    typed = []
    monkeypatch.setattr(mr, "pyautogui",
                        type("FakeGUI", (), {
                            "typewrite": staticmethod(lambda *a, **k: typed.append(a)),
                            "press": staticmethod(lambda *a, **k: typed.append(a)),
                            "hotkey": staticmethod(lambda *a, **k: typed.append(a)),
                        })())
    r = MacroRecorder()
    assert r._play_one({"type": "key", "key": "", "mods": [], "redacted": True}) is None
    assert typed == []


def test_non_redacted_key_step_still_types(monkeypatch):
    # Negative control for the test above — proves the fake would have recorded a
    # call if one had been made.
    import tools.macro_recorder as mr
    typed = []
    monkeypatch.setattr(mr, "pyautogui",
                        type("FakeGUI", (), {
                            "typewrite": staticmethod(lambda *a, **k: typed.append(a)),
                            "press": staticmethod(lambda *a, **k: typed.append(a)),
                            "hotkey": staticmethod(lambda *a, **k: typed.append(a)),
                        })())
    r = MacroRecorder()
    assert r._play_one({"type": "key", "key": "h", "mods": []}) is None
    assert typed == [("h",)]


# ── capture-time blocked-app refusal ─────────────────────────────────────────

@pytest.mark.parametrize("app", [
    "Keychain Access", "System Settings", "System Preferences",
])
def test_blocked_apps_refuse_recording(app):
    from tools.macro_recorder import is_blocked_app
    assert is_blocked_app(app) is True


@pytest.mark.parametrize("app", [
    "TextEdit", "Google Chrome", "Slack", "Code", "",
])
def test_non_blocked_apps_allow_recording(app):
    from tools.macro_recorder import is_blocked_app
    assert is_blocked_app(app) is False


def test_blocked_app_check_is_narrower_than_redaction():
    """A browser with a bank tab must still be RECORDABLE (redaction covers the
    keystrokes); only credential/system surfaces block capture outright."""
    from tools.macro_recorder import is_blocked_app
    assert is_sensitive_context("Google Chrome", "RBC Online Banking") is True
    assert is_blocked_app("Google Chrome") is False


def test_start_recording_refuses_and_creates_no_tap(monkeypatch):
    import threading

    import tools.macro_recorder as mr
    monkeypatch.setattr(mr, "_frontmost_app", lambda: "Keychain Access")
    r = MacroRecorder()
    if not r.available:
        pytest.skip("Quartz/PyAutoGUI unavailable in this environment")
    msg = r.start_recording()
    assert "won't record" in msg.lower()
    assert r.recording is False
    assert r._tap is None
    assert [t for t in threading.enumerate() if t.name == "macro_tap"] == []
