"""Semantic memory: config invariants + the recall margin gate.

Offline and deterministic. `recall_similar()` is exercised against a stubbed
`search()`, so these tests cover the actual false-positive guard without loading
the fastembed model or making a network call — the same reasoning as the eval
harness's offline cascade gate.

The margin gate is the part worth pinning: absolute cosine scores from
bge-small are NOT separable (unrelated 0.44-0.58 vs related 0.40-0.73 overlap),
so the discriminating signal is the top-vs-2nd margin. A regression here is
silent — it shows up as irrelevant memories leaking into the system prompt.
"""

from __future__ import annotations

import logging

import pytest

from memory import semantic_memory as sm


@pytest.fixture(autouse=True)
def isolate_audit_log(monkeypatch):
    """Never let tests write into logs/semantic_recall.log.

    That file is the human-review trail for the one component that feeds live
    conversation unsupervised. Synthetic test rows in it are worse than useless
    — they make the real distribution unreadable when the thresholds are
    re-tuned. Swap in a detached logger for every test in this module.
    """
    isolated = logging.getLogger("jarvis.semantic_recall.test")
    isolated.handlers = []
    isolated.propagate = False
    monkeypatch.setattr(sm, "_recall_logger", isolated)
    return isolated


# ── Config invariants ─────────────────────────────────────────
# These exist to catch a regression back to a paid/remote embedder, which would
# reintroduce runtime spend and (worse) a network dependency on the read path.

def test_embedder_is_local_fastembed():
    cfg = sm._build_config()
    assert cfg["embedder"]["provider"] == "fastembed"
    assert cfg["embedder"]["config"]["model"] == "BAAI/bge-small-en-v1.5"
    assert cfg["embedder"]["config"]["embedding_dims"] == 384


def test_extraction_llm_is_anthropic():
    cfg = sm._build_config()
    assert cfg["llm"]["provider"] == "anthropic"
    assert cfg["llm"]["config"]["model"].startswith("claude-")


def test_no_openai_anywhere_in_config():
    """The whole point of the module: no OpenAI on any path."""
    assert "openai" not in repr(sm._build_config()).lower()


def test_vector_store_dims_match_embedder():
    cfg = sm._build_config()
    assert (
        cfg["vector_store"]["config"]["embedding_model_dims"]
        == cfg["embedder"]["config"]["embedding_dims"]
    )


# ── Write-side salience filter ────────────────────────────────
# The gate drops ephemeral telemetry turns before Mem0's extractor sees them.
# Fixtures below are REAL turns whose facts were found polluting the live store
# (system stats, app-focus, weather, dev-state, layout-apply confirmations), plus
# genuine durable turns that MUST still pass through untouched.

# Ephemeral turns that MUST be dropped (assistant_text; user_text incidental).
EPHEMERAL_TURNS = [
    ("system_stats", "Your system stats: CPU at 33.0%, RAM at 79.6% used (6GB of 16GB), Battery at 73%."),
    ("system_stats", "CPU is at 18.1% and disk is 3.9% used right now."),
    ("app_focus", "You switched your active window to Visual Studio Code."),
    ("app_focus", "You have Roblox in the foreground with Spotify paused in the background."),
    ("weather", "It's 18°C (feels like 15°C) in Calgary, clear skies, wind 12 km/h."),
    ("dev_state", "Your session has 38 tests passing in 9.06s."),
    ("layout_apply", "Applied layout 'coding': Safari, Visual Studio Code. Restored 2 of 2 windows."),
]

# Durable turns that MUST NOT be dropped.
DURABLE_TURNS = [
    "Noted — you're allergic to shellfish.",
    "Got it, your espresso machine is a Rancilio Silvia.",
    "Saved layout 'coding' with 2 windows: Safari on the left, Visual Studio Code on the right.",
    "Your favourite hiking trail is Bear Peak in Boulder.",
    "You love sushi and you study every Sunday night.",
]


@pytest.mark.parametrize("expected_cat, text", EPHEMERAL_TURNS)
def test_ephemeral_turns_are_classified(expected_cat, text):
    assert sm._ephemeral_category("", text) == expected_cat


@pytest.mark.parametrize("text", DURABLE_TURNS)
def test_durable_turns_pass_the_gate(text):
    assert sm._ephemeral_category("", text) is None


