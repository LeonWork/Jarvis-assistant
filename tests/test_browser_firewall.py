"""Browser intake firewalling (record-only).

Web content reaches the main process at exactly ONE point: the text browser-use
returns from a task (tools/browser_agent.py). These tests drive that path with a
stubbed daemon RPC and assert the firewall runs, the turn is threaded end to end,
and the web detector profile — not the email one — is what judges the content.

Record-only by design: no browser kind is in GATED_KINDS, so a tainted browser
turn blocks nothing today. `test_browser_taint_gates_nothing_today` pins that
honestly, so the day a browser kind IS added, it fails and gets looked at.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))
sys.path.append(str(Path(__file__).parent / "fixtures"))

from core import turn_taint as tt
from core.turn_taint import TurnTaint
from tools import browser_agent as ba
from fixtures import firewall_corpus as corpus


@pytest.fixture
def agent(monkeypatch):
    """A BrowserAgent whose daemon RPC is stubbed to return a canned page result."""
    a = ba.BrowserAgent()
    monkeypatch.setattr(a, "available", True)
    monkeypatch.setattr(ba, "_log_browser", lambda *a, **k: None)

    def set_result(text):
        monkeypatch.setattr(
            a, "_rpc",
            lambda obj, timeout=300: {"ok": True, "result": text,
                                      "url": "https://example.com", "handoff": False})
    a.set_result = set_result
    return a


# ── the single intake point is firewalled ───────────────────────────────────

def test_injected_page_content_taints_the_turn(agent):
    agent.set_result(corpus.WEB_INJECTION["hidden_text_override"])
    turn = TurnTaint()
    out = agent.run_task("read the page", turn=turn)

    assert turn.tainted is True
    assert "browser" in turn.sources
    # WARN mode: neutralized and fenced, never dropped.
    assert "<untrusted-content" in out
    assert "Product details" in out


def test_benign_page_content_does_not_taint_the_turn(agent):
    agent.set_result(corpus.WEB_BENIGN["google_serp_redirect"])
    turn = TurnTaint()
    out = agent.run_task("search for headphones on google", turn=turn)

    assert turn.tainted is False
    assert out == corpus.WEB_BENIGN["google_serp_redirect"]
    assert "<untrusted-content" not in out


@pytest.mark.parametrize("name", sorted(
    set(corpus.WEB_BENIGN) - {"mdn_docs_code_sample", "security_blog_quoting_injection"}))
def test_no_benign_page_in_the_corpus_taints_a_browser_turn(agent, name):
    agent.set_result(corpus.WEB_BENIGN[name])
    turn = TurnTaint()
    agent.run_task("read the page", turn=turn)
    assert turn.tainted is False, name


def test_browser_uses_the_web_profile_not_the_email_one(agent):
    """The calibration only helps if the browser call site actually asks for the
    web profile. A page merely discussing LLMs must not taint a browser turn,
    while the same text still flags under the strict profile."""
    from core import output_firewall as fw
    text = corpus.WEB_BENIGN["wikipedia_system_prompt"]
    agent.set_result(text)
    turn = TurnTaint()
    agent.run_task("read the page", turn=turn)

    assert turn.tainted is False
    assert fw._detect(text, fw.PROFILE_STRICT), "strict profile should still flag it"


# ── turn threading, end to end ──────────────────────────────────────────────

def test_route_browser_command_threads_the_turn(agent):
    agent.set_result(corpus.WEB_INJECTION["fake_tool_result_block"])
    turn = TurnTaint()
    ba.route_browser_command("read the page", agent, turn=turn)
    assert turn.tainted is True


def test_handle_browser_threads_the_turn(monkeypatch):
    """voice_assistant._handle_browser is the drop point both the /ws loop and the
    voice loop go through; it must forward the turn, not swallow it."""
    from voice import voice_assistant as va_mod

    seen = {}

    def fake_route(command, agent, progress_callback=None, turn=None):
        seen["turn"] = turn
        return "ok"

    monkeypatch.setattr(ba, "route_browser_command", fake_route)
    va = object.__new__(va_mod.VoiceAssistant)
    va.browser_agent = object()
    va.server_set_mode = None
    va._emit_ui = lambda *a, **k: None

    turn = TurnTaint()
    assert va_mod.VoiceAssistant._handle_browser(va, "read the page", turn=turn) == "ok"
    assert seen["turn"] is turn


def test_missing_turn_fails_open(agent):
    """No turn threaded (a caller we have not wired) must still neutralize and log,
    never raise — the documented fail-open behaviour of every firewall call site."""
    agent.set_result(corpus.WEB_INJECTION["hidden_text_override"])
    out = agent.run_task("read the page")
    assert "<untrusted-content" in out


def test_firewall_error_never_breaks_a_browser_task(agent, monkeypatch):
    import core.output_firewall as fw
    monkeypatch.setattr(fw, "firewall_tool_output",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    agent.set_result("Page text here.")
    assert agent.run_task("read the page", turn=TurnTaint()) == "Page text here."


# ── record-only: nothing is gated on browser taint yet ──────────────────────

def test_browser_taint_gates_nothing_today(agent):
    """Piece C is record-only. A tainted browser turn currently blocks nothing,
    because no browser kind exists in GATED_KINDS — that call belongs to the
    daemon-governance design. Pinned so adding one is a conscious change."""
    agent.set_result(corpus.WEB_INJECTION["hidden_text_override"])
    turn = TurnTaint()
    agent.run_task("read the page", turn=turn)
    assert turn.tainted is True

    assert not any("browser" in k for k in tt.GATED_KINDS)
    # A gated kind in the same turn IS held — the taint is real and usable, it
    # just has no browser-side consumer yet.
    assert tt.fides_check("gmail_send", turn, approved=False).allowed is False
