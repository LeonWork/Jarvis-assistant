import os
import sys
from unittest.mock import Mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import voice.voice_assistant as voice_module
from voice.voice_assistant import VoiceAssistant


def _voice_with_agent(agent):
    va = VoiceAssistant.__new__(VoiceAssistant)
    va.control_agent = agent
    va._emit_ui = Mock()
    va._stage_pending_action = Mock(return_value=True)
    return va


def test_unmatched_control_goal_returns_agent_result():
    agent = Mock()
    agent.pending_desc = None
    agent.do.return_value = "Opened Notes and created the draft."
    va = _voice_with_agent(agent)

    result = va._run_control_goal("open Notes and draft my packing list")

    assert result == "Opened Notes and created the draft."
    agent.do.assert_called_once_with(
        "open Notes and draft my packing list",
        progress_callback=va._control_progress,
        approve_risky=False,
    )
    va._stage_pending_action.assert_not_called()


def test_risky_control_goal_is_persisted_for_strict_confirmation():
    agent = Mock()
    agent.pending_desc = "Delete the selected files"
    agent.do.return_value = "BLOCKED pending approval"
    va = _voice_with_agent(agent)

    result = va._run_control_goal("delete the selected files")

    va._stage_pending_action.assert_called_once_with({
        "kind": "control_agent",
        "goal": "delete the selected files",
        "description": "Delete the selected files",
    })
    assert "Say 'confirm'" in result


def test_confirmed_control_goal_reruns_with_approval():
    agent = Mock()
    agent.do.return_value = "Deleted the selected files."
    va = _voice_with_agent(agent)

    result = va._exec_control_agent({"goal": "delete the selected files"})

    assert result == "Deleted the selected files."
    agent.do.assert_called_once_with(
        "delete the selected files",
        progress_callback=va._control_progress,
        approve_risky=True,
    )


def test_dispatch_uses_control_agent_after_specific_handlers_miss(monkeypatch):
    va = VoiceAssistant.__new__(VoiceAssistant)
    va.spotify = None
    va.gmail = None
    va.calendar = None
    va.research = None
    va.mac_controller = None
    va.mac = Mock()
    va._handle_imessage = Mock(return_value=None)
    va._run_control_goal = Mock(return_value="Handled by the general planner.")
    monkeypatch.setattr(voice_module, "route_mac_command", lambda *_: None)

    result = va._dispatch_action("arrange these windows for writing", "unknown")

    assert result == "Handled by the general planner."
    va._run_control_goal.assert_called_once_with("arrange these windows for writing")


# ── STT punctuation robustness (regression: "apply layout coding." from Flux) ──

def _voice_with_mac(mac):
    va = VoiceAssistant.__new__(VoiceAssistant)
    va.mac_automations = mac
    va.screen_watcher = None
    return va


def test_apply_layout_tolerates_trailing_stt_period():
    """Deepgram Flux appends a sentence period ('apply layout coding.'); the
    name-extraction must still pull 'coding' rather than asking 'Which layout?'."""
    mac = Mock()
    mac.apply_layout.return_value = "Applied layout 'coding' — restored 2 windows."
    va = _voice_with_mac(mac)

    result = va._handle_mac_automation("apply layout coding.")

    mac.apply_layout.assert_called_with("coding")
    assert "Which layout" not in result


def test_apply_layout_tolerates_doubled_stt_transcript():
    """Flux interim accumulation can double the utterance; the last clause must
    still resolve the layout name (exact transcript from jarvis.log)."""
    mac = Mock()
    mac.apply_layout.return_value = "Applied layout 'coding' — restored 2 windows."
    va = _voice_with_mac(mac)

    result = va._handle_mac_automation("Apply layout coding. Apply layout coding.")

    mac.apply_layout.assert_called_with("coding")
    assert "Which layout" not in result


def test_save_layout_name_tolerates_trailing_period():
    """The sibling save path shares the same end-anchored fragility."""
    mac = Mock()
    mac.save_layout.return_value = "Layout 'coding' saved with 2 windows."
    va = _voice_with_mac(mac)

    va._handle_mac_automation("save this as my coding layout.")

    assert mac.save_layout.call_args.args[0] == "coding"
