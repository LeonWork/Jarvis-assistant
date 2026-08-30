"""Safety parity for AX-based click targeting (P0, security-critical).

`AccessibilityControl.perform_action` resolves a target LABEL from the AX tree
and then clicks/sets/selects it. Before this change it executed that action with
no destructive-action gate — so in a clean (untainted) turn an AX-resolved click
on "Send"/"Delete"/"Buy" fired without the confirmation the vision loops always
apply. These tests pin the gate, reusing tools/mac_control_safety.py.

The AX tree read + model planning are stubbed so the gate logic is tested
headlessly; the live AX path is exercised separately in the session's live check.
"""

from types import SimpleNamespace

import pytest

import tools.accessibility_control as ax_mod
from tools.accessibility_control import AccessibilityControl


def _resp(json_str: str):
    return SimpleNamespace(content=[SimpleNamespace(text=json_str)])


@pytest.fixture
def ax(monkeypatch):
    """An AccessibilityControl with the AX tree + planner stubbed, so perform_action
    reaches its execute step deterministically. `ax.clicks` records executed clicks."""
    ac = AccessibilityControl()
    # `available` is now a trust-backed property (P1). Inject a healthy trust
    # checker + force the framework flag so the gate logic is exercised the same
    # way regardless of whether pyobjc is importable on the test host.
    monkeypatch.setattr(ax_mod, "_AX", True)
    ac._trust = SimpleNamespace(is_usable=lambda: True)
    ac.clicks = []
    ac.sets = []
    ac.menus = []
    # Interactive controls the planner picks from by index (P2). Non-empty so we
    # don't take the empty-tree vision fallback. The gate keys off the RESOLVED
    # label of the chosen index, so these labels drive is_destructive/safety_block.
    records = [
        {"index": 0, "role": "AXButton", "label": "Send", "element": "EL_SEND"},
        {"index": 1, "role": "AXButton", "label": "Compose", "element": "EL_COMPOSE"},
        {"index": 2, "role": "AXButton", "label": "Some Toggle", "element": "EL_TOGGLE"},
    ]
    monkeypatch.setattr(ac, "_interactive_elements",
                        lambda app, max_items=40: ("Inbox", records))
    monkeypatch.setattr(ac, "click", lambda el: ac.clicks.append(el) or True)
    monkeypatch.setattr(ac, "set_value", lambda el, txt: ac.sets.append((el, txt)) or True)
    monkeypatch.setattr(ac, "select_menu",
                        lambda app, menu, item: ac.menus.append((menu, item)) or True)
    monkeypatch.setattr(ac, "_ensure_vision", lambda: None)
    return ac


def _plan(monkeypatch, **fields):
    import json
    monkeypatch.setattr(ax_mod, "call_model", lambda **k: _resp(json.dumps(fields)))


# ── the gap this session closes ───────────────────────────────────────────

def test_destructive_ax_click_is_gated_not_executed(ax, monkeypatch):
    _plan(monkeypatch, action="click", index=0, reason="send the mail")
    result = ax.perform_action("Mail", "click send", approved=False)
    assert ax.clicks == [], "destructive AX click must not fire without confirmation"
    assert ax._pending is not None
    assert "confirm" in result.lower()


def test_destructive_ax_click_executes_when_approved(ax, monkeypatch):
    _plan(monkeypatch, action="click", index=0, reason="send the mail")
    result = ax.perform_action("Mail", "click send", approved=True)
    assert len(ax.clicks) == 1, "approved destructive AX click should execute"
    assert ax._pending is None
    assert "Clicked" in result


def test_resume_executes_the_gated_action(ax, monkeypatch):
    _plan(monkeypatch, action="click", index=0, reason="send the mail")
    ax.perform_action("Mail", "click send", approved=False)
    assert ax.clicks == []
    out = ax.resume()
    assert len(ax.clicks) == 1, "resume() should run the previously-gated action"
    assert ax._pending is None
    assert "Clicked" in out


def test_cancel_clears_pending_without_executing(ax, monkeypatch):
    _plan(monkeypatch, action="click", index=0, reason="send the mail")
    ax.perform_action("Mail", "click send", approved=False)
    ax.cancel()
    assert ax._pending is None
    assert ax.clicks == []


# ── must NOT over-trigger on benign targets ───────────────────────────────

def test_benign_ax_click_is_not_gated(ax, monkeypatch):
    _plan(monkeypatch, action="click", index=1, reason="open composer")
    result = ax.perform_action("Mail", "click compose", approved=False)
    assert len(ax.clicks) == 1, "benign AX click must proceed without a gate"
    assert ax._pending is None
    assert "Clicked" in result


# ── blocked contexts (system settings / financial) refuse up front ────────

def test_system_settings_context_is_refused(ax, monkeypatch):
    _plan(monkeypatch, action="click", index=2, reason="x")
    result = ax.perform_action("System Settings",
                               "turn off privacy and security", approved=False)
    assert ax.clicks == [], "must refuse a System-Settings context without approval"
    assert "approve" in result.lower()


def test_destructive_menu_item_is_gated(ax, monkeypatch):
    _plan(monkeypatch, action="select_menu", menu="Account", item="Delete Account",
          reason="x")
    result = ax.perform_action("Mail", "delete my account", approved=False)
    assert ax.menus == [], "destructive menu selection must be gated"
    assert ax._pending is not None