@pytest.mark.parametrize("expected_cat, text", EPHEMERAL_TURNS)
def test_filter_blocks_ephemeral_enqueue(expected_cat, text, monkeypatch):
    """With the filter on, an ephemeral turn never reaches the write queue."""
    monkeypatch.setattr(sm, "ENABLED", True)
    monkeypatch.setattr(sm, "SALIENCE_FILTER_ENABLED", True)
    enqueued = []
    monkeypatch.setattr(sm, "_ensure_worker", lambda: None)
    monkeypatch.setattr(sm._work_queue, "put_nowait", lambda item: enqueued.append(item))
    sm.remember_turn("do a thing", text)
    assert enqueued == [], f"{expected_cat} turn should have been dropped"


@pytest.mark.parametrize("text", DURABLE_TURNS)
def test_filter_allows_durable_enqueue(text, monkeypatch):
    """Durable turns still enqueue normally — no regression."""
    monkeypatch.setattr(sm, "ENABLED", True)
    monkeypatch.setattr(sm, "SALIENCE_FILTER_ENABLED", True)
    enqueued = []
    monkeypatch.setattr(sm, "_ensure_worker", lambda: None)
    monkeypatch.setattr(sm._work_queue, "put_nowait", lambda item: enqueued.append(item))
    sm.remember_turn("tell me something", text)
    assert len(enqueued) == 1, "durable turn must reach the write queue"


def test_salience_kill_switch_lets_ephemeral_through(monkeypatch):
    """JARVIS_MEM0_SALIENCE_FILTER off => ephemeral turns enqueue as before."""
    monkeypatch.setattr(sm, "ENABLED", True)
    monkeypatch.setattr(sm, "SALIENCE_FILTER_ENABLED", False)
    enqueued = []
    monkeypatch.setattr(sm, "_ensure_worker", lambda: None)
    monkeypatch.setattr(sm._work_queue, "put_nowait", lambda item: enqueued.append(item))
    sm.remember_turn("stats please", "CPU at 33.0%, RAM at 79.6% used.")
    assert len(enqueued) == 1, "kill-switch must restore the raw write path"


# ── Recall gating ─────────────────────────────────────────────

@pytest.fixture
def ready(monkeypatch):
    """Pretend the model is warm so recall runs its real gating logic."""
    monkeypatch.setattr(sm, "is_ready", lambda: True)
    monkeypatch.setattr(sm, "RECALL_ENABLED", True)
    monkeypatch.setattr(sm, "ENABLED", True)


def _stub_hits(monkeypatch, pairs):
    monkeypatch.setattr(
        sm, "search",
        lambda q, limit=5, user_id=None: [
            {"score": s, "memory": m} for s, m in pairs
        ],
    )


def test_peaked_match_is_injected(ready, monkeypatch):
    """Sharply peaked distribution = a real match."""
    _stub_hits(monkeypatch, [(0.72, "Leon's sister is called Mia"), (0.45, "noise")])
    block, injected = sm.recall_similar("who is my sister")
    assert injected, "a 0.27 margin should clear RECALL_MARGIN_MIN"
    assert "Mia" in block
    assert "RELEVANT MEMORIES" in block


def test_flat_cluster_is_rejected(ready, monkeypatch):
    """The false-positive guard: high absolute scores but no peak."""
    _stub_hits(monkeypatch, [(0.58, "a"), (0.56, "b"), (0.55, "c")])
    block, injected = sm.recall_similar("unrelated question about taxes")
    assert injected == []
    assert block == ""


def test_absolute_floor_rejects_noise(ready, monkeypatch):
    """Big margin but the top hit is still below the floor."""
    _stub_hits(monkeypatch, [(0.30, "weak"), (0.05, "weaker")])
    _, injected = sm.recall_similar("something with no match at all")
    assert injected == []


def test_single_hit_needs_the_stricter_floor(ready, monkeypatch):
    """With no 2nd hit there is no margin to test, so demand a strong score."""
    _stub_hits(monkeypatch, [(0.50, "only memory")])
    _, injected = sm.recall_similar("a query with one candidate")
    assert injected == [], "0.50 is under RECALL_SINGLE_HIT_FLOOR (0.60)"

    _stub_hits(monkeypatch, [(0.65, "only memory")])
    _, injected = sm.recall_similar("a query with one candidate")
    assert len(injected) == 1


