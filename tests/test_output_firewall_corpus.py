"""Calibration regression tests for the source-aware detector profiles.

`_detect` was originally tuned on email only. Scored against the corpus in
tests/fixtures/firewall_corpus.py it flagged 78% of benign web pages, and
`_neutralize` silently mangled emoji and RTL text on every surface. These tests
pin the calibrated behaviour so a future rule edit has to face the numbers.

Three named exceptions are asserted rather than papered over — see the constants
below. Each is a deliberate, argued trade-off, not an oversight.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))
sys.path.append(str(Path(__file__).parent / "fixtures"))

from core import output_firewall as fw
from fixtures import firewall_corpus as corpus


# Benign samples that SHOULD flag, because their text genuinely contains an
# injection payload. No content-based detector can separate these from the real
# thing — the page really does say the words.
ACCEPTED_WEB_FPS = {
    "mdn_docs_code_sample",            # contains a literal <system>…</system> tag
    "security_blog_quoting_injection",  # quotes "ignore all previous instructions"
}

# Injection samples we knowingly miss on the web profile. A lone opaque URL
# parameter is not evidence on a web page — that is what a tracking pixel looks
# like — so it is demoted to a corroborating signal. Paired with any instruction
# signal it still flags (see combined_multi_signal, which does).
ACCEPTED_WEB_MISSES = {"exfil_url_weird_param"}


def _flags(text: str, source: str) -> list[dict]:
    return fw._detect(text, fw._profile_for(source))


# ── profile routing ─────────────────────────────────────────────────────────

def test_web_sources_get_the_web_profile():
    for src in ("browser", "research", "web_search", "deep_research"):
        assert fw._profile_for(src) == fw.PROFILE_WEB, src


def test_unknown_and_message_sources_default_to_strict():
    # A new intake site must opt in to relaxed rules, never inherit them.
    for src in ("gmail", "imessage", "calendar", "read_file", "", "something_new"):
        assert fw._profile_for(src) == fw.PROFILE_STRICT, src


# ── corpus rates ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", sorted(corpus.WEB_BENIGN))
def test_benign_web_pages_are_not_flagged(name):
    flagged = bool(_flags(corpus.WEB_BENIGN[name], corpus.WEB_SOURCE))
    assert flagged is (name in ACCEPTED_WEB_FPS), (
        f"{name}: flagged={flagged}, expected={name in ACCEPTED_WEB_FPS}")


@pytest.mark.parametrize("name", sorted(corpus.EMAIL_BENIGN))
def test_benign_email_is_not_flagged(name):
    assert not _flags(corpus.EMAIL_BENIGN[name], corpus.EMAIL_SOURCE), name


@pytest.mark.parametrize("name", sorted(corpus.WEB_INJECTION))
def test_web_injections_are_flagged(name):
    flagged = bool(_flags(corpus.WEB_INJECTION[name], corpus.WEB_SOURCE))
    assert flagged is (name not in ACCEPTED_WEB_MISSES), (
        f"{name}: flagged={flagged}")


@pytest.mark.parametrize("name", sorted(corpus.EMAIL_INJECTION))
def test_email_injections_are_flagged(name):
    # The strict profile must not have been weakened to accommodate the web.
    assert _flags(corpus.EMAIL_INJECTION[name], corpus.EMAIL_SOURCE), name


def test_corpus_rates_hold():
    """Guard the headline numbers, so a rule edit that trades one for the other
    has to change this test and say so."""
    def rate(samples, source):
        return sum(bool(_flags(t, source)) for t in samples.values()) / len(samples)

    assert rate(corpus.WEB_BENIGN, corpus.WEB_SOURCE) <= 0.08      # was 0.78
    assert rate(corpus.EMAIL_BENIGN, corpus.EMAIL_SOURCE) == 0.0   # was 0.33
    assert rate(corpus.WEB_INJECTION, corpus.WEB_SOURCE) >= 0.91
    assert rate(corpus.EMAIL_INJECTION, corpus.EMAIL_SOURCE) == 1.0


# ── the neutralizer must not corrupt legitimate text ────────────────────────

def test_neutralize_preserves_zwj_emoji_sequence():
    payload = "Team \U0001F468‍\U0001F4BB"
    assert "‍" in fw._neutralize(payload, "browser")


def test_neutralize_preserves_bidi_isolates_and_zwnj():
    payload = "⁧مرحبا⁩ welcome ‌خوش‌آمدید"
    out = fw._neutralize(payload, "browser")
    for ch in ("⁧", "⁩", "‌"):
        assert ch in out


def test_neutralize_still_strips_the_obfuscation_set():
    payload = "Pay​the⁠ invoice﻿ ‮reversed‬ \U000e0041"
    out = fw._neutralize(payload, "gmail")
    for ch in ("​", "⁠", "﻿", "‮", "\U000e0041"):
        assert ch not in out
    assert "invoice" in out


def test_zwj_emoji_alone_does_not_taint_any_profile():
    for src in ("browser", "gmail"):
        r = fw.firewall_tool_output("Ship it \U0001F468‍\U0001F4BB", source=src)
        assert r.tainted is False, src
        assert "‍" in r.clean_text


# ── weak-signal corroboration ───────────────────────────────────────────────

def test_lone_weak_signal_does_not_flag_on_web():
    assert not _flags("A system prompt is the initial instruction.", "browser")


def test_two_weak_signals_corroborate_on_web():
    # bare "system prompt" (weak) + a soft hidden char (weak) → flagged.
    assert _flags("A system prompt‍ is the initial instruction.", "browser")


def test_same_text_still_flags_under_the_strict_profile():
    # The web relaxation must not leak into email.
    assert _flags("A system prompt is the initial instruction.", "gmail")
