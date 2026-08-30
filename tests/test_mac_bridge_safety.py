"""Safety parity for the Mac Bridge action path (P3a, security-critical).

`ControlAgent._native_ui_action` executes AXPress/set_value on a native element
by opaque handle through the signed Mac Bridge. Before this change it fired with
NO destructive-action gate — so in a clean (untainted) turn a bridge "press the
Send button" ran without the confirmation the PyObjC AX path (P0) and the vision
loops always apply. The Mac Bridge exposes the SAME AX C-API as the in-process
path, so it must gate identically.

These tests characterize the original gap first (a destructive bridge action used
to proceed), then pin the fix. The gate reuses tools/mac_control_safety.py's
shared predicates (never forks them) and routes a positive match through the same
unified `_approve` / `pending_desc` gate as run_shell and the AX path.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

import agents.control_agent as ca


NODES = [
    {"handle": "h_send", "role": "AXButton", "title": "Send", "actions": ["AXPress"]},
    {"handle": "h_compose", "role": "AXButton", "title": "Compose", "actions": ["AXPress"]},
    {"handle": "h_priv", "role": "AXButton", "title": "Privacy & Security",
     "actions": ["AXPress"]},
    {"handle": "h_field", "role": "AXTextField", "label": "Search field",
     "actions": ["AXSetValue"]},
]


class _FakeBridge:
    """Records ui.perform calls instead of touching the live bridge."""

    def __init__(self, nodes):
        self._nodes = nodes
        self.performed = []

    def snapshot(self, app=None, max_nodes=500):
        return {"app": app or "App", "pid": 1, "nodes": self._nodes, "truncated": False}

    def perform(self, handle, action, value=None):
        self.performed.append((handle, action, value))
        return {"performed": True, "handle": handle, "action": action}


@pytest.fixture
def agent_bridge(monkeypatch):
    agent = ca.ControlAgent(trajectory_store=False)
    bridge = _FakeBridge(NODES)
    agent.bridge = bridge
    # A snapshot is what the model calls first; it populates the handle→label
    # cache the gate keys off, exactly as the real flow does.
    agent._native_ui_snapshot("Mail", 500)
    return agent, bridge


# ── the gap this session closes ───────────────────────────────────────────

def test_destructive_bridge_press_is_gated_not_executed(agent_bridge):
    agent, bridge = agent_bridge
    out = agent._native_ui_action("h_send", "press")
    assert bridge.performed == [], "destructive bridge press must not fire without confirmation"
    assert agent.pending_desc is not None
    assert "approval" in out.lower()


def test_destructive_bridge_press_executes_when_approved(agent_bridge):
    agent, bridge = agent_bridge
    out = agent._native_ui_action("h_send", "press", None, approve_risky=True)
    assert len(bridge.performed) == 1, "approved destructive bridge press should execute"
    assert "performed" in out


def test_blocked_context_bridge_action_is_gated(agent_bridge):
    agent, bridge = agent_bridge
    out = agent._native_ui_action("h_priv", "press")
    assert bridge.performed == [], "a protected-context element must not fire ungated"
    assert agent.pending_desc is not None
    assert "approval" in out.lower()


def test_destructive_set_value_is_gated(agent_bridge):
    # The typed value itself reads as a state-changing action.
    agent, bridge = agent_bridge
    out = agent._native_ui_action("h_field", "set_value", "confirm purchase")
    assert bridge.performed == [], "a destructive set_value must be gated"
    assert agent.pending_desc is not None


def test_unknown_handle_is_fail_safe_gated(agent_bridge):
    # A handle no snapshot captured can't be verified safe → require approval.
    agent, bridge = agent_bridge
    out = agent._native_ui_action("h_ghost", "press")
    assert bridge.performed == [], "an unverifiable handle must not fire ungated"
    assert agent.pending_desc is not None


# ── must NOT over-trigger on benign actions ───────────────────────────────

def test_benign_bridge_press_is_not_gated(agent_bridge):
    agent, bridge = agent_bridge
    out = agent._native_ui_action("h_compose", "press")
    assert len(bridge.performed) == 1, "a benign bridge press must proceed without a gate"
    assert agent.pending_desc is None
    assert "performed" in out


def test_benign_set_value_is_not_gated(agent_bridge):
    agent, bridge = agent_bridge
    out = agent._native_ui_action("h_field", "set_value", "hello world")
    assert len(bridge.performed) == 1, "a benign set_value must proceed"
    assert agent.pending_desc is None
