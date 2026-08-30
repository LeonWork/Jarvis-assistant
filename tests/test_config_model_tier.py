"""config._model_tier: strip the vestigial provider prefix from model-tier env.

Regression guard for the 404 that broke every chat turn and ambient-vision call
after the Session A restore: .env carried GPT-first-era `provider:model` values
(JARVIS_MODEL_SIMPLE=anthropic:claude-sonnet-5) that reached the Anthropic client
raw -> 404 (`model: anthropic:claude-sonnet-5`). Normalisation happens at the one
place every tier is read, so these tests exercise the helper directly.
"""

from __future__ import annotations

import importlib
import os

import pytest

from config import config

# The single intended value for the simple model tier. The config default AND the
# live .env (JARVIS_MODEL_SIMPLE) must both agree with this — that agreement is
# exactly what the drift regression below guards.
EXPECTED_SIMPLE_TIER = "claude-sonnet-5"
EXPECTED_COMPLEX_TIER = "claude-opus-4-8"
EXPECTED_FAST_TIER = "claude-haiku-4-5-20251001"


@pytest.fixture
def fresh_config():
    """Reload config.config under a controlled environment, then restore the real
    module (and the env vars we touch) so later tests see the true constants."""
    touched = (
        "JARVIS_MODEL_SIMPLE",
        "JARVIS_BRAIN_MODEL_SIMPLE",
        "JARVIS_CLAUDE_MODEL_SIMPLE",
        "JARVIS_MODEL_COMPLEX",
        "JARVIS_BRAIN_MODEL_COMPLEX",
        "JARVIS_CLAUDE_MODEL_COMPLEX",
        "JARVIS_MODEL_FAST",
        "JARVIS_CLAUDE_MODEL_FAST",
    )
    saved = {k: os.environ.get(k) for k in touched}

    def _reload(**env):
        for k in touched:
            os.environ.pop(k, None)
        os.environ.update(env)
        return importlib.reload(config)

    yield _reload

    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    importlib.reload(config)


def test_strips_anthropic_prefix(monkeypatch):
    monkeypatch.setenv("JARVIS_TEST_TIER", "anthropic:claude-sonnet-5")
    assert config._model_tier("JARVIS_TEST_TIER", "x") == "claude-sonnet-5"


def test_bare_id_passes_through(monkeypatch):
    monkeypatch.setenv("JARVIS_TEST_TIER", "claude-opus-4-8")
    assert config._model_tier("JARVIS_TEST_TIER", "x") == "claude-opus-4-8"


def test_default_is_used_when_unset(monkeypatch):
    monkeypatch.delenv("JARVIS_TEST_TIER", raising=False)
    assert config._model_tier("JARVIS_TEST_TIER", "claude-haiku-4-5-20251001") == \
        "claude-haiku-4-5-20251001"


def test_prefixed_default_is_also_normalised(monkeypatch):
    """A default carrying a prefix must be stripped too (defensive)."""
    monkeypatch.delenv("JARVIS_TEST_TIER", raising=False)
    assert config._model_tier("JARVIS_TEST_TIER", "anthropic:claude-sonnet-4-6") == \
        "claude-sonnet-4-6"


def test_whitespace_is_trimmed(monkeypatch):
    monkeypatch.setenv("JARVIS_TEST_TIER", "  anthropic:claude-sonnet-5  ")
    assert config._model_tier("JARVIS_TEST_TIER", "x") == "claude-sonnet-5"


def test_non_anthropic_prefix_is_stripped_and_warned(monkeypatch, capsys):
    """Backbone can't serve a foreign provider: strip it (fails loudly later as a
    bad id) but emit a warning so the misconfig is visible, not silent."""
    monkeypatch.setenv("JARVIS_TEST_TIER", "openai:gpt-5.6-terra")
    result = config._model_tier("JARVIS_TEST_TIER", "x")
    assert result == "gpt-5.6-terra"
    assert "non-anthropic provider prefix" in capsys.readouterr().err


def test_live_tiers_are_colon_free():
    """The actual resolved module constants must never carry a prefix — this is
    what reaches _client.messages.create()."""
    for value in (
        config.MODEL_SIMPLE, config.MODEL_COMPLEX, config.MODEL_FAST,
        config.BRAIN_MODEL_SIMPLE, config.BRAIN_MODEL_COMPLEX,
    ):
        assert ":" not in value, f"model tier still carries a provider prefix: {value!r}"


