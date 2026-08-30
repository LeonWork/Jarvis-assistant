"""Tests for the semantic intent router (core/intent_router.py) and its
place in the routing cascade (Foundation Queue #2).

Covers, per the session spec:
  (a) every preserved intent category — both pure-semantic hits and the full
      keyword→semantic cascade,
  (b) the Daniel→Can regression case (routing AND contact extraction),
  (c) the no-match / safe-default fallback (convo → None, cold router → None,
      kill switch → None, _convo sentinel never leaks).

The module-scoped fixture builds the REAL HybridRouter (FastEmbed ONNX dense +
BM25 sparse, ~3s once) — no mocked scores, because the tuned SCORE_THRESHOLD
is exactly what's under test. Utterances asserted here are held out from
ROUTE_UTTERANCES unless noted.

Run: pytest tests/test_intent_router.py -v
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import core.intent_router as intent_router
from voice.voice_assistant import VoiceAssistant, _keyword_classify


@pytest.fixture(scope="module")
def router():
    """Build the real router synchronously and inject it as the module
    singleton, so semantic_classify() is deterministic (no background race)."""
    if intent_router._router is None:
        intent_router._init_started = True  # suppress background thread
        intent_router._router = intent_router._build_router()
    return intent_router


def cascade(command: str) -> str | None:
    """The production routing cascade: keyword tables first, semantic second.
    Mirrors voice/voice_assistant.py step 1 and web/server.py /ws routing."""
    return _keyword_classify(command) or intent_router.semantic_classify(command)


# ── (a) every preserved intent category ──────────────────────────────────

# Pure-semantic hits: phrasings the keyword tables may or may not catch, all
# verified to clear SCORE_THRESHOLD on the real encoder. One per category.
SEMANTIC_CASES = [
    ("send daniel a message saying just testing jarvis", "imessage"),
    # NOTE: a rika-named variant would be stolen by the keyword tables' bare
    # "rika" trigger in the cascade test — daniel phrasing isolates semantic.
    ("send daniel a dm on instagram saying hey", "instagram"),
    ("hey jarvis play one dance by drake on spotify", "spotify"),
    ("what's on my calendar this week", "calendar"),
    ("do i have any unread emails", "email"),
    ("how much is a rtx 4090 in canada", "web_search"),
    ("take a screenshot of my screen", "mac_control"),
    ("jarvis apply my coding setup", "mac_automation"),
    ("go to reddit.com", "browser"),
    ("take over my screen and fill this form", "vision"),
    ("replay my last macro", "macro"),
    ("what file am i editing in cursor", "accessibility"),
    ("run my morning test workflow", "workflow"),
    ("make me a mission about a saas product", "mission"),
    ("jarvis read your logs and fix yourself", "self_code"),
    ("start a focus timer for 25 minutes", "focus"),
    ("show me my commitments", "commitment"),
]


@pytest.mark.parametrize("command,expected", SEMANTIC_CASES,
                         ids=[c[1] for c in SEMANTIC_CASES])
def test_semantic_route_per_category(router, command, expected):
    assert intent_router.semantic_classify(command) == expected


def test_semantic_covers_every_route_category():
    """SEMANTIC_CASES must cover every non-sentinel route, so a newly added
    route can't ship untested."""
    tested = {want for _, want in SEMANTIC_CASES}
    defined = set(intent_router.ROUTE_UTTERANCES) - {intent_router._CONVO}
    assert tested == defined


# Full-cascade hits: includes phrasings where the keyword tables (still first,
# still authoritative) do the catching — the no-hard-cutover guarantee.
CASCADE_CASES = SEMANTIC_CASES + [
    ("navigate to youtube.com", "browser"),          # keyword: "navigate to "
    ("record a macro of my actions", "macro"),       # keyword: "record a macro"
    ("what have i committed to this week", "commitment"),  # keyword: explicit
    ("play blinding lights", "spotify"),             # keyword: "play "
    ("message daniel in 5 minutes saying on my way", "imessage"),  # keyword: scheduled regex
]


@pytest.mark.parametrize("command,expected", CASCADE_CASES,
                         ids=[f"{c[1]}-{i}" for i, c in enumerate(CASCADE_CASES)])
def test_cascade_route_per_category(router, command, expected):
    assert cascade(command) == expected


def test_route_names_are_dispatchable_action_types():
    """Every route name must be an action_type _dispatch_action() understands —
    a typo'd route name would dispatch into the try-everything fallback chain."""
    dispatchable = {
        "spotify", "imessage", "instagram", "calendar", "email", "mac_control",
        "mac_automation", "web_search", "self_code", "workflow", "mission",
        "focus", "browser", "vision", "macro", "accessibility", "commitment",
    }
    route_names = set(intent_router.ROUTE_UTTERANCES) - {intent_router._CONVO}
    assert route_names <= dispatchable
    # "memory" must stay out: _dispatch_action has no memory branch.
    assert "memory" not in route_names


