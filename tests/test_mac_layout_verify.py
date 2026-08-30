"""AX-based geometry verification of an applied window layout.

Replaces the expensive vision read-back (screenshot -> Claude Vision, ~3s + API
cost) with a direct Accessibility-API frame read (~20ms, $0) for the layout
case, which is pure geometry. The pure comparison logic is unit-tested here with
injected frames; the live AX read is exercised separately in the session's live
verification.
"""

import json

import pytest

import tools.mac_automations as mac_mod
from tools.mac_automations import MacAutomationEngine


@pytest.fixture
def engine(tmp_path, monkeypatch):
    db = tmp_path / "test_jarvis.db"
    monkeypatch.setattr("memory.memory.DB_PATH", db)
    monkeypatch.setattr(mac_mod, "log_task", lambda *a, **k: None)
    return MacAutomationEngine()


CODING = [
    {"app": "Code", "win": 1, "x": 735, "y": 33, "w": 735, "h": 849},
    {"app": "Safari", "kind": "safari", "x": 0, "y": 33, "w": 736, "h": 849,
     "current_tab": 2, "tabs": ["https://a", "https://b"]},
]


def test_compare_all_windows_match_within_tolerance(engine):
    frames = {
        "Code": [{"position": (735, 33), "size": (735, 849)}],
        "Safari": [{"position": (2, 34), "size": (736, 848)}],  # within 20px
    }
    v = engine._compare_layout_to_frames(CODING, frames, tolerance=20)
    assert v["ok"] is True
    assert v["checked"] == 2
    assert v["matched"] == 2
    assert v["mismatches"] == []


def test_compare_detects_swapped_window(engine):
    # Safari landed on the RIGHT (x=735) where Code should be — the exact
    # "wrong app on wrong side" failure. Must be caught.
    frames = {
        "Code": [{"position": (735, 33), "size": (735, 849)}],
        "Safari": [{"position": (735, 33), "size": (736, 849)}],
    }
    v = engine._compare_layout_to_frames(CODING, frames, tolerance=20)
    assert v["ok"] is False
    assert v["matched"] == 1
    assert len(v["mismatches"]) == 1
    assert v["mismatches"][0]["app"] == "Safari"
    assert v["mismatches"][0]["expected"] == [0, 33, 736, 849]


def test_compare_missing_window_is_mismatch(engine):
    # Safari has no window at all (e.g. silently failed to position/launch).
    frames = {"Code": [{"position": (735, 33), "size": (735, 849)}], "Safari": []}
    v = engine._compare_layout_to_frames(CODING, frames, tolerance=20)
    assert v["ok"] is False
    assert v["mismatches"][0]["app"] == "Safari"
    assert v["mismatches"][0]["actual"] is None


def test_compare_multi_window_same_app_greedy_match(engine):
    layout = [
        {"app": "Terminal", "win": 1, "x": 0, "y": 33, "w": 700, "h": 400},
        {"app": "Terminal", "win": 2, "x": 0, "y": 450, "w": 700, "h": 400},
    ]
    frames = {"Terminal": [
        {"position": (0, 450), "size": (700, 400)},   # matches entry 2
        {"position": (0, 33), "size": (700, 400)},    # matches entry 1
    ]}
    v = engine._compare_layout_to_frames(layout, frames, tolerance=20)
    assert v["ok"] is True
    assert v["matched"] == 2


def test_format_verdict_success(engine):
    v = {"ok": True, "method": "ax", "checked": 2, "matched": 2,
         "mismatches": [], "tolerance": 20}
    s = engine._format_verify_verdict(v)
    assert "verified" in s.lower()
    assert "2/2" in s


def test_format_verdict_mismatch_names_the_offender(engine):
    v = {"ok": False, "method": "ax", "checked": 2, "matched": 1, "tolerance": 20,
         "mismatches": [{"app": "Safari", "expected": [0, 33, 736, 849],
                         "actual": [735, 33, 736, 849]}]}
    s = engine._format_verify_verdict(v)
    assert "Safari" in s
    assert "⚠" in s or "not" in s.lower()


def test_format_verdict_ax_unavailable_signals_visual_fallback(engine):
    v = {"ok": False, "method": "unavailable", "checked": 2, "matched": 0,
         "mismatches": [], "tolerance": 20}
    s = engine._format_verify_verdict(v)
    assert "visual" in s.lower() or "unavailable" in s.lower()
