"""P3c — the Mac Bridge as the P1-STALE fallback tier of the ui_action router.

The router's ordering becomes three tiers:

  1. AX trusted           → perform_action (P0/P2), bridge NEVER touched.
  2. AX unusable + STALE   → try the independently-signed Mac Bridge FIRST
                             (its own TCC grant can survive a stale in-process
                             cache), gated identically via _native_ui_action (P3a);
                             fall through to vision only if the bridge can't help.
  3. AX untrusted (never granted, NOT stale) or any other unusable state
                           → straight to vision, bridge NEVER touched.

The crux is the STALE-vs-untrusted distinction: AccessibilityControl.available is
False for BOTH, but only STALE (AXTrust.degraded, set sticky solely on the stale
ladder) justifies the bridge. These tests pin that the bridge tier fires for STALE
and ONLY for STALE, that P3a's gate/FIDES still apply through it, and that every
bridge-can't-help path falls cleanly through to the final vision tier.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).parent.parent))

import agents.control_agent as ca
import tools.accessibility_control as ax_mod
from tools.accessibility_control import AccessibilityControl
from tools.ax_trust import AXTrust, kAXErrorAPIDisabled
from tools.mac_bridge_client import MacBridgeError


NODES = [
    {"handle": "h_compose", "role": "AXButton", "title": "Compose", "actions": ["AXPress"]},
    {"handle": "h_send", "role": "AXButton", "title": "Send", "actions": ["AXPress"]},
]


def _resp(json_str: str):
    return SimpleNamespace(content=[SimpleNamespace(text=json_str)])


class _FakeAC:
    """Minimal AccessibilityControl stand-in exposing the two signals the router
    reads (available, is_stale) plus a recording perform_action."""

    def __init__(self, *, available, stale=False, perform_result="AX-DID-IT"):
        self.available = available
        self.is_stale = stale
        self.progress_callback = None
        self._pending = None
        self._perform_result = perform_result
        self.performed = []

    def perform_action(self, app, instruction, approved=False):
        self.performed.append((app, instruction, approved))
        return self._perform_result


class _FakeBridge:
    """Records snapshot/perform; can simulate an unreachable or mid-action-dead
    bridge to exercise the clean fall-through-to-vision path."""

    def __init__(self, nodes, *, snapshot_raises=False, perform_raises=False):
        self._nodes = nodes
        self.snapshots = []
        self.performed = []
        self._snapshot_raises = snapshot_raises
        self._perform_raises = perform_raises

    def snapshot(self, app=None, max_nodes=500):
        self.snapshots.append(app)
        if self._snapshot_raises:
            raise MacBridgeError("bridge down")
        return {"app": app or "App", "pid": 1, "nodes": self._nodes, "truncated": False}

    def perform(self, handle, action, value=None):
        if self._perform_raises:
            raise MacBridgeError("bridge died mid-action")
        self.performed.append((handle, action, value))
        return {"performed": True, "handle": handle, "action": action}


@pytest.fixture
def agent():
    return ca.ControlAgent(trajectory_store=False)


def _wire(agent, monkeypatch, ac, bridge, *, plan=None):
    """Attach a fake AC + bridge, stub the planner and vision. Returns the list
    that records vision calls."""
    monkeypatch.setattr(agent, "_ensure_accessibility", lambda: ac)
    agent.bridge = bridge
    vision = []
    monkeypatch.setattr(agent, "_vision_task",
                        lambda task: vision.append(task) or "VISION")
    if plan is not None:
        monkeypatch.setattr(ca, "call_model", lambda **k: _resp(plan))
    return vision


# ── 1. AX trusted → bridge never invoked ───────────────────────────────────

def test_ax_trusted_bridge_never_invoked(agent, monkeypatch):
    ac = _FakeAC(available=True)
    bridge = _FakeBridge(NODES)
    vision = _wire(agent, monkeypatch, ac, bridge)

    out = agent._ui_action("Mail", "open the composer")

    assert ac.performed == [("Mail", "open the composer", False)]
    assert bridge.snapshots == [] and bridge.performed == [], "bridge must not be touched when AX is trusted"
    assert vision == [], "vision must not be touched when AX is trusted"
    assert out == "AX-DID-IT"


# ── 2. AX STALE + bridge works → bridge handles it, vision untouched ────────

def test_stale_bridge_handles_it_vision_untouched(agent, monkeypatch):
    ac = _FakeAC(available=False, stale=True)
    bridge = _FakeBridge(NODES)
    vision = _wire(agent, monkeypatch, ac, bridge,
                   plan='{"handle":"h_compose","action":"press","reason":"x"}')

    out = agent._ui_action("Mail", "start a new message")

    assert bridge.snapshots == ["Mail"], "stale AX must consult the bridge"
    assert bridge.performed == [("h_compose", "press", None)], "bridge should perform the benign action"
    assert vision == [], "vision must NOT run when the bridge handled it"
    assert "performed" in out


# ── 3a. AX STALE + bridge unreachable → falls through to vision ─────────────

def test_stale_bridge_unreachable_falls_through_to_vision(agent, monkeypatch):
    ac = _FakeAC(available=False, stale=True)
    bridge = _FakeBridge(NODES, snapshot_raises=True)
    vision = _wire(agent, monkeypatch, ac, bridge,
                   plan='{"handle":"h_compose","action":"press"}')

    out = agent._ui_action("Mail", "start a new message")

    assert bridge.performed == [], "an unreachable bridge must perform nothing"
    assert vision == ["In Mail: start a new message"], "must fall through to vision"
    assert out == "VISION"


# ── 3b. AX STALE + bridge dies mid-action → falls through to vision ─────────

def test_stale_bridge_perform_error_falls_through_to_vision(agent, monkeypatch):
    ac = _FakeAC(available=False, stale=True)
    bridge = _FakeBridge(NODES, perform_raises=True)
    vision = _wire(agent, monkeypatch, ac, bridge,
                   plan='{"handle":"h_compose","action":"press"}')

    out = agent._ui_action("Mail", "start a new message")

    assert vision == ["In Mail: start a new message"], "a bridge error mid-action must fall through to vision"
    assert out == "VISION"


# ── 3c. AX STALE + bridge has no matching target → falls through to vision ──

def test_stale_bridge_no_match_falls_through_to_vision(agent, monkeypatch):
    ac = _FakeAC(available=False, stale=True)
    bridge = _FakeBridge(NODES)
    vision = _wire(agent, monkeypatch, ac, bridge,
                   plan='{"handle":"","action":"none","reason":"nothing fits"}')

    out = agent._ui_action("Mail", "do something impossible")

    assert bridge.performed == [], "no confident target → nothing performed"
    assert vision == ["In Mail: do something impossible"], "must fall through to vision"
    assert out == "VISION"


# ── 4. AX UNTRUSTED (not stale) → bridge skipped, straight to vision ────────

def test_untrusted_not_stale_skips_bridge(agent, monkeypatch):
    """The core STALE-vs-untrusted distinction: a never-granted state must NOT be
    routed through the bridge (no reason it'd succeed) — it goes straight to
    vision exactly as P3b, and the bridge is never even consulted."""
    ac = _FakeAC(available=False, stale=False)
    bridge = _FakeBridge(NODES)
    vision = _wire(agent, monkeypatch, ac, bridge,
                   plan='{"handle":"h_compose","action":"press"}')

    out = agent._ui_action("Mail", "click send")

    assert bridge.snapshots == [] and bridge.performed == [], "untrusted must NOT consult the bridge"
    assert vision == ["In Mail: click send"], "untrusted goes straight to vision"
    assert out == "VISION"


# ── 5. P3a safety gate still applies through the stale bridge tier ──────────

def test_p3a_gate_holds_destructive_action_through_stale_tier(agent, monkeypatch):
    ac = _FakeAC(available=False, stale=True)
    bridge = _FakeBridge(NODES)
    vision = _wire(agent, monkeypatch, ac, bridge,
                   plan='{"handle":"h_send","action":"press","reason":"send it"}')

    out = agent._ui_action("Mail", "send the email", approve_risky=False)

    assert bridge.performed == [], "a destructive bridge action must be gated, not fired"
    assert agent.pending_desc is not None, "the P3a/_approve gate must arm pending_desc"
    assert vision == [], "a gated action is a real (held) outcome, NOT a vision fall-through"
    assert "approval" in out.lower()


def test_p3a_gate_destructive_executes_when_preapproved_through_stale_tier(agent, monkeypatch):
    ac = _FakeAC(available=False, stale=True)
    bridge = _FakeBridge(NODES)
    vision = _wire(agent, monkeypatch, ac, bridge,
                   plan='{"handle":"h_send","action":"press"}')

    out = agent._ui_action("Mail", "send the email", approve_risky=True)

    assert bridge.performed == [("h_send", "press", None)], "pre-approved destructive action should execute"
    assert vision == []
    assert "performed" in out


# ── 6. is_stale is backed by AXTrust.degraded (the source of the distinction) ─

def test_is_stale_true_only_for_stale_signature(monkeypatch):
    monkeypatch.setattr(ax_mod, "_AX", True)

    # Stale signature: trusted flag True but the probe is access-refused → the
    # ladder degrades stickily → is_stale True.
    stale_trust = AXTrust(is_trusted=lambda: True, probe=lambda: kAXErrorAPIDisabled,
                          sleep=lambda s: None, retries=2, retry_interval=0)
    assert stale_trust.is_usable() is False and stale_trust.degraded is True
    ac_stale = AccessibilityControl()
    ac_stale._trust = stale_trust
    assert ac_stale.available is False
    assert ac_stale.is_stale is True

    # Genuinely untrusted: flag False → unusable but NOT degraded → is_stale False.
    untrusted = AXTrust(is_trusted=lambda: False, probe=lambda: kAXErrorAPIDisabled)
    assert untrusted.is_usable() is False and untrusted.degraded is False
    ac_untrusted = AccessibilityControl()
    ac_untrusted._trust = untrusted
    assert ac_untrusted.available is False
    assert ac_untrusted.is_stale is False
