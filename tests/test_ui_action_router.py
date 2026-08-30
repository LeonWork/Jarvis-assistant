"""Router-ordering tests for the unified ui_action entrypoint (P3b).

ui_action(app, instruction) is the single deterministic AX-first→vision router:

  1. P1 trust: if AccessibilityControl.available is False, skip the AX tree
     entirely and go straight to the control-agent's unified vision driver.
  2. Otherwise attempt AX via the hardened perform_action (P0 gate + P2 indexed
     resolution), which itself falls back to vision on an empty/opaque tree, an
     out-of-range index, or "none".

These tests pin the ORDERING — that AX is tried first when it can serve the
request and vision only takes over on the defined triggers. The AX path used is
the REAL perform_action (so P0/P1/P2 are exercised, not re-implemented); only the
tree read, the planner, and the vision driver are stubbed.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).parent.parent))

import agents.control_agent as ca
import tools.accessibility_control as ax_mod
from tools.accessibility_control import AccessibilityControl


def _resp(json_str: str):
    return SimpleNamespace(content=[SimpleNamespace(text=json_str)])


def _real_ac(monkeypatch, records, plan, *, usable=True):
    """A real AccessibilityControl wired so perform_action runs headlessly. Returns
    (ac, vision_calls, clicks) — vision_calls records the AC-internal vision driver,
    clicks records AX clicks."""
    ac = AccessibilityControl()
    monkeypatch.setattr(ax_mod, "_AX", True)
    ac._trust = SimpleNamespace(is_usable=lambda: usable)
    vision_calls, clicks = [], []
    monkeypatch.setattr(ac, "_interactive_elements",
                        lambda app, max_items=40: ("Window", records))
    monkeypatch.setattr(ac, "click", lambda el: clicks.append(el) or True)
    fake_vision = SimpleNamespace(
        available=True,
        do_task=lambda task, progress_callback=None: vision_calls.append(task) or "VISION-DID-IT")
    monkeypatch.setattr(ac, "_ensure_vision", lambda: fake_vision)
    if plan is not None:
        monkeypatch.setattr(ax_mod, "call_model", lambda **k: _resp(json.dumps(plan)))
    return ac, vision_calls, clicks


@pytest.fixture
def agent():
    return ca.ControlAgent(trajectory_store=False)


# ── 1. AX trusted & resolvable → AX used, control-agent vision untouched ──

def test_trusted_and_resolvable_uses_ax_not_vision(agent, monkeypatch):
    records = [{"index": 0, "role": "AXButton", "label": "Compose", "element": "EL_COMPOSE"}]
    ac, ax_vision, clicks = _real_ac(monkeypatch, records,
                                     {"action": "click", "index": 0, "reason": "x"})
    monkeypatch.setattr(agent, "_ensure_accessibility", lambda: ac)
    ca_vision = []
    monkeypatch.setattr(agent, "_vision_task", lambda task: ca_vision.append(task) or "CA-VISION")

    out = agent._ui_action("Mail", "open the composer")

    assert clicks == ["EL_COMPOSE"], "AX should resolve and click"
    assert ax_vision == [] and ca_vision == [], "vision must never be invoked"
    assert "Compose" in out


# ── 2. AX untrusted → skip the tree, straight to unified vision ──

def test_untrusted_skips_straight_to_vision(agent, monkeypatch):
    ac, ax_vision, clicks = _real_ac(monkeypatch, [], None, usable=False)
    read = {"n": 0}
    monkeypatch.setattr(ac, "_interactive_elements",
                        lambda app, max_items=40: read.__setitem__("n", read["n"] + 1) or ("W", []))
    monkeypatch.setattr(agent, "_ensure_accessibility", lambda: ac)
    ca_vision = []
    monkeypatch.setattr(agent, "_vision_task", lambda task: ca_vision.append(task) or "CA-VISION")

    out = agent._ui_action("Mail", "click send")

    assert read["n"] == 0, "must not read the AX tree when untrusted"
    assert ca_vision == ["In Mail: click send"], "must go straight to unified vision"
    assert out == "CA-VISION"


# ── 3. Empty/opaque AX tree → AX tried first, then vision ──

def test_empty_tree_falls_back_to_vision(agent, monkeypatch):
    ac, ax_vision, clicks = _real_ac(monkeypatch, [], {"action": "none", "index": -1})
    monkeypatch.setattr(agent, "_ensure_accessibility", lambda: ac)

    out = agent._ui_action("Sandboxed", "do the thing")

    assert ax_vision == ["In Sandboxed: do the thing"], "empty tree must fall back to vision"
    assert clicks == []
    assert out == "VISION-DID-IT"


# ── 4. Out-of-range index → AX tried first, then vision ──

def test_out_of_range_index_falls_back_to_vision(agent, monkeypatch):
    records = [{"index": 0, "role": "AXButton", "label": "OK", "element": "EL_OK"}]
    ac, ax_vision, clicks = _real_ac(monkeypatch, records, {"action": "click", "index": 7})
    monkeypatch.setattr(agent, "_ensure_accessibility", lambda: ac)

    out = agent._ui_action("Mail", "click the nonexistent button")

    assert clicks == [], "an out-of-range index must not click a wrong element"
    assert ax_vision == ["In Mail: click the nonexistent button"], "must fall back to vision"


# ── P3d: the redundant verbs are retired from the LLM-visible surface ──

def test_redundant_verbs_removed_from_tool_surface():
    """ax_action (deprecated alias) and click (raw pixel, 0 real usage, redundant
    with vision_task) are gone from the tool list; ui_action/ax_read/vision_task
    remain as the collapsed, capability-partitioned surface."""
    names = {t["name"] for t in ca.TOOLS}
    assert "ax_action" not in names and "click" not in names
    assert {"ui_action", "ax_read", "vision_task"} <= names


def test_retired_verbs_unknown_to_dispatch(agent):
    assert agent._dispatch("ax_action", {"app_name": "Mail", "instruction": "x"}, False) \
        == "Unknown verb: ax_action"
    assert agent._dispatch("click", {"x": 1, "y": 2}, False) == "Unknown verb: click"


def test_dispatch_routes_ui_action(agent, monkeypatch):
    seen = []
    monkeypatch.setattr(agent, "_ui_action",
                        lambda app, instruction, approve_risky=False:
                        seen.append((app, instruction)) or "OK")
    agent._dispatch("ui_action", {"app_name": "Mail", "instruction": "click send"}, False)
    assert seen == [("Mail", "click send")]
