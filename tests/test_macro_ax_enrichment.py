"""AX enrichment of captured clicks (Item 17, Piece D).

Capture records WHERE a click landed; enrichment adds WHAT was under it
(role/title/identifier) by hit-testing the point inside the tap callback.

The property that matters most here is not that enrichment works — it is that
enrichment FAILING never costs a recorded step. The spike measured 6 of 605
hit-tests resolving no element at all, so degrading to coordinate-only capture is
the normal path, not the error path.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from tools import macro_recorder as mr

Quartz = pytest.importorskip("Quartz", reason="macOS Quartz bindings required")


def _mouse_down(x=400, y=400):
    return Quartz.CGEventCreateMouseEvent(
        None, Quartz.kCGEventLeftMouseDown, (x, y), Quartz.kCGMouseButtonLeft)


@pytest.fixture
def rec(monkeypatch):
    r = mr.MacroRecorder()
    r._events = []
    r._last_t = 0.0
    r._enriched_count = 0
    monkeypatch.setattr(mr, "_frontmost_app", lambda: "TextEdit")
    # Not a sensitive context unless a test says so.
    monkeypatch.setattr(r, "_sensitive_now", lambda app: False)
    return r


# ── the enrichment helper ───────────────────────────────────────────────────

def test_enrichment_is_a_noop_without_ax(monkeypatch):
    monkeypatch.setattr(mr, "_AX_SYSTEM_WIDE", None)
    assert mr._ax_enrich(10, 10) == {}


def test_kill_switch_disables_enrichment(monkeypatch):
    monkeypatch.setenv("JARVIS_MACRO_AX_ENRICH", "0")
    assert mr._ax_enrich(10, 10) == {}


def test_enrichment_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("AX exploded")
    monkeypatch.setattr(mr, "AXUIElementCopyElementAtPosition", boom, raising=False)
    assert mr._ax_enrich(10, 10) == {}


def test_unresolvable_point_yields_no_enrichment():
    """A hit-test off any display resolves nothing. Measured behaviour, not
    simulated: this is the same path 6/605 spike samples took."""
    assert mr._ax_enrich(-5000, -5000) == {}


# ── the capture path ────────────────────────────────────────────────────────

def test_click_is_enriched_with_role_title_identifier(rec, monkeypatch):
    monkeypatch.setattr(mr, "_ax_enrich",
                        lambda x, y: {"role": "AXButton", "title": "Send",
                                      "identifier": "sendButton"})
    rec._on_event(None, Quartz.kCGEventLeftMouseDown, _mouse_down(), None)
    (e,) = rec._events
    assert e["type"] == "click"
    assert (e["role"], e["title"], e["identifier"]) == ("AXButton", "Send", "sendButton")
    # Additive: the coordinate capture is untouched.
    assert e["x"] == 400 and e["y"] == 400 and e["button"] == "left"
    assert rec._enriched_count == 1


def test_a_failing_hit_test_still_records_the_click(rec, monkeypatch):
    """The constraint the spike called out explicitly: enrichment is additive
    metadata, never a precondition for recording. The raw step is appended before
    the hit-test runs, so a throwing hit-test leaves a coordinate-only step."""
    def boom(x, y):
        raise RuntimeError("hit-test exploded")
    monkeypatch.setattr(mr, "_ax_enrich", boom)
    rec._on_event(None, Quartz.kCGEventLeftMouseDown, _mouse_down(321, 654), None)
    (e,) = rec._events
    assert e["x"] == 321 and e["y"] == 654
    assert "role" not in e
    assert rec._enriched_count == 0


def test_empty_enrichment_leaves_a_coordinate_only_step(rec, monkeypatch):
    monkeypatch.setattr(mr, "_ax_enrich", lambda x, y: {})
    rec._on_event(None, Quartz.kCGEventLeftMouseDown, _mouse_down(), None)
    (e,) = rec._events
    assert {"role", "title", "identifier"} & set(e) == set()
    assert rec._enriched_count == 0


def test_partial_enrichment_is_stored_as_far_as_it_goes(rec, monkeypatch):
    """Chrome and Electron click targets resolve a role but carry no title and no
    identifier — measured live. A partially-populated step is the common case."""
    monkeypatch.setattr(mr, "_ax_enrich", lambda x, y: {"role": "AXScrollArea"})
    rec._on_event(None, Quartz.kCGEventLeftMouseDown, _mouse_down(), None)
    (e,) = rec._events
    assert e["role"] == "AXScrollArea"
    assert "title" not in e and "identifier" not in e


def test_right_click_is_enriched_too(rec, monkeypatch):
    monkeypatch.setattr(mr, "_ax_enrich", lambda x, y: {"role": "AXMenuItem"})
    ev = Quartz.CGEventCreateMouseEvent(
        None, Quartz.kCGEventRightMouseDown, (10, 20), Quartz.kCGMouseButtonRight)
    rec._on_event(None, Quartz.kCGEventRightMouseDown, ev, None)
    (e,) = rec._events
    assert e["button"] == "right" and e["role"] == "AXMenuItem"


# ── the two constraints enrichment must respect ─────────────────────────────

def test_keystrokes_are_never_enriched(rec, monkeypatch):
    """Per the spike: a keystroke goes to whatever already has focus, so there is
    no point to hit-test. Enrichment is mouse-down only."""
    calls = []
    monkeypatch.setattr(mr, "_ax_enrich", lambda x, y: calls.append((x, y)) or {})
    ev = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
    Quartz.CGEventKeyboardSetUnicodeString(ev, 1, "a")
    rec._on_event(None, Quartz.kCGEventKeyDown, ev, None)
    assert calls == []
    assert rec._events and rec._events[0]["type"] == "key"


def test_scroll_is_not_enriched(rec, monkeypatch):
    calls = []
    monkeypatch.setattr(mr, "_ax_enrich", lambda x, y: calls.append(1) or {})
    ev = Quartz.CGEventCreateScrollWheelEvent(None, 0, 1, -3)
    rec._on_event(None, Quartz.kCGEventScrollWheel, ev, None)
    assert calls == []


def test_sensitive_context_skips_enrichment_entirely(rec, monkeypatch):
    """A click target's AXTitle in a banking window can itself be the secret — an
    account number rendered as a button label. The same fail-closed rule that
    governs keystroke characters governs element labels, so no hit-test is even
    attempted. The click is still recorded."""
    calls = []
    monkeypatch.setattr(rec, "_sensitive_now", lambda app: True)
    monkeypatch.setattr(mr, "_ax_enrich",
                        lambda x, y: calls.append(1) or {"title": "Chequing ****4471"})
    rec._on_event(None, Quartz.kCGEventLeftMouseDown, _mouse_down(), None)
    (e,) = rec._events
    assert calls == [], "no hit-test may run in a sensitive context"
    assert "title" not in e
    assert e["type"] == "click" and e["x"] == 400


# ── element frame capture (Item 17, Piece E prerequisite) ───────────────────
# Replay needs the click's offset WITHIN the element, not just the element's
# name — a text area's click sets a caret position, which no AX action can
# express. The frame is read from the element already in hand, so it costs two
# attribute reads and no second hit-test.

def test_frame_and_offset_are_stored_on_the_step(rec, monkeypatch):
    monkeypatch.setattr(mr, "_ax_enrich",
                        lambda x, y: {"role": "AXTextArea",
                                      "frame": [100.0, 200.0, 400.0, 800.0],
                                      "frame_offset": [0.75, 0.25]})
    rec._on_event(None, Quartz.kCGEventLeftMouseDown, _mouse_down(400, 400), None)
    (e,) = rec._events
    assert e["frame"] == [100.0, 200.0, 400.0, 800.0]
    assert e["frame_offset"] == [0.75, 0.25]


def test_offset_is_computed_against_the_frame_measured_in_the_same_instant(monkeypatch):
    """The offset must come from the frame read at click time. Deriving it later
    from a re-read frame would silently use post-click geometry."""
    monkeypatch.setattr(mr, "_AX_SYSTEM_WIDE", object())
    monkeypatch.setattr(mr, "AXUIElementCopyElementAtPosition",
                        lambda sw, x, y, n: (0, object()), raising=False)
    monkeypatch.setattr(mr, "kAXErrorSuccess", 0, raising=False)
    monkeypatch.setattr(mr, "AXUIElementCopyAttributeValue",
                        lambda el, attr, n: (0, "AXTextArea") if attr == "AXRole"
                        else (1, None), raising=False)
    monkeypatch.setattr(mr, "_ax_frame", lambda el: [100.0, 100.0, 200.0, 400.0])
    out = mr._ax_enrich(150.0, 300.0)
    assert out["frame"] == [100.0, 100.0, 200.0, 400.0]
    # (150-100)/200 = 0.25 across, (300-100)/400 = 0.5 down
    assert out["frame_offset"] == [0.25, 0.5]


def test_zero_sized_frame_yields_no_offset(monkeypatch):
    """A degenerate frame must not produce a division by zero, and must not
    produce a meaningless offset either."""
    monkeypatch.setattr(mr, "_AX_SYSTEM_WIDE", object())
    monkeypatch.setattr(mr, "AXUIElementCopyElementAtPosition",
                        lambda sw, x, y, n: (0, object()), raising=False)
    monkeypatch.setattr(mr, "kAXErrorSuccess", 0, raising=False)
    monkeypatch.setattr(mr, "AXUIElementCopyAttributeValue",
                        lambda el, attr, n: (1, None), raising=False)
    monkeypatch.setattr(mr, "_ax_frame", lambda el: [10.0, 10.0, 0.0, 0.0])
    out = mr._ax_enrich(10.0, 10.0)
    assert out["frame"] == [10.0, 10.0, 0.0, 0.0]
    assert "frame_offset" not in out


def test_unreadable_frame_degrades_to_name_only_enrichment(monkeypatch):
    """Same fail-open rule as the rest of enrichment: no frame is not an error,
    it just drops the step to the tiers that don't need one."""
    monkeypatch.setattr(mr, "_AX_SYSTEM_WIDE", object())
    monkeypatch.setattr(mr, "AXUIElementCopyElementAtPosition",
                        lambda sw, x, y, n: (0, object()), raising=False)
    monkeypatch.setattr(mr, "kAXErrorSuccess", 0, raising=False)
    monkeypatch.setattr(mr, "AXUIElementCopyAttributeValue",
                        lambda el, attr, n: (0, "AXButton") if attr == "AXRole"
                        else (1, None), raising=False)
    monkeypatch.setattr(mr, "_ax_frame", lambda el: None)
    out = mr._ax_enrich(1.0, 2.0)
    assert out == {"role": "AXButton"}


def test_ax_frame_never_raises(monkeypatch):
    monkeypatch.setattr(mr, "AXUIElementCopyAttributeValue",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
                        raising=False)
    assert mr._ax_frame(object()) is None
