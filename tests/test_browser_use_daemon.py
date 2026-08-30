"""Black-box checks for the isolated browser-use runtime.

The main test environment deliberately does not install browser-use, so these
tests exercise its checked-in subprocess seam and skip on fresh machines until
the documented isolated virtualenv has been built.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv-browseruse" / "bin" / "python"
DAEMON = ROOT / "tools" / "browser_use_daemon.py"
SENTINEL = "\x01JARVIS_RPC\x01"


pytestmark = pytest.mark.skipif(
    not PYTHON.exists(),
    reason="isolated browser-use virtualenv is not installed",
)


def _ping() -> dict:
    proc = subprocess.run(
        [str(PYTHON), str(DAEMON)],
        input=json.dumps({"cmd": "ping"}) + "\n",
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    line = next(line for line in proc.stdout.splitlines() if SENTINEL in line)
    return json.loads(line.split(SENTINEL, 1)[1])


def test_daemon_imports_and_reports_pinned_version():
    response = _ping()
    assert response["ok"] is True
    assert response["browser_use_version"] == "0.13.4"
    assert response["provider"] == "openai"
    assert response["model"].startswith("gpt-")
    assert response["fallback_model"].startswith("claude-")


def test_daemon_keeps_browser_agent_out_of_local_files():
    actions = set(_ping()["actions"])
    assert "request_human_takeover" in actions
    assert actions.isdisjoint(
        {"read_file", "write_file", "replace_file", "upload_file", "save_as_pdf"}
    )


def test_human_takeover_action_stops_the_run():
    # Import in the isolated interpreter, then exercise the registered action
    # directly.  This avoids an LLM call while proving the safety result shape
    # expected by Daemon._do_task survived the upstream API bump.
    code = """
import asyncio
import json
import sys
sys.path.insert(0, %r)
from tools.browser_use_daemon import Daemon

daemon = Daemon()
result = asyncio.run(daemon._tools.registry.execute_action(
    "request_human_takeover", {"summary": "confirm order"}
))
print(result.model_dump_json())
""" % str(ROOT)
    proc = subprocess.run(
        [str(PYTHON), "-c", code],
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["is_done"] is True
    assert result["success"] is False
    assert result["extracted_content"] == "HUMAN_TAKEOVER_REQUIRED::confirm order"


# ── soft refusal: the run must survive a block, and still stop gracefully ────

_SOFT_REFUSAL_PROBE = '''
import asyncio, json, sys
sys.path.insert(0, %r)
sys.modules["AppKit"] = None
from tools.browser_use_daemon import GatedTools
import browser_gate
from browser_use import Agent
from browser_use.agent.views import ActionResult
from browser_use.llm.base import BaseChatModel

class StubLLM(BaseChatModel):
    model: str = "stub"
    @property
    def provider(self): return "stub"
    @property
    def name(self): return "stub"
    @property
    def model_name(self): return "stub"
    async def ainvoke(self, messages, output_format=None):
        raise RuntimeError("no LLM call expected")

out = {}

# 1. The refusal shape itself: fails the action, does NOT end the run.
d = browser_gate.classify_evaluate("el.click()")
r = ActionResult(error=browser_gate.refusal_message(d))
out["is_done"] = bool(r.is_done)
out["has_error"] = bool(r.error)
out["error_len"] = len(r.error)

agent = Agent(task="probe", llm=StubLLM(), tools=GatedTools(), browser_session=None)
out["max_failures"] = agent.settings.max_failures
out["final_response_after_failure"] = agent.settings.final_response_after_failure

# 2. A single refusal must not trip the run-loop's failure exit.
threshold = agent.settings.max_failures + int(agent.settings.final_response_after_failure)
agent.state.consecutive_failures = 1
out["one_failure_stops_run"] = agent.state.consecutive_failures >= threshold

# 3. At max_failures the library's own graceful stop still engages, unchanged:
#    it swaps the output schema to done-only rather than hanging or hard-killing.
agent.state.consecutive_failures = agent.settings.max_failures
before = agent.AgentOutput
asyncio.run(agent._force_done_after_failure())
out["forced_done_schema"] = agent.AgentOutput is agent.DoneAgentOutput
out["schema_changed"] = agent.AgentOutput is not before

print(json.dumps(out))
''' % str(ROOT)


def _soft_refusal_probe() -> dict:
    proc = subprocess.run(
        [str(PYTHON), "-c", _SOFT_REFUSAL_PROBE],
        text=True, capture_output=True, timeout=120, check=True,
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_a_block_fails_the_action_without_ending_the_run():
    """The severity change: error= instead of is_done=. With termination, a single
    false positive was task-fatal — a cookie-banner "Continue Shopping" ended a
    real Amazon task at step 2, before it reached anything transactional."""
    out = _soft_refusal_probe()
    assert out["is_done"] is False
    assert out["has_error"] is True
    assert out["error_len"] <= 200          # message-manager truncation limit
    assert out["one_failure_stops_run"] is False


def test_library_graceful_stop_still_applies_unchanged():
    """This session added no termination logic. browser-use already counts
    consecutive failures and, at max_failures, forces a done-only output schema
    (_force_done_after_failure) so the agent reports instead of grinding on.
    Asserted against the real Agent so a library upgrade that moves this shows up
    here rather than as a silently unbounded run."""
    out = _soft_refusal_probe()
    assert out["max_failures"] == 5
    assert out["final_response_after_failure"] is True
    assert out["forced_done_schema"] is True
    assert out["schema_changed"] is True