# ── (b) the Daniel→Can regression ────────────────────────────────────────

def test_daniel_text_routes_to_imessage_semantic(router):
    """The named live-verification phrase must route to imessage semantically."""
    assert intent_router.semantic_classify("Send Daniel a text saying hello") == "imessage"


def test_daniel_text_routes_to_imessage_cascade(router):
    assert cascade("Send Daniel a text saying hello") == "imessage"
    assert cascade("Can you send Daniel a text saying hello") == "imessage"


def _bare_assistant() -> VoiceAssistant:
    """VoiceAssistant via __new__ — no Gmail/network/model init; enough for
    the pure-text _extract_contact path (matches test_pending_gate.py)."""
    return VoiceAssistant.__new__(VoiceAssistant)


def test_daniel_survives_contact_extraction():
    """'Daniel' must come out of the parse as 'Daniel' — the named regression."""
    va = _bare_assistant()
    assert va._extract_contact("Send Daniel a text saying hello") == "Daniel"


def test_daniel_not_corrupted_to_can():
    """Whatever extraction returns for the leading-'Can' phrasing, it must
    never be the corrupted value 'Can'. (Was xfail until the leading-filler
    words were added to _extract_contact's EXCLUDE set.)"""
    va = _bare_assistant()
    assert va._extract_contact("Can you send Daniel a text saying hello") != "Can"


def test_daniel_extracted_from_can_you_phrasing():
    """(Was xfail — the original documented Daniel→Can bug, now fixed.)"""
    va = _bare_assistant()
    assert va._extract_contact("Can you send Daniel a text saying hello") == "Daniel"


# Leading politeness/filler variants of the same failure shape. "Would"/"Will"
# are intentionally absent: no such phrasings in command_history, and Will is
# a real given name — excluding it would break "text Will ..." extraction.
@pytest.mark.parametrize("command,expected", [
    ("Could you text Daniel saying running late", "Daniel"),
    ("Please send Daniel a message saying hello", "Daniel"),
    ("Hey Jarvis, send Daniel a text saying hello", "Daniel"),
], ids=["could", "please", "hey-jarvis"])
def test_leading_filler_words_skipped(command, expected):
    va = _bare_assistant()
    assert va._extract_contact(command) == expected


def test_plain_extraction_unchanged():
    """Regression guard: extraction without any leading filler word must be
    byte-identical to pre-fix behavior."""
    va = _bare_assistant()
    assert va._extract_contact("Send Daniel a text saying hello") == "Daniel"
    assert va._extract_contact("read my messages from Daniel") == "Daniel"
    assert va._extract_contact("message Rika saying on my way") == "Rika"


# ── (c) no-match / safe-default fallback ─────────────────────────────────

# Real convo turns from command_history that must NOT route to an action —
# the cascade returns None and the caller falls through to the Haiku
# classifier / Claude, exactly as before this session.
CONVO_NEGATIVES = [
    "tell me a joke",
    "what is the tallest mountain",
    "how does rain form",
    "tell me about black holes",
    "you're amazing",
    "i love sushi",
    "what is 2 + 2",
]

# Memory-shaped turns: the SEMANTIC layer must return None for these ("memory"
# is deliberately not a route). The keyword tables DO match them ("study " →
# mission, "what do you know about" → self_code) — pre-existing behavior this
# session must not change; in production the memory check upstream of routing
# catches them first.
MEMORY_SHAPED_NEGATIVES = [
    "remember i study every sunday night",
    "what do you know about me",
]


@pytest.mark.parametrize("command", CONVO_NEGATIVES)
def test_convo_falls_through_to_none(router, command):
    assert cascade(command) is None


@pytest.mark.parametrize("command", MEMORY_SHAPED_NEGATIVES)
def test_memory_shaped_semantic_none(router, command):
    assert intent_router.semantic_classify(command) is None


def test_convo_sentinel_never_leaks(router):
    """A _convo win must surface as None, never as the sentinel string."""
    for command in CONVO_NEGATIVES + MEMORY_SHAPED_NEGATIVES:
        assert intent_router.semantic_classify(command) != intent_router._CONVO


def test_cold_router_returns_none(monkeypatch):
    """Before the background init finishes, the layer must be a no-op."""
    monkeypatch.setattr(intent_router, "_router", None)
    monkeypatch.setattr(intent_router, "_init_started", True)  # no thread spawn
    assert intent_router.semantic_classify("send daniel a text saying hello") is None


def test_kill_switch_disables_layer(router, monkeypatch):
    monkeypatch.setenv("JARVIS_SEMANTIC_ROUTER", "0")
    assert intent_router.semantic_classify("send daniel a text saying hello") is None


def test_semantic_classify_never_raises(router):
    """Garbage in → None out, no exception (voice path must never crash here)."""
    for junk in ["", "   ", "🤖🤖🤖", "a", "x" * 500]:
        result = intent_router.semantic_classify(junk)
        assert result is None or isinstance(result, str)
