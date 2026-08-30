"""Local (Ollama) fast-tier backend — routing, shape, pricing, and fail-closed.

The value of this feature is entirely in WHICH calls it catches: the fast tier
and nothing else. So most of these tests are about what does NOT divert
(complex, simple, streaming, tool-carrying) rather than what does.

Everything here is offline — the local HTTP call is stubbed. Nothing contacts
Ollama or Anthropic.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from core import api_client


@pytest.fixture
def local_on(monkeypatch):
    """Opt into the local fast tier, as JARVIS_USE_LOCAL_FAST_TIER=1 would.

    The CONVO switch is pinned OFF here on purpose. These tests assert what the
    FAST switch does; without pinning, the operator's live .env leaks in (most
    repo modules load_dotenv at import) and a machine with the conversational
    tier enabled would legitimately divert simple/complex, turning a correct
    system into a red test.
    """
    monkeypatch.setattr(api_client, "USE_LOCAL_CONVO_TIER", False)
    monkeypatch.setattr(api_client, "USE_LOCAL_FAST_TIER", True)
    monkeypatch.setattr(api_client, "MODEL_FAST", "claude-haiku-4-5-20251001")
    monkeypatch.setattr(api_client, "MODEL_LOCAL", "gemma4:12b")


@pytest.fixture
def spy_backends(monkeypatch):
    """Record which backend a call lands on, without calling either for real."""
    calls = {"claude": [], "local": []}

    def fake_claude(**kwargs):
        calls["claude"].append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="claude")])

    def fake_local(**kwargs):
        calls["local"].append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="local")])

    monkeypatch.setattr(api_client, "call_claude", fake_claude)
    monkeypatch.setattr(api_client, "call_local", fake_local)
    return calls


def _post_returning(payload, status_ok=True, captured=None):
    """Build a requests.post stub returning `payload` as JSON."""
    def fake_post(url, json=None, timeout=None):
        if captured is not None:
            captured["url"] = url
            captured["json"] = json
            captured["timeout"] = timeout

        def raise_for_status():
            if not status_ok:
                raise RuntimeError("HTTP 500")

        return SimpleNamespace(raise_for_status=raise_for_status, json=lambda: payload)
    return fake_post


_OK_PAYLOAD = {
    "choices": [{"message": {"role": "assistant", "content": '{"intent":"convo"}'}}],
    "usage": {"prompt_tokens": 120, "completion_tokens": 8},
}


# ── the default is off ───────────────────────────────────────

def test_default_is_off(monkeypatch):
    """An operator who does nothing gets exactly the old behavior.

    The env var MUST be deleted before reloading: most repo modules call
    load_dotenv() at import, so the operator's live .env leaks into the test
    process and this assertion would otherwise just re-read whatever the machine
    happens to have enabled. (It did exactly that once the flag was turned on for
    real — the test measured the .env, not the default.)
    """
    import importlib
    monkeypatch.delenv("JARVIS_USE_LOCAL_FAST_TIER", raising=False)
    import config.config as cfg
    importlib.reload(cfg)
    try:
        assert cfg.USE_LOCAL_FAST_TIER is False
    finally:
        # Restore the module to the ambient environment for later tests.
        monkeypatch.undo()
        importlib.reload(cfg)


def test_fast_tier_stays_on_claude_when_flag_off(monkeypatch, spy_backends):
    monkeypatch.setattr(api_client, "USE_LOCAL_FAST_TIER", False)
    api_client.call_model(
        messages=[{"role": "user", "content": "hi"}],
        system="s",
        model=api_client.MODEL_FAST,
    )
    assert len(spy_backends["claude"]) == 1
    assert spy_backends["local"] == []


# ── what diverts, and what must not ──────────────────────────

def test_fast_tier_diverts_to_local(local_on, spy_backends):
    api_client.call_model(
        messages=[{"role": "user", "content": "hi"}],
        system="s",
        model=api_client.MODEL_FAST,
    )
    assert len(spy_backends["local"]) == 1
    assert spy_backends["claude"] == []
    # The Claude tier id must not leak through as the Ollama model name.
    assert spy_backends["local"][0]["model"] == "gemma4:12b"


@pytest.mark.parametrize("tier", ["claude-opus-4-8", "claude-sonnet-5"])
def test_complex_and_simple_tiers_never_divert(local_on, spy_backends, tier):
    """The whole safety claim of this feature: only the fast tier is affected."""
    api_client.call_model(
        messages=[{"role": "user", "content": "hi"}], system="s", model=tier
    )
    assert len(spy_backends["claude"]) == 1
    assert spy_backends["local"] == []


def test_streaming_fast_call_stays_on_claude(local_on, spy_backends):
    """The local path implements no streaming — it must not swallow such a call."""
    api_client.call_model(
        messages=[{"role": "user", "content": "hi"}],
        system="s",
        model=api_client.MODEL_FAST,
        stream=True,
    )
    assert len(spy_backends["claude"]) == 1
    assert spy_backends["local"] == []


def test_tool_carrying_fast_call_stays_on_claude(local_on, spy_backends):
    """Tool-calling on a 12B model is out of scope — don't degrade it silently."""
    api_client.call_model(
        messages=[{"role": "user", "content": "hi"}],
        system="s",
        model=api_client.MODEL_FAST,
        tools=[{"name": "x", "description": "", "input_schema": {}}],
    )
    assert len(spy_backends["claude"]) == 1
    assert spy_backends["local"] == []