def test_multi_hit_injection_is_currently_unreachable(ready, monkeypatch):
    """DEFECT PIN — not an endorsement. The two thresholds contradict:

        gate opens   iff  top - second >= RECALL_MARGIN_MIN   (0.10)
        extra rides  iff  top - score  <= RECALL_CLUSTER_DELTA (0.08)

    No 2nd hit can satisfy both, so whenever there are >=2 candidates exactly
    one memory is ever injected: RECALL_TOP_K (3) is unreachable and the cluster
    loop is dead code. Behaviour is SAFE (it only under-injects, never leaks),
    which is why the measured 10/10-hit 0/8-FP result still stands — but the
    knobs do not do what they read like they do.

    If the thresholds are ever re-tuned so multi-injection becomes reachable,
    this test SHOULD fail. Replace it then with real top_k / max_chars / cluster
    coverage; do not simply relax it.
    """
    # Tight cluster: gate stays shut entirely.
    _stub_hits(monkeypatch, [(0.90, "a"), (0.88, "b"), (0.87, "c")])
    assert sm.recall_similar("query with a flat cluster")[1] == []

    # Peaked: gate opens, but only the single top hit survives the cluster test.
    _stub_hits(monkeypatch, [(0.80, "top"), (0.69, "next"), (0.65, "far")])
    _, injected = sm.recall_similar("query with a clear peak")
    assert [m for _, m in injected] == ["top"]


def test_top_k_never_exceeded(ready, monkeypatch):
    """Weaker than it looks (see the defect pin above) but still a real bound."""
    _stub_hits(monkeypatch, [(0.90, "a"), (0.70, "b"), (0.60, "c"), (0.50, "d")])
    _, injected = sm.recall_similar("query", top_k=2)
    assert len(injected) <= 2


def test_short_queries_are_skipped(ready, monkeypatch):
    _stub_hits(monkeypatch, [(0.99, "should never be reached")])
    assert sm.recall_similar("hi") == ("", [])


def test_kill_switch_stops_all_activity(monkeypatch):
    """RECALL_ENABLED off => no search call at all, not just no injection."""
    monkeypatch.setattr(sm, "RECALL_ENABLED", False)
    monkeypatch.setattr(sm, "is_ready", lambda: True)

    called = []
    monkeypatch.setattr(sm, "search", lambda *a, **k: called.append(1) or [])
    block, injected = sm.recall_similar("a perfectly reasonable query")
    assert (block, injected) == ("", [])
    assert called == [], "kill-switch must short-circuit before search()"


def test_cold_model_skips_instead_of_blocking(monkeypatch):
    """A cold model must never block the live loop — warm and skip the turn."""
    monkeypatch.setattr(sm, "RECALL_ENABLED", True)
    monkeypatch.setattr(sm, "ENABLED", True)
    monkeypatch.setattr(sm, "is_ready", lambda: False)
    warmed = []
    monkeypatch.setattr(sm, "warm_async", lambda: warmed.append(1))
    monkeypatch.setattr(sm, "search", lambda *a, **k: pytest.fail("must not search"))

    assert sm.recall_similar("a perfectly reasonable query") == ("", [])
    assert warmed == [1]


# ── Audit trail ───────────────────────────────────────────────

@pytest.fixture
def audit(isolate_audit_log):
    """Capture rows off the isolated logger (propagate=False, so caplog misses it)."""
    records: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    h = _Capture()
    isolate_audit_log.addHandler(h)
    yield records
    isolate_audit_log.removeHandler(h)


def test_hits_are_audit_logged(ready, monkeypatch, audit):
    _stub_hits(monkeypatch, [(0.72, "Leon's sister is called Mia"), (0.45, "noise")])
    sm.recall_similar("who is my sister")
    assert any("INJECT" in r for r in audit)


def test_misses_are_audit_logged_with_the_numbers(ready, monkeypatch, audit):
    """Misses must record best score + margin, or threshold tuning is blind."""
    _stub_hits(monkeypatch, [(0.58, "a"), (0.56, "b")])
    sm.recall_similar("unrelated question about taxes")
    assert any("NONE" in r for r in audit)
