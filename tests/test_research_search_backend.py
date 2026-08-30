"""Research search backend — the ddgs swap that removes the Anthropic dependency.

The point of these tests is that a live-data question must reach the web WITHOUT
Anthropic credits, and that when it can't, the tool result says so plainly
instead of degrading into something a model could mistake for an answer. The
second half is the load-bearing one: the local convo tier only declines honestly
because the tool result contains no answer to latch onto.

Offline: the ddgs client is stubbed throughout.
"""

import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from tools import research as R


class _FakeDDGS:
    """Stand-in for ddgs.DDGS. `behaviour` is a list, an exception, or None."""

    behaviour = None
    seen: dict = {}

    def __init__(self, timeout=None):
        type(self).seen = {"timeout": timeout}

    def text(self, query, max_results=None):
        type(self).seen.update({"query": query, "max_results": max_results})
        if isinstance(type(self).behaviour, Exception):
            raise type(self).behaviour
        return type(self).behaviour


@pytest.fixture
def ddgs(monkeypatch):
    """Install the fake ddgs module and force the ddgs backend."""
    import types
    mod = types.ModuleType("ddgs")
    mod.DDGS = _FakeDDGS
    monkeypatch.setitem(sys.modules, "ddgs", mod)
    monkeypatch.setattr(R, "SEARCH_BACKEND", "ddgs")
    monkeypatch.setattr(R, "SEARCH_MAX_RESULTS", 5)
    monkeypatch.setattr(R, "SEARCH_TIMEOUT", 10.0)
    _FakeDDGS.behaviour = None
    _FakeDDGS.seen = {}
    return _FakeDDGS


@pytest.fixture
def rsrch(monkeypatch):
    """A JarvisResearch with the SQLite cache stubbed out (no DB in unit tests)."""
    r = R.JarvisResearch.__new__(R.JarvisResearch)
    r.user_name = "Leon"
    r.location = "Calgary, Alberta, Canada"
    r.currency = "CAD"

    class _NoCache:
        stored = []

        def get(self, q):
            return None

        def set(self, q, result, cache_type="general"):
            type(self).stored.append((q, result, cache_type))

    _NoCache.stored = []
    r.cache = _NoCache()
    monkeypatch.setattr(R, "log_task", lambda *a, **k: None)
    return r


# ── the Anthropic dependency is actually gone ────────────────

def test_search_does_not_touch_claude(ddgs, rsrch, monkeypatch):
    """The whole point: a search at $0 credits must not call Anthropic at all."""
    def _boom(*a, **k):
        raise AssertionError("Anthropic was called on the default search path")

    monkeypatch.setattr(R, "call_web_search", _boom)
    monkeypatch.setattr(R, "call_model", _boom)
    ddgs.behaviour = [{"title": "T", "body": "B", "href": "https://x.test"}]

    out = rsrch.search("NVDA stock price")

    assert "B" in out


def test_results_are_rendered_with_snippet_and_source(ddgs, rsrch):
    ddgs.behaviour = [
        {"title": "NVDA Quote", "body": "shares are valued at $224.75",
         "href": "https://robinhood.test/nvda"},
        {"title": "CNBC", "body": "real-time quotes", "href": "https://cnbc.test"},
    ]

    out = rsrch.search("NVDA stock price")

    # The snippet carries the number the model has to read off.
    assert "$224.75" in out
    assert "https://robinhood.test/nvda" in out
    assert "1." in out and "2." in out


def test_config_knobs_are_passed_through(ddgs, rsrch, monkeypatch):
    monkeypatch.setattr(R, "SEARCH_MAX_RESULTS", 3)
    monkeypatch.setattr(R, "SEARCH_TIMEOUT", 4.5)
    ddgs.behaviour = [{"title": "T", "body": "B", "href": "h"}]

    rsrch.search("anything")

    assert ddgs.seen["max_results"] == 3
    assert ddgs.seen["timeout"] == 4.5


# ── honest decline: no answer for a model to latch onto ──────

def test_backend_failure_says_unavailable_and_carries_no_answer(ddgs, rsrch, monkeypatch):
    """A rate limit must NOT fall back to a model answering from training data."""
    def _boom(*a, **k):
        raise AssertionError("failure fell back to an Anthropic call")

    monkeypatch.setattr(R, "call_web_search", _boom)
    monkeypatch.setattr(R, "call_model", _boom)
    ddgs.behaviour = RuntimeError("ratelimit")

    out = rsrch.search("NVDA stock price")

    assert out.startswith(R.SEARCH_FAILED)
    assert "RuntimeError" in out


def test_empty_results_report_emptiness(ddgs, rsrch):
    ddgs.behaviour = []

    out = rsrch.search("query with no hits")

    assert out.startswith(R.SEARCH_EMPTY)


def test_missing_package_degrades_honestly(rsrch, monkeypatch):
    """No ddgs installed is a search outage, not a reason to guess."""
    monkeypatch.setattr(R, "SEARCH_BACKEND", "ddgs")
    monkeypatch.setitem(sys.modules, "ddgs", None)  # import ddgs -> ImportError

    out = rsrch.search("NVDA stock price")

    assert out.startswith(R.SEARCH_FAILED)


# ── non-answers must never be cached ─────────────────────────

@pytest.mark.parametrize("behaviour", [RuntimeError("ratelimit"), []])
def test_non_answers_are_not_cached(ddgs, rsrch, behaviour):
    """Caching a blip would turn one failed search into 12 hours of dead ones."""
    ddgs.behaviour = behaviour

    rsrch.search("NVDA stock price")

    assert type(rsrch.cache).stored == []


def test_real_results_are_cached(ddgs, rsrch):
    ddgs.behaviour = [{"title": "T", "body": "B", "href": "h"}]

    rsrch.search("NVDA stock price", cache_type="product")

    assert len(type(rsrch.cache).stored) == 1
    assert type(rsrch.cache).stored[0][2] == "product"


# ── the kill-switch still reaches the old backend ────────────

def test_claude_backend_still_selectable(rsrch, monkeypatch):
    monkeypatch.setattr(R, "SEARCH_BACKEND", "claude")
    called = {}

    class _Block:
        text = "Claude's answer."

    def _fake_web_search(**kw):
        called["hit"] = True
        return type("Resp", (), {"content": [_Block()]})()

    monkeypatch.setattr(R, "call_web_search", _fake_web_search)

    out = rsrch.search("NVDA stock price")

    assert called.get("hit") is True
    assert "Claude's answer." in out
