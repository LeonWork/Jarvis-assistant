"""P2 — AX tree quality: action-based interactivity + numbered element indexing.

Two upgrades to how perform_action discovers and resolves targets:

1. Interactivity is decided by the AX *actions* an element actually exposes
   (AXPress/AXShowMenu/…) plus AXEnabled — not a fixed role whitelist. A disabled
   control (AXEnabled False) is excluded even if it would press.
2. Discovered controls are presented to the planner as a stable numbered list and
   the model picks by INDEX, resolved back to that exact element — instead of
   re-searching by label substring, which collided when one label was a substring
   of another ("Reply" ⊂ "Reply All", "Save" ⊂ "Save As…").

The P0 safety gate and P1 trust check are unchanged; these tests also confirm the
resolved-by-index label still feeds the destructive-action gate.
"""
from types import SimpleNamespace

import pytest

import tools.accessibility_control as ax_mod
from tools.accessibility_control import AccessibilityControl


# ── 1. action-based interactivity (the pure predicate) ─────────────────────

def test_element_with_press_action_is_interactive():
    assert AccessibilityControl._interactive_from(["AXPress"], None, "AXButton") is True


def test_disabled_element_is_not_interactive_even_with_press():
    # AXEnabled explicitly False → excluded, even though it exposes AXPress.
    assert AccessibilityControl._interactive_from(["AXPress"], False, "AXButton") is False
    assert AccessibilityControl._interactive_from(["AXPress"], 0, "AXButton") is False


def test_show_menu_and_confirm_actions_count_as_interactive():
    assert AccessibilityControl._interactive_from(["AXShowMenu"], True, "AXPopUpButton") is True
    assert AccessibilityControl._interactive_from(["AXConfirm"], None, "AXSheet") is True


def test_non_actionable_static_element_is_not_interactive():
    # No interactive action, not a text-entry role → not interactive.
    assert AccessibilityControl._interactive_from([], None, "AXStaticText") is False
    assert AccessibilityControl._interactive_from(["AXScrollToVisible"], None, "AXGroup") is False


def test_text_entry_role_is_interactive_without_an_action():
    # Typing isn't modelled as an AX action, so text fields are interactive by role.
    assert AccessibilityControl._interactive_from([], None, "AXTextField") is True
    assert AccessibilityControl._interactive_from([], None, "AXTextArea") is True
    # …but a disabled text field is still excluded.
    assert AccessibilityControl._interactive_from([], False, "AXTextField") is False


# ── perform_action fixture (index resolution path) ─────────────────────────

def _resp(json_str: str):
    return SimpleNamespace(content=[SimpleNamespace(text=json_str)])


def _plan(monkeypatch, **fields):
    import json
    monkeypatch.setattr(ax_mod, "call_model", lambda **k: _resp(json.dumps(fields)))


@pytest.fixture
def ax(monkeypatch):
    ac = AccessibilityControl()
    monkeypatch.setattr(ax_mod, "_AX", True)
    ac._trust = SimpleNamespace(is_usable=lambda: True)
    ac.clicked = []
    ac.typed = []
    # find_by_label must NOT be used on the index path — record if it ever is.
    ac.label_lookups = []
    monkeypatch.setattr(ac, "click", lambda el: ac.clicked.append(el) or True)
    monkeypatch.setattr(ac, "set_value", lambda el, txt: ac.typed.append((el, txt)) or True)
    monkeypatch.setattr(ac, "find_by_label",
                        lambda app, target: ac.label_lookups.append(target) or None)
    monkeypatch.setattr(ac, "_ensure_vision", lambda: None)
    return ac


def _elements(monkeypatch, ax, records, title="App — Win"):
    monkeypatch.setattr(ax, "_interactive_elements", lambda app, max_items=40: (title, records))


# ── 2 + 3. numbered indexing resolves substring ambiguity ──────────────────

def test_indexed_click_targets_the_chosen_element(ax, monkeypatch):
    # Tree order puts "Reply All" first, so the OLD find_by_label("reply") would
    # have returned EL_ALL. Indexed resolution must click the exact EL_REPLY.
    records = [
        {"index": 0, "role": "AXButton", "label": "Reply All", "element": "EL_ALL"},
        {"index": 1, "role": "AXButton", "label": "Reply", "element": "EL_REPLY"},
    ]
    _elements(monkeypatch, ax, records)
    _plan(monkeypatch, action="click", index=1, reason="reply to sender")

    out = ax.perform_action("Mail", "reply to this", approved=False)

    assert ax.clicked == ["EL_REPLY"], "index must resolve the exact element"
    assert ax.label_lookups == [], "index path must not fall back to label substring"
    assert "Reply" in out


def test_indexed_set_value_types_into_chosen_field(ax, monkeypatch):
    records = [
        {"index": 0, "role": "AXTextField", "label": "Search", "element": "EL_SEARCH"},
        {"index": 1, "role": "AXTextArea", "label": "Body", "element": "EL_BODY"},
    ]
    _elements(monkeypatch, ax, records)
    _plan(monkeypatch, action="set_value", index=1, text="hello there")

    ax.perform_action("Mail", "write hello there in the body", approved=False)

    assert ax.typed == [("EL_BODY", "hello there")]


def test_out_of_range_index_does_not_click_and_falls_back(ax, monkeypatch):
    records = [{"index": 0, "role": "AXButton", "label": "OK", "element": "EL_OK"}]
    _elements(monkeypatch, ax, records)
    _plan(monkeypatch, action="click", index=7, reason="bad index")

    out = ax.perform_action("App", "do the thing", approved=False)

    assert ax.clicked == [], "an invalid index must never click a wrong element"
    assert "couldn't" in out.lower() or "can't" in out.lower()


# ── 4. resolved-by-index label still drives the P0 safety gate ─────────────

def test_indexed_destructive_label_is_gated(ax, monkeypatch):
    records = [
        {"index": 0, "role": "AXButton", "label": "Send", "element": "EL_SEND"},
        {"index": 1, "role": "AXButton", "label": "Save Draft", "element": "EL_DRAFT"},
    ]
    _elements(monkeypatch, ax, records)
    _plan(monkeypatch, action="click", index=0, reason="send it")

    out = ax.perform_action("Mail", "send this", approved=False)

    assert ax.clicked == [], "destructive resolved label must gate, not execute"
    assert ax._pending is not None
    assert "confirm" in out.lower()

    # …and resume acts on the SAME element captured at gate time.
    ax.resume()
    assert ax.clicked == ["EL_SEND"]


def test_indexed_benign_label_is_not_gated(ax, monkeypatch):
    records = [
        {"index": 0, "role": "AXButton", "label": "Send", "element": "EL_SEND"},
        {"index": 1, "role": "AXButton", "label": "Compose", "element": "EL_COMPOSE"},
    ]
    _elements(monkeypatch, ax, records)
    _plan(monkeypatch, action="click", index=1, reason="start a new message")

    ax.perform_action("Mail", "compose a message", approved=False)

    assert ax.clicked == ["EL_COMPOSE"]
    assert ax._pending is None
