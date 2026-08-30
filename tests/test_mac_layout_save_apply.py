"""Regression tests for the 'coding layout' save/apply bug.

Two real defects were behind "I asked for my coding layout and got the wrong
arrangement, then I saved the current one and it *still* applied wrong":

1. Namespace collision. A user-saved layout ("coding" in window_layouts) and a
   hardcoded built-in ("coding setup" -> _layout_coding) were reachable by
   near-identical phrases through different routing paths, so which arrangement
   applied depended on exact wording. A saved layout must WIN over the built-in.

2. Indiscriminate capture. save_layout snapshotted the front window of *every*
   visible process (menubar agents, auto-clicker utilities, ...), polluting the
   saved layout. Capture must be restricted to real foreground app windows.
"""

import json

import pytest

import tools.mac_automations as mac_mod
from tools.mac_automations import MacAutomationEngine


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A MacAutomationEngine backed by a throwaway SQLite DB.

    Redirect get_connection's DB_PATH to a temp file and no-op log_task so the
    engine's writes don't need the full jarvis schema.
    """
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


# ── Root cause #1: saved layout overrides the built-in ────────────────────

def test_saved_layout_overrides_builtin_coding(engine, monkeypatch):
    """_exec_layout('coding') must use the saved layout, not the built-in,
    when a saved 'coding' layout exists."""
    _seed_layout(engine, "coding", [{"app": "Safari", "x": 0, "y": 33, "w": 700, "h": 800}])

    monkeypatch.setattr(engine, "_layout_coding", lambda: "BUILTIN")
    monkeypatch.setattr(engine, "apply_layout", lambda name: f"SAVED:{name}")

    assert engine._exec_layout({"type": "layout", "layout": "coding"}) == "SAVED:coding"


def test_builtin_used_when_no_saved_layout(engine, monkeypatch):
    """With no saved 'coding' layout, _exec_layout falls back to the built-in."""
    monkeypatch.setattr(engine, "_layout_coding", lambda: "BUILTIN")
    monkeypatch.setattr(engine, "apply_layout", lambda name: f"SAVED:{name}")

    assert engine._exec_layout({"type": "layout", "layout": "coding"}) == "BUILTIN"


def test_saved_override_is_case_insensitive(engine, monkeypatch):
    """A layout saved as 'Coding' still overrides the built-in for 'coding'."""
    _seed_layout(engine, "Coding", [{"app": "Safari", "x": 0, "y": 0, "w": 700, "h": 800}])
    monkeypatch.setattr(engine, "_layout_coding", lambda: "BUILTIN")
    monkeypatch.setattr(engine, "apply_layout", lambda name: f"SAVED:{name}")

    assert engine._exec_layout({"type": "layout", "layout": "coding"}) == "SAVED:coding"


def test_saved_override_does_not_fuzzy_match_unrelated_layout(engine, monkeypatch):
    """An unrelated saved layout must NOT be treated as an override for 'coding'
    (the override check is exact, not fuzzy) — otherwise the built-in never runs."""
    _seed_layout(engine, "gaming", [{"app": "Safari", "x": 0, "y": 0, "w": 700, "h": 800}])
    monkeypatch.setattr(engine, "_layout_coding", lambda: "BUILTIN")
    monkeypatch.setattr(engine, "apply_layout", lambda name: f"SAVED:{name}")

    assert engine._exec_layout({"type": "layout", "layout": "coding"}) == "BUILTIN"


def test_coding_setup_automation_prefers_saved_layout(engine, monkeypatch):
    """The exact reported bug: running the built-in 'coding setup' automation
    must apply the user's saved layout, not the hardcoded arrangement."""
    _seed_layout(engine, "coding", [{"app": "Code", "x": 735, "y": 33, "w": 735, "h": 849}])
    monkeypatch.setattr(engine, "_layout_coding", lambda: "BUILTIN")
    monkeypatch.setattr(engine, "apply_layout", lambda name: f"SAVED:{name}")

    result = engine.execute_automation("coding setup")
    assert result == "SAVED:coding"


# ── Save -> apply round-trip ──────────────────────────────────────────────

def test_save_apply_round_trip(engine, monkeypatch):
    """Capturing an arrangement and re-applying it restores the same positions."""
    # Generic System Events capture (new ';'-delimited, multi-window format).
    monkeypatch.setattr(
        mac_mod, "_run_apple",
        lambda *a, **k: "Code;1;735;33;735;849|Terminal;1;0;33;700;849|",
    )
    monkeypatch.setattr(mac_mod, "_display_count", lambda: 1)
    # Force Safari window count to 0 so the Safari capture pass is skipped here.
    monkeypatch.setattr(engine, "_standard_window_count", lambda proc: 0)
    engine.save_layout("coding")

    moves = []
    monkeypatch.setattr(engine, "_ensure_app_running", lambda *a, **k: 1)
    monkeypatch.setattr(
        engine, "_position_nth_window",
        lambda proc, idx, x, y, w, h: moves.append((proc, x, y, w, h)) or True,
    )
    result = engine.apply_layout("coding")

    assert "coding" in result
    assert ("Code", 735, 33, 735, 849) in moves
    assert ("Terminal", 0, 33, 700, 849) in moves


# ── Root cause #2: capture filters out background utilities ───────────────

def test_capture_script_filters_background_and_nonstandard_windows(engine, monkeypatch):
    """save_layout's capture must exclude background-only processes and any
    window that isn't a standard app window (the guard that keeps junk like an
    auto-clicker's floating panel out of the layout)."""
    scripts = []

    def _fake_run_apple(script, *a, **k):
        scripts.append(script)
        return ""

    monkeypatch.setattr(mac_mod, "_run_apple", _fake_run_apple)
    monkeypatch.setattr(mac_mod, "_display_count", lambda: 1)
    monkeypatch.setattr(engine, "_standard_window_count", lambda proc: 0)
    engine.save_layout("coding")

    blob = "\n".join(scripts)
    assert "background only is false" in blob
    assert "AXStandardWindow" in blob