# ── response shape the real callers unpack ───────────────────

def test_local_response_has_anthropic_shape(local_on, monkeypatch):
    monkeypatch.setattr(api_client.requests, "post", _post_returning(_OK_PAYLOAD))
    resp = api_client.call_local(
        messages=[{"role": "user", "content": "hi"}], system="s"
    )
    # commitment_tracker does exactly this:
    assert resp.content[0].text == '{"intent":"convo"}'
    # intent_classifier does exactly this:
    assert next((b.text for b in resp.content if hasattr(b, "text")), "") == \
        '{"intent":"convo"}'


def test_local_request_payload_is_openai_shaped(local_on, monkeypatch):
    captured = {}
    monkeypatch.setattr(
        api_client.requests, "post", _post_returning(_OK_PAYLOAD, captured=captured)
    )
    api_client.call_local(
        messages=[{"role": "user", "content": "hi"}],
        system="be terse",
        max_tokens=100,
        timeout=8.0,
    )
    assert captured["url"].endswith("/chat/completions")
    assert "11434" in captured["url"]
    # Anthropic keeps `system` out of band; OpenAI wants it as message zero.
    assert captured["json"]["messages"][0] == {"role": "system", "content": "be terse"}
    assert captured["json"]["messages"][1] == {"role": "user", "content": "hi"}
    assert captured["json"]["stream"] is False
    assert captured["timeout"] == 8.0


def test_reasoning_is_suppressed_in_the_payload(local_on, monkeypatch):
    """Not a tuning knob — without this the fast tier gets empty content.

    Both measured local models are reasoning models; their thinking tokens count
    against max_tokens but never reach `content` on this endpoint.
    """
    captured = {}
    monkeypatch.setattr(api_client, "LOCAL_REASONING_EFFORT", "none")
    monkeypatch.setattr(
        api_client.requests, "post", _post_returning(_OK_PAYLOAD, captured=captured)
    )
    api_client.call_local(messages=[{"role": "user", "content": "hi"}], system="s")
    assert captured["json"]["reasoning_effort"] == "none"
    # The cap stays where it was: suppressed reasoning needs ~21 tokens, not 512.
    assert captured["json"]["max_tokens"] == 1024  # call_local's own default


def test_reasoning_effort_can_be_omitted(local_on, monkeypatch):
    """A backend that rejects the field must be reachable by unsetting it."""
    captured = {}
    monkeypatch.setattr(api_client, "LOCAL_REASONING_EFFORT", "")
    monkeypatch.setattr(
        api_client.requests, "post", _post_returning(_OK_PAYLOAD, captured=captured)
    )
    api_client.call_local(messages=[{"role": "user", "content": "hi"}], system="s")
    assert "reasoning_effort" not in captured["json"]


