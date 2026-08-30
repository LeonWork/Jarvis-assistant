"""Canonical route space for the eval harness + the cascade under test.

The golden set is labelled in ONE canonical space so a recorded command_history
label and a live cascade prediction can be compared apples-to-apples. That space
is the 17 semantic-router routes plus a `chitchat` sentinel for conversational /
model-tier turns (which the cascade expresses as "no action route → fall through").
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

CHITCHAT = "chitchat"

# The 17 real intent routes (core/intent_router.py ROUTE_UTTERANCES) + chitchat.
CANONICAL_ROUTES = [
    "imessage", "instagram", "spotify", "calendar", "email", "web_search",
    "mac_control", "mac_automation", "browser", "vision", "macro",
    "accessibility", "workflow", "mission", "self_code", "focus", "commitment",
    CHITCHAT,
]

# command_history.routed_to uses a wider dispatch/model taxonomy. Map it into the
# canonical space. Entries mapping to None are DROPPED from the golden set: they
# are internal/meta destinations the 17-route cascade does not produce, so a
# route-match eval over them would be meaningless.
_ROUTED_TO_CANON = {
    # direct action routes
    "imessage": "imessage", "spotify": "spotify", "browser": "browser",
    "mac_control": "mac_control", "mac_automation": "mac_automation",
    "mission": "mission", "self_code": "self_code", "workflow": "workflow",
    "focus": "focus", "macro": "macro",
    # renamed / aliased dispatch destinations
    "research": "web_search",       # research handler == web_search route
    "mac_agent": "mac_control",     # the Mac agent services mac_control commands
    "control_agent": "mission",     # control-agent do() loop is the mission route
    "gmail": "email",               # gmail handler default; calendar cases hand-fixed
    # conversational / model-tier turns → the cascade falls through to chitchat
    "claude-sonnet-4-6": CHITCHAT, "claude-opus-4-8": CHITCHAT,
    "instant": CHITCHAT, "memory": CHITCHAT,
    # internal/meta destinations not produced by the 17-route cascade → drop
    "phrase_learner": None, "workspace": None, "initiative": None,
    "briefing": None, "error": None,
}


def normalize_routed_to(routed_to: str) -> str | None:
    """Map a command_history routed_to label into the canonical space, or None to
    drop it from the golden set."""
    return _ROUTED_TO_CANON.get((routed_to or "").strip(), None)