# ── Simple-tier drift regression (items 1 + 6) ───────────────────────────────
# The bug: config's MODEL_SIMPLE default said claude-sonnet-4-6 while the live
# .env set JARVIS_MODEL_SIMPLE=…sonnet-5, and a parallel CLAUDE_MODEL_SIMPLE
# (default sonnet-4-6) fed the simple-tier Claude fallback. Nothing checked that
# these agreed, so the fallback silently ran a version behind in production. These
# tests pin the simple tier to one intended value across BOTH the env-present and
# env-absent paths, and forbid a second constant from diverging from it.

def test_model_simple_default_matches_intended_tier(fresh_config):
    """Env-absent → default must equal the intended tier, so a missing .env can
    never silently downgrade the simple tier (the drift that caused the bug)."""
    cfg = fresh_config()  # all simple-tier env vars unset
    assert cfg.MODEL_SIMPLE == EXPECTED_SIMPLE_TIER
    # BRAIN_MODEL_SIMPLE defaults to MODEL_SIMPLE — it must track, not diverge.
    assert cfg.BRAIN_MODEL_SIMPLE == EXPECTED_SIMPLE_TIER


def test_model_simple_env_value_matches_intended_tier(fresh_config):
    """Env-present → the live .env value (JARVIS_MODEL_SIMPLE=anthropic:sonnet-5)
    resolves to the same intended tier (prefix stripped). Together with the test
    above, this proves env-present and env-absent agree — no drift either way."""
    cfg = fresh_config(JARVIS_MODEL_SIMPLE="anthropic:claude-sonnet-5")
    assert cfg.MODEL_SIMPLE == EXPECTED_SIMPLE_TIER


def test_no_second_simple_tier_constant_can_diverge(fresh_config):
    """Guard against reintroducing a parallel simple-tier constant (the removed
    CLAUDE_MODEL_SIMPLE, or any *_MODEL_SIMPLE sibling) that could silently drift
    from MODEL_SIMPLE. With no env overrides, every simple-tier constant that
    exists must resolve to the one intended value."""
    cfg = fresh_config()
    assert not hasattr(cfg, "CLAUDE_MODEL_SIMPLE"), \
        "CLAUDE_MODEL_SIMPLE was reintroduced — fold it into MODEL_SIMPLE instead"
    simple_tier = {
        name: getattr(cfg, name)
        for name in dir(cfg)
        if name.isupper() and name.endswith("MODEL_SIMPLE")
    }
    assert simple_tier, "expected at least MODEL_SIMPLE / BRAIN_MODEL_SIMPLE"
    assert set(simple_tier.values()) == {EXPECTED_SIMPLE_TIER}, \
        f"simple-tier constants diverged: {simple_tier}"


# ── Complex/fast-tier drift regression (Cleanup Round 2, item 1) ──────────────
# CLAUDE_MODEL_COMPLEX / CLAUDE_MODEL_FAST were parallel constants that read
# JARVIS_CLAUDE_MODEL_* while MODEL_COMPLEX / MODEL_FAST read JARVIS_MODEL_* —
# the same latent divergence the simple tier hit (their hardcoded defaults
# matched, but a bump of the .env-set JARVIS_MODEL_* would silently leave the
# CLAUDE_* sibling on its default). They were folded into MODEL_COMPLEX /
# MODEL_FAST. These guards forbid a sibling from reappearing and drifting.

def test_no_second_complex_tier_constant_can_diverge(fresh_config):
    cfg = fresh_config()  # all model-tier env vars unset → pure defaults
    assert not hasattr(cfg, "CLAUDE_MODEL_COMPLEX"), \
        "CLAUDE_MODEL_COMPLEX was reintroduced — fold it into MODEL_COMPLEX instead"
    complex_tier = {
        name: getattr(cfg, name)
        for name in dir(cfg)
        if name.isupper() and name.endswith("MODEL_COMPLEX")
    }
    assert complex_tier, "expected at least MODEL_COMPLEX / BRAIN_MODEL_COMPLEX"
    assert set(complex_tier.values()) == {EXPECTED_COMPLEX_TIER}, \
        f"complex-tier constants diverged: {complex_tier}"


def test_no_second_fast_tier_constant_can_diverge(fresh_config):
    cfg = fresh_config()  # all model-tier env vars unset → pure defaults
    assert not hasattr(cfg, "CLAUDE_MODEL_FAST"), \
        "CLAUDE_MODEL_FAST was reintroduced — fold it into MODEL_FAST instead"
    fast_tier = {
        name: getattr(cfg, name)
        for name in dir(cfg)
        if name.isupper() and name.endswith("MODEL_FAST")
    }
    assert fast_tier, "expected at least MODEL_FAST"
    assert set(fast_tier.values()) == {EXPECTED_FAST_TIER}, \
        f"fast-tier constants diverged: {fast_tier}"
