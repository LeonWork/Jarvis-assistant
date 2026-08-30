"""The routing decision under test, in the canonical route space.

This is exactly the deterministic layer GEPA will evolve: the <1ms keyword tables
followed by the local semantic router. A miss on both is the cascade's way of
saying "conversational" → canonical `chitchat`. The Haiku LLM classifier that
sits below this in production is intentionally NOT invoked here: it is non-
deterministic and network-bound, which would make the gate flaky and slow. The
harness therefore evaluates the offline, reproducible part of the cascade.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from evals.route_space import CHITCHAT


def warm_router(timeout_s: float = 40.0) -> bool:
    """Warm the semantic router (loads fastembed/BM25, ~2s). Returns True once
    ready, False on timeout."""
    from core.intent_router import init_router_background, router_ready
    init_router_background()
    t0 = time.time()
    while not router_ready() and time.time() - t0 < timeout_s:
        time.sleep(0.5)
    return router_ready()


def cascade_route(text: str) -> str:
    """Route `text` through keyword tables → semantic router, returning a canonical
    route name (one of route_space.CANONICAL_ROUTES). Falls through to `chitchat`."""
    from voice.voice_assistant import _keyword_classify
    from core.intent_router import semantic_classify
    kw = _keyword_classify(text)
    if kw:
        return kw
    sem = semantic_classify(text)
    if sem:
        return sem
    return CHITCHAT