def test_empty_completion_raises_instead_of_degrading_silently(local_on, monkeypatch):
    """The reasoning trap must leave a trace, not vanish into the safe fallback."""
    trapped = {
        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 34, "completion_tokens": 100},
    }
    logged = []
    monkeypatch.setattr(
        api_client, "_log_error", lambda *a, **kw: logged.append(a)
    )
    monkeypatch.setattr(api_client.requests, "post", _post_returning(trapped))
    with pytest.raises(ValueError, match="no content"):
        api_client.call_local(messages=[{"role": "user", "content": "hi"}], system="s")
    assert logged, "an empty completion must be logged to api_errors"
    assert "length" in logged[0][2]


def test_whitespace_only_completion_also_raises(local_on, monkeypatch):
    blank = {
        "choices": [{"message": {"content": "   \n  "}, "finish_reason": "stop"}],
        "usage": {},
    }
    monkeypatch.setattr(api_client.requests, "post", _post_returning(blank))
    with pytest.raises(ValueError, match="no content"):
        api_client.call_local(messages=[{"role": "user", "content": "hi"}], system="s")


def test_block_list_content_is_flattened(local_on, monkeypatch):
    """Replayed history can carry block lists; they must not reach Ollama raw."""
    captured = {}
    monkeypatch.setattr(
        api_client.requests, "post", _post_returning(_OK_PAYLOAD, captured=captured)
    )
    api_client.call_local(
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": "part one"},
                {"type": "image", "source": {}},
                {"type": "text", "text": "part two"},
            ],
        }],
        system="",
    )
    sent = captured["json"]["messages"]
    assert sent[0] == {"role": "user", "content": "part one\npart two"}  # no system block
    assert isinstance(sent[0]["content"], str)


# ── fail-closed ──────────────────────────────────────────────

def test_daemon_down_raises_rather_than_billing_claude(local_on, monkeypatch):
    """Fail-closed: a dead daemon must not quietly reroute spend to Anthropic.

    call_local is left REAL here (spy_backends would stub it out and make the
    test vacuous); only call_claude is spied, to prove it is never reached.
    """
    claude_calls = []
    monkeypatch.setattr(
        api_client, "call_claude", lambda **kw: claude_calls.append(kw)
    )

    def boom(*a, **kw):
        raise ConnectionError("connection refused")
    monkeypatch.setattr(api_client.requests, "post", boom)

    with pytest.raises(ConnectionError):
        api_client.call_model(
            messages=[{"role": "user", "content": "hi"}],
            system="s",
            model=api_client.MODEL_FAST,
        )
    assert claude_calls == []


def test_unusable_response_shape_raises(local_on, monkeypatch):
    monkeypatch.setattr(
        api_client.requests, "post", _post_returning({"error": "model not found"})
    )
    with pytest.raises(ValueError):
        api_client.call_local(messages=[{"role": "user", "content": "hi"}], system="s")


# ── accounting ───────────────────────────────────────────────

def test_local_tokens_cost_nothing(local_on, monkeypatch):
    """Without a $0 entry, an unknown id bills at Sonnet rates and fakes spend."""
    monkeypatch.setattr(api_client.requests, "post", _post_returning(_OK_PAYLOAD))
    api_client.reset_token_stats()
    api_client.call_local(messages=[{"role": "user", "content": "hi"}], system="s")
    stats = api_client.get_token_stats()
    assert stats["cost"] == 0.0
    # Tokens are still counted — free is not the same as invisible.
    assert stats["input"] == 120
    assert stats["output"] == 8


def test_claude_pricing_is_untouched(local_on):
    assert api_client._price_for("claude-opus-4-8") == (5.00, 25.00)
    assert api_client._price_for("claude-haiku-4-5-20251001") == (1.00, 5.00)
    assert api_client._price_for("gemma4:12b") == (0.00, 0.00)
