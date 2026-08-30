"""
JARVIS "SHALL I…" ANTICIPATION ENGINE
=====================================
After Jarvis delivers information (reads an email, checks the calendar, runs a
search), he offers the next logical action unprompted — "Shall I draft a reply?"
— then listens for a short confirmation window.

This module is pure logic: it maps a finished action to a one-line spoken offer,
classifies the dispatcher's coarse action types into fine-grained follow-up keys,
and recognises confirmations / denials. The voice pipeline owns the state machine
(the 20-second window, execution, and chaining guard).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

# Reuse the established yes/no vocabulary as a fallback signal.
try:
    from tools.initiative import is_acceptance, is_rejection
except Exception:  # pragma: no cover - defensive
    def is_acceptance(_c: str) -> bool: return False
    def is_rejection(_c: str) -> bool: return False


# ── Offer generators ──────────────────────────────────────────────────────────
# Each entry maps a follow-up key to a function that builds the spoken offer from
# a lightweight context dict. Returning None means "no follow-up worth offering".

FOLLOWUP_MAP = {
    "email_read":       lambda ctx: f"Shall I draft a reply to {ctx.get('sender', 'them')}?",
    "email_list":       lambda ctx: "Want me to action any of those — reply, archive, or flag?",
    "calendar_read":    lambda ctx: f"Want me to pull prep notes for {ctx.get('event', 'that')}?",
    "calendar_conflict": lambda ctx: "Shall I reschedule the earlier one to clear the conflict?",
    "search_result":    lambda ctx: "Want me to go deeper on any of those?",
    "file_read":        lambda ctx: "Want me to summarize the key points or draft a response?",
    "system_alert":     lambda ctx: "Want me to look at the top offenders?",
    "weather":          lambda ctx: None,
    "spotify":          lambda ctx: None,
    "timer":            lambda ctx: None,
}


def get_followup(followup_key: str, ctx: dict) -> str | None:
    """Return the spoken offer for a follow-up key, or None when none applies."""
    fn = FOLLOWUP_MAP.get(followup_key)
    if fn is None:
        return None
    try:
        return fn(ctx or {})
    except Exception:
        return None


# ── Mapping the dispatcher's coarse action types to follow-up keys ─────────────

def classify_followup(action_type: str | None, command: str,
                      result: str | None) -> tuple[str | None, dict]:
    """Turn a finished dispatch into (followup_key, ctx). Best-effort: the offer
    strings all degrade gracefully when a ctx field is missing."""
    if not action_type:
        return None, {}
    lower = (command or "").lower()
    res = result or ""

    if action_type == "email":
        # Distinguish a single-email read from an inbox/list summary.
        is_list = (
            "unread email" in res.lower()
            or "inbox is clear" in res.lower()
            or any(w in lower for w in ("inbox", "my emails", "unread", "check email",
                                        "any email", "summarize"))
        ) and not res.lower().startswith("email from")
        if is_list:
            return "email_list", {}
        return "email_read", {"sender": _parse_email_sender(res)}

    if action_type == "calendar":
        return "calendar_read", {"event": _parse_first_event(res)}

    if action_type == "web_search":
        return "search_result", {"query": (command or "").strip()}

    return None, {}


def _parse_email_sender(result: str) -> str:
    """Pull a human name from an 'Email from X <addr>' readout."""
    m = re.search(r"Email from\s+(.+)", result)
    if not m:
        return "them"
    raw = m.group(1).splitlines()[0].strip()
    name = raw.split("<")[0].strip().strip('"')
    return name or "them"


def _parse_first_event(result: str) -> str:
    """Pull the first event title from a calendar readout ('• 3:00 PM — Standup')."""
    m = re.search(r"[•\-]\s*.*?—\s*(.+)", result)
    if m:
        return m.group(1).splitlines()[0].strip()
    return "that"


# ── "Already implied" guard ───────────────────────────────────────────────────
# If the original command already asked for the next step, don't offer it again.

_IMPLIED_PHRASES = (
    "and draft", "and reply", "and respond", "and write back",
    "and reschedule", "and move", "and summarize", "and summarise",
    "and send", "and archive", "and flag", "then draft", "then reply",
    "and tell me more", "and go deeper", "and dig",
)


def already_implied_in_command(command: str) -> bool:
    lower = (command or "").lower()
    return any(p in lower for p in _IMPLIED_PHRASES)


# ── Confirmation / denial recognition (fuzzy, not exact) ───────────────────────

CONFIRM_PHRASES = [
    "yes", "yeah", "yep", "yup", "sure", "please", "do it", "do that",
    "go ahead", "absolutely", "draft it", "send it", "okay do it", "ok do it",
    "go for it", "sounds good",
]
DENY_PHRASES = [
    "no", "nope", "nah", "skip it", "skip", "never mind", "nevermind",
    "don't", "do not", "not now", "cancel", "leave it", "forget it",
]


def _matches(text: str, phrases: list[str]) -> bool:
    t = " " + re.sub(r"[^\w\s]", "", (text or "").lower()).strip() + " "
    return any((" " + p + " ") in t for p in phrases)


def is_confirmation(text: str) -> bool:
    return _matches(text, CONFIRM_PHRASES) or is_acceptance(text)


def is_denial(text: str) -> bool:
    return _matches(text, DENY_PHRASES) or is_rejection(text)
