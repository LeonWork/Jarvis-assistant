"""P4 — ui_action tier telemetry.

Two concerns:
  1. The router tags each call with the tier that actually resolved it
     (ax / bridge_stale / vision), plus gated + vision_reason, and emits exactly
     one fire-and-forget event per call.
  2. The emitter itself is a true no-op when the kill-switch is off (never touches
     the langfuse client) and never raises even if the client misbehaves — so
     telemetry can neither slow nor break the targeting path.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).parent.parent))

import agents.control_agent as ca
from core import langfuse_tracing


# ── fakes (mirror the bridge-tier tests) ────────────────────────────────────

NODES = [
    {"handle": "h_compose", "role": "AXButton", "title": "Compose", "actions": ["AXPress"]},
    {"handle": "h_send", "role": "AXButton", "title": "Send", "actions": ["AXPress"]},
]


def _resp(json_str):
    return SimpleNamespace(content=[SimpleNamespace(text=json_str)])


class _FakeAC:
    def __init__(self, *, available, stale=False, perform_result="AX-DID-IT", pending=None):
        self.available = available
        self.is_stale = stale
        self.progress_callback = None
        self._pending = pending
        self._perform_result = perform_result
        self._arm_pending_on = None

    def perform_action(self, app, instruction, approved=False):
        if self._arm_pending_on and self._arm_pending_on in instruction and not approved:
            self._pending = {"app": app}
            return "That would 'Send' in Mail, which changes something. Say 'confirm'."
        return self._perform_result


class _FakeBridge:
    def __init__(self, nodes, *, snapshot_raises=False):
        self._nodes = nodes
        self._snapshot_raises = snapshot_raises

    def snapshot(self, app=None, max_nodes=500):
        if self._snapshot_raises:
            from tools.mac_bridge_client import MacBridgeError
            raise MacBridgeError("down")
        return {"app": app or "App", "pid": 1, "nodes": self._nodes, "truncated": False}

    def perform(self, handle, action, value=None):
        return {"performed": True, "handle": handle, "action": action}


@pytest.fixture
def agent():
    return ca.ControlAgent(trajectory_store=False)


@pytest.fixture
def captured(monkeypatch):
    """Capture every record_ui_action call the router makes."""
    events = []
    monkeypatch.setattr(ca.langfuse_tracing, "record_ui_action",
                        lambda **kw: events.append(kw))
    return events


def _wire(agent, monkeypatch, ac, bridge=None, *, plan=None, vision="VISION"):
    monkeypatch.setattr(agent, "_ensure_accessibility", lambda: ac)
    if bridge is not None:
        agent.bridge = bridge
    monkeypatch.setattr(agent, "_vision_task", lambda task: vision)
    if plan is not None:
        monkeypatch.setattr(ca, "call_model", lambda **k: _resp(plan))


# ── 1. tier tagging ─────────────────────────────────────────────────────────

def test_ax_tier_tagged(agent, monkeypatch, captured):
    _wire(agent, monkeypatch, _FakeAC(available=True))
    agent._ui_action("Mail", "open composer")
    assert len(captured) == 1
    ev = captured[0]
    assert ev["tier"] == "ax" and ev["gated"] is False
    assert ev["success"] is True
    assert ev["latency_s"] is not None and ev["latency_s"] >= 0


def test_ax_tier_gated_flag(agent, monkeypatch, captured):
    ac = _FakeAC(available=True)
    ac._arm_pending_on = "send"
    _wire(agent, monkeypatch, ac)
    agent._ui_action("Mail", "click send", approve_risky=False)
    assert captured[0]["tier"] == "ax"
    assert captured[0]["gated"] is True
    # a gated call leaves success unset (approval-pending is neither pass nor fail)
    assert captured[0]["success"] is None


def test_bridge_stale_tier_tagged(agent, monkeypatch, captured):
    _wire(agent, monkeypatch, _FakeAC(available=False, stale=True), _FakeBridge(NODES),
          plan='{"handle":"h_compose","action":"press"}')
    agent._ui_action("Mail", "start a message")
    assert len(captured) == 1
    assert captured[0]["tier"] == "bridge_stale"


def test_vision_tier_untrusted_reason(agent, monkeypatch, captured):
    _wire(agent, monkeypatch, _FakeAC(available=False, stale=False), _FakeBridge(NODES))
    agent._ui_action("Mail", "click send")
    assert captured[0]["tier"] == "vision"
    assert captured[0]["vision_reason"] == "untrusted"


def test_vision_tier_stale_bridge_unavailable_reason(agent, monkeypatch, captured):
    _wire(agent, monkeypatch, _FakeAC(available=False, stale=True),
          _FakeBridge(NODES, snapshot_raises=True),
          plan='{"handle":"h_compose","action":"press"}')
    agent._ui_action("Mail", "start a message")
    assert captured[0]["tier"] == "vision"
    assert captured[0]["vision_reason"] == "stale_bridge_unavailable"


def test_exactly_one_event_per_call(agent, monkeypatch, captured):
    _wire(agent, monkeypatch, _FakeAC(available=True))
    agent._ui_action("Mail", "a")
    agent._ui_action("Mail", "b")
    assert len(captured) == 2


# ── 2. emitter is a real no-op when off, and never raises ────────────────────

def test_record_ui_action_noop_when_disabled(monkeypatch):
    monkeypatch.setattr(langfuse_tracing, "enabled", lambda: False)
    # If disabled, the client must NEVER be built.
    monkeypatch.setattr(langfuse_tracing, "_get_client",
                        lambda: (_ for _ in ()).throw(AssertionError("client built while disabled")))
    # Must return cleanly with no exception and no client access.
    langfuse_tracing.record_ui_action(app="Mail", instruction="x", tier="ax")


def test_record_ui_action_swallows_client_errors(monkeypatch):
    monkeypatch.setattr(langfuse_tracing, "enabled", lambda: True)

    class _BadClient:
        def start_observation(self, **kw):
            raise RuntimeError("langfuse exploded")

    monkeypatch.setattr(langfuse_tracing, "_get_client", lambda: _BadClient())
    # Must not propagate — telemetry can never break the targeting path.
    langfuse_tracing.record_ui_action(app="Mail", instruction="x", tier="ax",
                                      latency_s=0.01, success=True)


def test_summary_returns_error_dict_when_disabled(monkeypatch):
    monkeypatch.setattr(langfuse_tracing, "enabled", lambda: False)
    out = langfuse_tracing.summarize_ui_action_tiers(days=7)
    assert "error" in out
