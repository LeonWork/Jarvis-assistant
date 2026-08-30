"""Thinking must not eat the voice path's answer budget.

Sonnet 5 runs ADAPTIVE THINKING BY DEFAULT — omitting the parameter does not mean
"off". Thinking tokens are billed against the same `max_tokens` ceiling as the
answer and, with `display` defaulting to "omitted", they stream as EMPTY TEXT.

Measured on the real voice path (max_tokens=180, the ~8.5k-char persona prompt):
180 output tokens billed, 18 visible characters on one run and 0 on the next,
stop_reason "max_tokens". With thinking disabled and everything else identical:
214 characters, stop_reason "end_turn", 68 output tokens.

These tests pin the wiring, not the model's behaviour.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from core import api_client
from core.api_client import THINKING_OFF


class _FakeMessages:
    def __init__(self):
        self.create_kwargs = None
        self.stream_kwargs = None

    def create(self, **kwargs):
        kwargs.pop("timeout", None)
        self.create_kwargs = kwargs
        class _R:
            content = []
            usage = None
        return _R()

    def stream(self, **kwargs):
        kwargs.pop("timeout", None)
        self.stream_kwargs = kwargs
        class _CM:
            def __enter__(self_):
                return self_
            def __exit__(self_, *a):
                return False
        return _CM()


class _FakeClient:
    def __init__(self):
        self.messages = _FakeMessages()


@pytest.fixture
def fake(monkeypatch):
    c = _FakeClient()
    monkeypatch.setattr(api_client, "_client", c)
    monkeypatch.setattr(api_client, "_record_usage", lambda *a, **k: None)
    return c


# ── the constant ────────────────────────────────────────────────────────────

def test_thinking_off_is_the_api_disable_shape():
    """Sonnet 5 removed `budget_tokens`; `disabled` is the only way off."""
    assert THINKING_OFF == {"type": "disabled"}


# ── the seam forwards it ────────────────────────────────────────────────────

def test_call_claude_forwards_thinking_non_streaming(fake):
    api_client.call_claude(messages=[{"role": "user", "content": "hi"}],
                           system="s", model="claude-sonnet-5",
                           max_tokens=180, thinking=THINKING_OFF)
    assert fake.messages.create_kwargs["thinking"] == {"type": "disabled"}


def test_call_claude_forwards_thinking_streaming(fake):
    with api_client.call_claude(messages=[{"role": "user", "content": "hi"}],
                                system="s", model="claude-sonnet-5", stream=True,
                                max_tokens=180, thinking=THINKING_OFF):
        pass
    assert fake.messages.stream_kwargs["thinking"] == {"type": "disabled"}


def test_thinking_is_omitted_when_not_requested(fake):
    """Absent, not `{"type": "adaptive"}` — callers that want thinking must keep
    getting the API's own default rather than one this repo invented."""
    api_client.call_claude(messages=[{"role": "user", "content": "hi"}],
                           system="s", model="claude-sonnet-5", max_tokens=1024)
    assert "thinking" not in fake.messages.create_kwargs


def test_call_model_passes_thinking_through(fake, monkeypatch):
    monkeypatch.setattr(api_client, "USE_LOCAL_CONVO_TIER", False)
    monkeypatch.setattr(api_client, "USE_LOCAL_FAST_TIER", False)
    api_client.call_model(messages=[{"role": "user", "content": "hi"}],
                          system="s", model="claude-sonnet-5",
                          max_tokens=180, thinking=THINKING_OFF)
    assert fake.messages.create_kwargs["thinking"] == {"type": "disabled"}


# ── the voice path actually uses it ─────────────────────────────────────────

def test_voice_streaming_path_disables_thinking():
    """voice_assistant's streaming turn is the call site that was measured
    returning an empty answer."""
    src = (Path(__file__).parent.parent / "voice" / "voice_assistant.py").read_text()
    block = src[src.index("with call_brain("):]
    block = block[:block.index(") as _stream:")]
    assert "max_tokens=180" in block
    assert "thinking=THINKING_OFF" in block


def test_voice_claude_response_path_disables_thinking():
    """_claude_response defaults to max_tokens=180 with the same persona prompt,
    so it carried the identical latent bug."""
    src = (Path(__file__).parent.parent / "voice" / "voice_assistant.py").read_text()
    i = src.index("def _claude_response(")
    block = src[i:i + 3000]
    assert "max_tokens: int = 180" in block
    assert "thinking=THINKING_OFF" in block


def test_jarvis_disables_thinking_for_voice_but_not_chat():
    """jarvis._think caps voice turns at 150 — tighter still — while chat keeps
    thinking, where 1024 leaves room and no latency target applies."""
    src = (Path(__file__).parent.parent / "core" / "jarvis.py").read_text()
    assert "thinking = THINKING_OFF if voice_mode else None" in src
    assert "max_tokens = 150 if voice_mode else 1024" in src


def test_every_persona_call_site_that_caps_tightly_disables_thinking():
    """Guard against a new tight-budget persona call site reintroducing this.

    Scoped to the conversational persona paths; the wider latent class (e.g.
    accessibility_control's max_tokens=250 JSON planner) is reported in
    docs/voice-thinking-truncation-fix.md, not fixed here."""
    root = Path(__file__).parent.parent
    for rel in ("voice/voice_assistant.py", "core/jarvis.py"):
        src = (root / rel).read_text()
        for marker in ("max_tokens=180", "max_tokens: int = 180",
                       "max_tokens = 150 if voice_mode else 1024"):
            if marker in src:
                assert "THINKING_OFF" in src, f"{rel} caps tightly without THINKING_OFF"
