"""Tests for enhanced window layouts: multi-window capture, Safari tab
capture/restore, auto-launch of closed apps, and partial-failure reporting.

The AppleScript itself is verified live on a real Mac; these tests pin the
Python-side contracts (parsing the AppleScript output, grouping entries,
the launch-and-poll decision, Safari script assembly, and report wording) so
they can run headlessly in CI.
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


def _seed_layout(engine, name, layout_data):
    from memory.memory import get_connection
    conn = get_connection()
    conn.execute(
        "INSERT INTO window_layouts (name, layout_data) VALUES (?, ?)",
        (name, json.dumps(layout_data)),
    )
    conn.commit()
    conn.close()


# ── Capture parsing: multi-window (generic) ───────────────────────────────

def test_parse_generic_capture_multi_window(engine):
    raw = "Code;1;735;33;735;849|Terminal;1;0;500;700;400|Terminal;2;0;33;700;449|"
    entries = engine._parse_generic_capture(raw)
    assert entries == [
        {"app": "Code", "win": 1, "x": 735, "y": 33, "w": 735, "h": 849},
        {"app": "Terminal", "win": 1, "x": 0, "y": 500, "w": 700, "h": 400},
        {"app": "Terminal", "win": 2, "x": 0, "y": 33, "w": 700, "h": 449},
    ]


def test_parse_generic_capture_ignores_garbage(engine):
    entries = engine._parse_generic_capture("Code;1;735;33;735;849|junk;bad|")
    assert entries == [{"app": "Code", "win": 1, "x": 735, "y": 33, "w": 735, "h": 849}]


# ── Capture parsing: Safari tabs ──────────────────────────────────────────

def test_parse_safari_capture(engine):
    raw = (
        "@WIN;0;33;736;882;1\n"
        "https://claude.ai/chat/abc\n"
        "http://localhost:8000/\n"
        "https://github.com/LeonWork/jarvis\n"
        "@WIN;800;33;1400;600;2\n"
        "https://a.example/\n"
        "https://b.example/\n"
    )
    entries = engine._parse_safari_capture(raw)
    assert len(entries) == 2
    e0 = entries[0]
    assert e0["kind"] == "safari" and e0["app"] == "Safari"
    # bounds {0,33,736,882} -> x=0 y=33 w=736 h=849
    assert (e0["x"], e0["y"], e0["w"], e0["h"]) == (0, 33, 736, 849)
    assert e0["current_tab"] == 1
    assert e0["tabs"] == [
        "https://claude.ai/chat/abc",
        "http://localhost:8000/",
        "https://github.com/LeonWork/jarvis",
    ]
    assert entries[1]["tabs"] == ["https://a.example/", "https://b.example/"]
    assert entries[1]["current_tab"] == 2


# ── Entry splitting ───────────────────────────────────────────────────────

def test_split_entries_separates_safari_and_groups_generic(engine):
    layout = [
        {"app": "Code", "win": 1, "x": 0, "y": 0, "w": 100, "h": 100},
        {"app": "Safari", "kind": "safari", "x": 0, "y": 0, "w": 700, "h": 800,
         "tabs": ["https://x/"], "current_tab": 1},
        {"app": "Terminal", "win": 2, "x": 0, "y": 0, "w": 100, "h": 100},
        {"app": "Terminal", "win": 1, "x": 0, "y": 0, "w": 100, "h": 100},
    ]
    safari, generic = engine._split_entries(layout)
    assert len(safari) == 1
    assert set(generic.keys()) == {"Code", "Terminal"}
    # generic windows sorted by win ordinal
    assert [e["win"] for e in generic["Terminal"]] == [1, 2]


def test_split_entries_backward_compatible_old_shape(engine):
    """Old layouts had entries with no 'win' and no 'kind' — still generic."""
    layout = [{"app": "Safari", "x": 0, "y": 33, "w": 736, "h": 849}]
    safari, generic = engine._split_entries(layout)
    # No 'kind' -> treated as generic (old behavior), not the tab-restore path.
    assert safari == []
    assert "Safari" in generic


# ── Auto-launch with polling ──────────────────────────────────────────────

def test_ensure_app_running_launches_and_waits(engine, monkeypatch):
    counts = iter([0, 0, 1])  # not running, then a window appears
    monkeypatch.setattr(engine, "_standard_window_count", lambda proc: next(counts))
    launched = {}
    monkeypatch.setattr(mac_mod.subprocess, "Popen",
                        lambda *a, **k: launched.setdefault("cmd", a[0]))
    monkeypatch.setattr(mac_mod.time, "sleep", lambda *_: None)

    result = engine._ensure_app_running("Terminal", min_windows=1, timeout=5.0)
    assert result >= 1
    assert launched["cmd"][:2] == ["open", "-a"]


def test_ensure_app_running_no_launch_when_already_open(engine, monkeypatch):
    monkeypatch.setattr(engine, "_standard_window_count", lambda proc: 2)
    called = {"popen": False}
    monkeypatch.setattr(mac_mod.subprocess, "Popen",
                        lambda *a, **k: called.__setitem__("popen", True))
    result = engine._ensure_app_running("Terminal", min_windows=1)
    assert result == 2
    assert called["popen"] is False


# ── Safari restore script assembly ────────────────────────────────────────

def test_restore_safari_creates_window_with_all_tabs_and_bounds(engine, monkeypatch):
    scripts = []
    monkeypatch.setattr(mac_mod, "_run_apple",
                        lambda script, *a, **k: scripts.append(script) or "ok")
    monkeypatch.setattr(engine, "_standard_window_count", lambda proc: 0)  # Safari closed

    entry = {"app": "Safari", "kind": "safari", "x": 10, "y": 20, "w": 600, "h": 500,
             "tabs": ["https://one.example/", "https://two.example/"], "current_tab": 2}
    restored, failures = engine._restore_safari([entry])

    assert restored == 1 and failures == []
    blob = "\n".join(scripts)
    assert "https://one.example/" in blob
    assert "https://two.example/" in blob
    # bounds {l,t,r,b} = {10,20,610,520}
    assert "610" in blob and "520" in blob


# ── apply_layout orchestration + partial-failure reporting ────────────────

def test_apply_layout_reports_launch_and_partial_failure(engine, monkeypatch):
    _seed_layout(engine, "work", [
        {"app": "Code", "win": 1, "x": 0, "y": 0, "w": 700, "h": 800},
        {"app": "Terminal", "win": 1, "x": 700, "y": 0, "w": 700, "h": 800},
    ])
    monkeypatch.setattr(engine, "_multi_display_note", lambda: "")
    # Code launches fine and positions; Terminal fails to launch (0 windows).
    def fake_ensure(app_name, min_windows=1, **k):
        return 1 if app_name != "Terminal" else 0
    monkeypatch.setattr(engine, "_ensure_app_running", fake_ensure)
    monkeypatch.setattr(engine, "_position_nth_window",
                        lambda proc, idx, x, y, w, h: proc != "Terminal")
    # Nothing was running beforehand -> both count as launched attempts.
    monkeypatch.setattr(engine, "_standard_window_count", lambda proc: 0)

    result = engine.apply_layout("work")
    assert "Code" in result
    # Partial failure must be surfaced, not silent.
    assert "Terminal" in result
    assert "1" in result  # restored 1 window


def test_apply_layout_still_handles_old_style_layout(engine, monkeypatch):
    """A layout saved before this change (flat app/x/y/w/h) still applies."""
    _seed_layout(engine, "old", [{"app": "Safari", "x": 0, "y": 33, "w": 700, "h": 800}])
    monkeypatch.setattr(engine, "_multi_display_note", lambda: "")
    monkeypatch.setattr(engine, "_ensure_app_running", lambda *a, **k: 1)
    positioned = []
    monkeypatch.setattr(engine, "_position_nth_window",
                        lambda proc, idx, x, y, w, h: positioned.append((proc, x, y, w, h)) or True)
    monkeypatch.setattr(engine, "_standard_window_count", lambda proc: 1)
    result = engine.apply_layout("old")
    assert ("Safari", 0, 33, 700, 800) in positioned
    assert "old" in result
