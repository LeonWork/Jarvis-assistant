import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import agents.control_agent as ca
from tools.control_verification import VerificationTracker, requires_verification


class _Block:
    def __init__(self, type, text=None, name=None, input=None, id=None):
        self.type = type
        self.text = text
        self.name = name
        self.input = input
        self.id = id


class _Resp:
    def __init__(self, content, stop_reason):
        self.content = content
        self.stop_reason = stop_reason


def test_tracker_requires_observation_after_mutation():
    tracker = VerificationTracker()
    tracker.record(step=0, tool="native_ui_action", arguments={"handle": "a", "action": "press"},
                   result='{"performed": true}')
    assert tracker.needs_verification is True

    tracker.record(step=1, tool="native_ui_snapshot", arguments={"app_name": "Notes"},
                   result="Native UI snapshot: Notes")
    assert tracker.needs_verification is False
    assert tracker.summary()["verified_cycles"] == 1


def test_read_only_shell_does_not_require_verification():
    assert requires_verification("run_shell", {"command": "ls -la"}) is False
    assert requires_verification("run_shell", {"command": "touch ~/Desktop/test"}) is True


def test_agent_refuses_premature_success_until_read_back(monkeypatch):
    responses = iter([
        _Resp([_Block("tool_use", name="open_app", input={"name": "Notes"}, id="t1")], "tool_use"),
        _Resp([_Block("text", text="Opened Notes.")], "end_turn"),
        _Resp([_Block("tool_use", name="native_ui_snapshot",
                      input={"app_name": "Notes", "max_nodes": 20}, id="t2")], "tool_use"),
        _Resp([_Block("text", text="Notes is open and ready.")], "end_turn"),
    ])
    calls = {"count": 0}

    def fake_model(**_kwargs):
        calls["count"] += 1
        return next(responses)

    agent = ca.ControlAgent(trajectory_store=False)
    monkeypatch.setattr(ca, "call_claude", fake_model)
    monkeypatch.setattr(agent, "_open_app", lambda _name: "Opened Notes.")
    monkeypatch.setattr(agent, "_native_ui_snapshot", lambda *_args, **_kwargs: "Native UI snapshot: Notes")

    result = agent.do("open Notes")

    assert result == "Notes is open and ready."
    assert calls["count"] == 4
    assert agent.last_run_receipt["verified"] is True
    assert agent.last_run_receipt["verified_cycles"] == 1


def test_failed_action_does_not_create_false_verification_debt():
    tracker = VerificationTracker()
    tracker.record(step=0, tool="native_ui_action", arguments={"handle": "missing"},
                   result="Native Mac Bridge action failed: unknown handle")
    assert tracker.needs_verification is False
    assert tracker.needs_recovery is True


def test_failed_action_cannot_be_repeated_identically():
    tracker = VerificationTracker()
    args = {"script": 'tell application "Notes" to open'}
    tracker.record(step=0, tool="run_applescript", arguments=args,
                   result="AppleScript error: application isn't running")

    reason = tracker.recovery_block_reason("run_applescript", args)
    assert reason.startswith("exact repeat")
    receipt = tracker.record_recovery_block(
        step=1, tool="run_applescript", arguments=args, reason=reason,
    )
    assert receipt.duplicate is True
    assert tracker.duplicate_blocks == 1
    assert "DIFFERENT strategy family" in tracker.recovery_reminder()


def test_failed_strategy_family_must_change_during_recovery():
    tracker = VerificationTracker()
    tracker.record(step=0, tool="run_applescript", arguments={"script": "one"},
                   result="AppleScript error: denied")

    reason = tracker.recovery_block_reason("run_jxa", {"script": "different"})
    assert "scripting" in reason
    receipt = tracker.record_recovery_block(
        step=1, tool="run_jxa", arguments={"script": "different"}, reason=reason,
    )
    assert receipt.duplicate is False
    assert tracker.family_blocks == 1


def test_failed_observation_does_not_clear_verification_debt():
    tracker = VerificationTracker()
    tracker.record(step=0, tool="open_app", arguments={"name": "Notes"}, result="Opened Notes.")
    tracker.record(step=1, tool="native_ui_snapshot", arguments={"app_name": "Notes"},
                   result="Native Mac Bridge snapshot failed: permission is not granted")
    assert tracker.needs_verification is True


def test_approval_block_is_not_treated_as_recoverable_failure():
    tracker = VerificationTracker()
    tracker.record(step=0, tool="run_shell", arguments={"command": "rm -rf ~/tmp/demo"},
                   result="BLOCKED pending your approval: destructive command", allowed=True)
    assert tracker.needs_recovery is False
    assert tracker.failure_count == 0


def test_agent_switches_strategy_after_failure(monkeypatch):
    responses = iter([
        _Resp([_Block("tool_use", name="run_applescript",
                      input={"script": 'tell application "Notes" to activate'}, id="t1")], "tool_use"),
        _Resp([_Block("text", text="I couldn't open Notes.")], "end_turn"),
        _Resp([_Block("tool_use", name="native_ui_action",
                      input={"handle": "button-1", "action": "press"}, id="t2")], "tool_use"),
        _Resp([_Block("tool_use", name="native_ui_snapshot",
                      input={"app_name": "Notes", "max_nodes": 20}, id="t3")], "tool_use"),
        _Resp([_Block("text", text="Notes is open and verified.")], "end_turn"),
    ])

    agent = ca.ControlAgent(trajectory_store=False)
    monkeypatch.setattr(ca, "call_claude", lambda **_kwargs: next(responses))
    monkeypatch.setattr(agent, "_run_applescript", lambda *_args, **_kwargs: "AppleScript error: denied")
    monkeypatch.setattr(agent, "_native_ui_action", lambda *_args, **_kwargs: '{"performed": true}')
    monkeypatch.setattr(agent, "_native_ui_snapshot", lambda *_args, **_kwargs: "Native UI snapshot: Notes")

    result = agent.do("open Notes")

    assert result == "Notes is open and verified."
    assert agent.last_run_receipt["failed_actions"] == 1
    assert agent.last_run_receipt["recovered_cycles"] == 1
    assert agent.last_run_receipt["verified"] is True


def test_recovery_budget_stops_safely(monkeypatch):
    responses = iter([
        _Resp([_Block("tool_use", name="run_applescript", input={"script": "one"}, id="t1")], "tool_use"),
        _Resp([_Block("tool_use", name="run_jxa", input={"script": "two"}, id="t2")], "tool_use"),
        _Resp([_Block("tool_use", name="run_shortcut", input={"name": "three"}, id="t3")], "tool_use"),
        _Resp([_Block("tool_use", name="open_app", input={"name": "four"}, id="t4")], "tool_use"),
    ])

    agent = ca.ControlAgent(trajectory_store=False)
    monkeypatch.setattr(ca, "call_claude", lambda **_kwargs: next(responses))
    monkeypatch.setattr(agent, "_dispatch", lambda name, *_args, **_kwargs: f"{name} failed")

    result = agent.do("perform an impossible action")

    assert "couldn't safely complete" in result
    assert agent.last_run_receipt["recovery_exhausted"] is True
    assert agent.last_run_receipt["failed_actions"] == 4
