"""The control-agent do-loop must restore named window layouts through the
single robust engine seam (MacAutomationEngine.apply_layout), NOT via a stale
hand-written AppleScript skill.

Regression for the coding-layout first-try failure: run_skill(restore_coding_layout)
executed a hardcoded AppleScript that silently skipped any closed/not-ready app
(swallowed by `try`) and reported success anyway. The fix deletes that shadow
skill and gives the do-loop an `apply_layout` verb that delegates to the engine.
"""

import os
import sys
from unittest.mock import Mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import agents.control_agent as ca


def _agent():
    return ca.ControlAgent(trajectory_store=False)


def test_apply_layout_is_a_registered_tool():
    names = {t["name"] for t in ca.TOOLS}
    assert "apply_layout" in names


def test_apply_layout_dispatches_to_engine():
    agent = _agent()
    engine = Mock()
    engine.apply_layout.return_value = "Applied layout 'coding': Safari, Visual Studio Code."
    agent._mac_automations = engine  # short-circuit the lazy builder

    result = agent._dispatch("apply_layout", {"name": "coding"})

    engine.apply_layout.assert_called_once_with("coding")
    assert result == "Applied layout 'coding': Safari, Visual Studio Code."


def test_apply_layout_needs_no_approval():
    # Benign local window move — must not be gated behind approve_risky like
    # run_shell / destructive AppleScript are.
    agent = _agent()
    engine = Mock()
    engine.apply_layout.return_value = "Applied layout 'coding'."
    agent._mac_automations = engine

    # approve_risky defaults to False; a benign layout restore must still run.
    result = agent._dispatch("apply_layout", {"name": "coding"}, approve_risky=False)
    assert "BLOCKED" not in result
    engine.apply_layout.assert_called_once()


def test_stale_restore_coding_layout_skill_is_gone():
    # The deprecated hand-written AppleScript skill must not shadow the engine.
    from tools.skill_library import SkillLibrary
    sl = SkillLibrary()
    assert sl.get_skill("restore_coding_layout") is None
