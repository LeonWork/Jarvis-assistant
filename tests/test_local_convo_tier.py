"""Local CONVERSATIONAL tier — routing, tool policy, streaming, message shape.

The convo tier's whole risk is that it is NOT the fast tier: it accepts tools
(the fast tier refuses them), accepts streaming (the fast tier refuses it), and
has its own timeout. These tests pin those differences so a future edit can't
quietly collapse the two.

Offline: the HTTP call is stubbed throughout.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from core import api_client


@pytest.fixture
def convo_on(monkeypatch):
    monkeypatch.setattr(api_client, "USE_LOCAL_CONVO_TIER", True)
    monkeypatch.setattr(api_client, "USE_LOCAL_FAST_TIER", False)
    monkeypatch.setattr(api_client, "MODEL_SIMPLE", "claude-sonnet-5")
    monkeypatch.setattr(api_client, "MODEL_COMPLEX", "claude-opus-4-8")
    monkeypatch.setattr(api_client, "BRAIN_MODEL_SIMPLE", "claude-sonnet-5")
    monkeypatch.setattr(api_client, "BRAIN_MODEL_COMPLEX", "claude-opus-4-8")
    monkeypatch.setattr(api_client, "MODEL_FAST", "claude-haiku-4-5-20251001")
    monkeypatch.setattr(api_client, "MODEL_LOCAL_CONVO", "gemma4:12b")


def _post(payload, captured=None):
    def fake_post(url, json=None, timeout=None, stream=False):
        if captured is not None:
            captured.update({"url": url, "json": json, "timeout": timeout})
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: payload, close=lambda: None)
    return fake_post


_TEXT = {"choices": [{"message": {"content": "Paris."}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 40, "completion_tokens": 3}}
_TOOLCALL = {"choices": [{"message": {"content": "", "tool_calls": [
    {"id": "call_1", "function": {"name": "search_web",
                                  "arguments": '{"query": "NVDA stock price"}'}}]},
    "finish_reason": "tool_calls"}],
    "usage": {"prompt_tokens": 50, "completion_tokens": 12}}

SEARCH_TOOL = {"name": "search_web", "description": "Search the web.",
               "input_schema": {"type": "object",
                                "properties": {"query": {"type": "string"}},
                                "required": ["query"]}}


# ── the two tiers must stay separate ─────────────────────────

def test_convo_tier_defaults_off(monkeypatch):
    import importlib
    monkeypatch.delenv("JARVIS_USE_LOCAL_CONVO_TIER", raising=False)
    import config.config as cfg
    importlib.reload(cfg)
    try:
        assert cfg.USE_LOCAL_CONVO_TIER is False
    finally:
        monkeypatch.undo()
        importlib.reload(cfg)


def test_convo_switch_does_not_touch_fast_tier(convo_on, monkeypatch):
    """The fast tier stays on Claude when only the CONVO switch is on."""
    claude = []
    monkeypatch.setattr(api_client, "call_claude", lambda **kw: claude.append(kw))
    api_client.call_model(messages=[{"role": "user", "content": "hi"}],
                          system="s", model=api_client.MODEL_FAST)
    assert len(claude) == 1


def test_fast_switch_does_not_serve_convo_tier(monkeypatch):
    """And the reverse: the fast switch alone must not divert conversation."""
    monkeypatch.setattr(api_client, "USE_LOCAL_FAST_TIER", True)
    monkeypatch.setattr(api_client, "USE_LOCAL_CONVO_TIER", False)
    claude = []
    monkeypatch.setattr(api_client, "call_claude", lambda **kw: claude.append(kw))
    api_client.call_model(messages=[{"role": "user", "content": "hi"}],
                          system="s", model=api_client.MODEL_SIMPLE)
    assert len(claude) == 1


@pytest.mark.parametrize("tier", ["claude-sonnet-5", "claude-opus-4-8"])
def test_convo_tiers_divert_to_local(convo_on, monkeypatch, tier):
    seen = {}
    monkeypatch.setattr(api_client, "call_local",
                        lambda **kw: seen.update(kw) or "local")
    out = api_client.call_model(messages=[{"role": "user", "content": "hi"}],
                                system="s", model=tier)
    assert out == "local"
    assert seen["model"] == "gemma4:12b"
    assert seen["timeout"] == api_client.LOCAL_CONVO_TIMEOUT


def test_convo_uses_its_own_timeout_not_the_default(convo_on):
    assert api_client.LOCAL_CONVO_TIMEOUT > api_client._DEFAULT_TIMEOUT, (
        "a 1024-token local reply is ~105s at measured throughput; the 60s "
        "default would abort it mid-sentence")


# ── inverted tool policy ─────────────────────────────────────

def test_convo_tier_forwards_tools(convo_on, monkeypatch):
    """Tools MUST reach the local model here — without search it invents data."""
    seen = {}
    monkeypatch.setattr(api_client, "call_local", lambda **kw: seen.update(kw))
    api_client.call_model(messages=[{"role": "user", "content": "nvda?"}],
                          system="s", model=api_client.MODEL_SIMPLE,
                          tools=[SEARCH_TOOL])
    assert seen["tools"] == [SEARCH_TOOL]


def test_tool_schema_converted_to_openai_shape(convo_on, monkeypatch):
    captured = {}
    monkeypatch.setattr(api_client.requests, "post", _post(_TEXT, captured))
    api_client.call_local(messages=[{"role": "user", "content": "hi"}],
                          system="s", tools=[SEARCH_TOOL])
    fn = captured["json"]["tools"][0]
    assert fn["type"] == "function"
    assert fn["function"]["name"] == "search_web"
    assert fn["function"]["parameters"]["required"] == ["query"]


def test_tool_call_becomes_anthropic_tool_use_block(convo_on, monkeypatch):
    """jarvis.py branches on stop_reason and reads .id/.name/.input."""
    monkeypatch.setattr(api_client.requests, "post", _post(_TOOLCALL))
    resp = api_client.call_local(messages=[{"role": "user", "content": "nvda?"}],
                                 system="s", tools=[SEARCH_TOOL])
    assert resp.stop_reason == "tool_use"
    block = next(b for b in resp.content if b.type == "tool_use")
    assert block.name == "search_web"
    assert block.input == {"query": "NVDA stock price"}
    assert block.id == "call_1"


def test_tool_call_with_empty_content_is_not_treated_as_the_reasoning_trap(
        convo_on, monkeypatch):
    """A tool call legitimately has empty content — it must not raise."""
    monkeypatch.setattr(api_client.requests, "post", _post(_TOOLCALL))
    resp = api_client.call_local(messages=[{"role": "user", "content": "nvda?"}],
                                 system="s", tools=[SEARCH_TOOL])
    assert resp.stop_reason == "tool_use"  # did not raise


def test_empty_content_without_tool_calls_still_raises(convo_on, monkeypatch):
    trapped = {"choices": [{"message": {"content": ""}, "finish_reason": "length"}],
               "usage": {}}
    monkeypatch.setattr(api_client.requests, "post", _post(trapped))
    with pytest.raises(ValueError, match="no content"):
        api_client.call_local(messages=[{"role": "user", "content": "hi"}], system="s")


# ── the search round-trip must carry results ─────────────────

def test_tool_result_content_survives_conversion(convo_on):
    """The old flattener dropped tool_result blocks — the model would then answer
    a live-data question having never seen the search output."""
    msgs = [
        {"role": "user", "content": "nvda?"},
        {"role": "assistant", "content": [
            SimpleNamespace(type="tool_use", id="t1", name="search_web",
                            input={"query": "NVDA"})]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1",
             "content": "NVDA is $178.22 as of today."}]},
    ]
    out = api_client._to_openai_messages(msgs, "sys")
    blob = json.dumps(out)
    assert "178.22" in blob, "search results were dropped in conversion"
    assert out[0]["role"] == "system"
    assert all(isinstance(m["content"], str) for m in out)


def test_tool_result_carries_the_anti_fabrication_instruction():
    """Measured: without this, gemma4 answered a "no data" search with an invented
    share price in 1 of 3 runs (and did so on a live turn)."""
    msgs = [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1",
         "content": "I do not have access to real-time financial data."}]}]
    rendered = api_client._to_openai_messages(msgs, "")[-1]["content"]
    assert "Answer ONLY from the tool result" in rendered
    assert "never supply a figure from memory" in rendered.lower()


# ── streaming ────────────────────────────────────────────────

def _sse(chunks, usage=None):
    lines = []
    for c in chunks:
        lines.append(f'data: {json.dumps({"choices":[{"delta":{"content":c}}]})}'.encode())
    if usage:
        lines.append(f'data: {json.dumps({"choices":[],"usage":usage})}'.encode())
    lines.append(b"data: [DONE]")
    return lines


def test_stream_yields_text_chunks_and_matches_sdk_shape(convo_on, monkeypatch):
    """The voice path does `with call_brain(...) as s: speak(s.text_stream)`."""
    resp = SimpleNamespace(raise_for_status=lambda: None, close=lambda: None,
                           iter_lines=lambda: iter(_sse(["Hel", "lo ", "Leon"])))
    monkeypatch.setattr(api_client.requests, "post",
                        lambda *a, **kw: resp)
    with api_client.call_local_stream(messages=[{"role": "user", "content": "hi"}],
                                      system="s") as stream:
        got = list(stream.text_stream)
    assert got == ["Hel", "lo ", "Leon"]
    assert stream.text == "Hello Leon"
    assert stream.model == "gemma4:12b"


def test_streaming_convo_call_routes_to_local_stream(convo_on, monkeypatch):
    seen = {}
    monkeypatch.setattr(api_client, "call_local_stream",
                        lambda **kw: seen.update(kw) or "stream")
    out = api_client.call_model(messages=[{"role": "user", "content": "hi"}],
                                system="s", model=api_client.MODEL_SIMPLE,
                                stream=True)
    assert out == "stream"
    assert seen["timeout"] == api_client.LOCAL_CONVO_TIMEOUT


def test_stream_accounts_usage_at_zero_cost(convo_on, monkeypatch):
    resp = SimpleNamespace(raise_for_status=lambda: None, close=lambda: None,
                           iter_lines=lambda: iter(_sse(
                               ["hi"], {"prompt_tokens": 30, "completion_tokens": 2})))
    monkeypatch.setattr(api_client.requests, "post", lambda *a, **kw: resp)
    api_client.reset_token_stats()
    with api_client.call_local_stream(messages=[{"role": "user", "content": "hi"}],
                                      system="s") as stream:
        list(stream.text_stream)
    stats = api_client.get_token_stats()
    assert stats["cost"] == 0.0
    assert stats["output"] == 2
