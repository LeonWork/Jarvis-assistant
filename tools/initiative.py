"""
JARVIS INITIATIVE LAYER
Small approval-gated suggestions that make Jarvis feel proactive without
letting him start research or code changes uninvited.
"""

from __future__ import annotations

import re
from datetime import datetime

from memory.memory import get_connection


COOLDOWN_HOURS = 24


def initialize_initiative_tables() -> None:
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS initiative_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signature TEXT NOT NULL,
            kind TEXT NOT NULL,
            topic TEXT NOT NULL,
            status TEXT DEFAULT 'suggested',
            created_at TEXT DEFAULT (datetime('now')),
            decided_at TEXT
        )
    """)
    conn.commit()
    conn.close()


def _clean_topic(topic: str) -> str:
    topic = re.sub(r"\s+", " ", topic or "").strip(" .,!?:;\"'")
    topic = re.sub(r"\b(?:please|for me|right now|today)\b", "", topic, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", topic).strip(" .,!?:;\"'")


def _signature(kind: str, topic: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_")
    return f"{kind}:{normalized[:80]}"


def _recently_suggested(signature: str) -> bool:
    try:
        conn = get_connection()
        row = conn.execute("""
            SELECT id FROM initiative_log
            WHERE signature = ?
              AND created_at >= datetime('now', ?)
              AND status IN ('suggested', 'accepted')
            LIMIT 1
        """, (signature, f"-{COOLDOWN_HOURS} hours")).fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False


def _log_suggestion(suggestion: dict) -> None:
    try:
        conn = get_connection()
        conn.execute("""
            INSERT INTO initiative_log (signature, kind, topic)
            VALUES (?, ?, ?)
        """, (suggestion["signature"], suggestion["kind"], suggestion["topic"]))
        conn.commit()
        conn.close()
    except Exception:
        pass


def mark_initiative(signature: str, status: str) -> None:
    if status not in {"accepted", "rejected", "expired"}:
        return
    try:
        conn = get_connection()
        conn.execute("""
            UPDATE initiative_log
            SET status = ?, decided_at = ?
            WHERE id = (
                SELECT id FROM initiative_log
                WHERE signature = ?
                ORDER BY created_at DESC
                LIMIT 1
            )
        """, (status, datetime.now().isoformat(), signature))
        conn.commit()
        conn.close()
    except Exception:
        pass


def maybe_suggest_initiative(user_input: str, response: str = "",
                             model_used: str | None = None) -> dict | None:
    """Detect moments where Jarvis should ask to start learning or building."""
    text = (user_input or "").strip()
    lower = text.lower()
    if len(lower.split()) < 4:
        return None
    if model_used in {"self_code", "mission", "research", "phrase_learner"}:
        return None
    if any(p in lower for p in [
        "learn about", "research ", "deep research", "add a feature",
        "fix yourself", "make me a mission", "business command center",
        "approve proposal", "reject proposal",
    ]):
        return None

    build_patterns = [
        r"\bi wish (?:you|jarvis) could\s+(.+)$",
        r"\b(?:you|jarvis) should be able to\s+(.+)$",
        r"\bit would be (?:cool|nice|useful) if (?:you|jarvis) could\s+(.+)$",
        r"\bcan we make (?:you|jarvis) (?:able to )?(.+)$",
    ]
    for pattern in build_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            topic = _clean_topic(match.group(1))
            if len(topic) < 4:
                return None
            suggestion = _build_suggestion("build", topic)
            if _recently_suggested(suggestion["signature"]):
                return None
            _log_suggestion(suggestion)
            return suggestion

    learn_patterns = [
        # Covers "I'm / I've been / I have been / I was / I keep thinking about ..."
        r"\bi\b[\w' ]{0,15}?thinking about\s+(.+)$",
        r"\bi want to understand\s+(.+)$",
        r"\bi want to learn\s+(.+)$",
        r"\bi(?:'m| am)? curious about\s+(.+)$",
        r"\bi(?:'m| am)? interested in\s+(.+)$",
        r"\bmaybe (?:i|we) should get into\s+(.+)$",
        r"\bhow (?:do|would) (?:i|we) get started (?:with|in|on)\s+(.+)$",
    ]
    for pattern in learn_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            topic = _clean_topic(match.group(1))
            if len(topic) < 4:
                return None
            suggestion = _build_suggestion("learn", topic)
            if _recently_suggested(suggestion["signature"]):
                return None
            _log_suggestion(suggestion)
            return suggestion

    business_match = re.search(
        r"\b(?:make money with|start a business (?:with|in|around)|business idea (?:for|around))\s+(.+)$",
        text,
        re.IGNORECASE,
    )
    if business_match:
        topic = _clean_topic(business_match.group(1))
        if len(topic) >= 4:
            suggestion = _build_suggestion("business", topic)
            if not _recently_suggested(suggestion["signature"]):
                _log_suggestion(suggestion)
                return suggestion

    return None


def initiative_prompt(suggestion: dict) -> str:
    return suggestion["prompt"]


def _build_suggestion(kind: str, topic: str) -> dict:
    if kind == "build":
        command = f"add a feature {topic}"
        prompt = (
            f"I can turn that into a Jarvis capability. "
            f"Want me to draft and test the change for '{topic}'?"
        )
    elif kind == "business":
        command = f"learn {topic}"
        prompt = (
            f"I can start mapping {topic} as a business domain: basics, risks, "
            "opportunities, and a first experiment. Want me to begin?"
        )
    else:
        command = f"learn {topic}"
        prompt = (
            f"I can start a learning pack for {topic}: glossary, playbook, "
            "risks, and next actions. Want me to get started?"
        )
    return {
        "kind": kind,
        "topic": topic,
        "command": command,
        "signature": _signature(kind, topic),
        "prompt": prompt,
    }


def is_acceptance(command: str) -> bool:
    lower = (command or "").lower().strip(" .,!?:;")
    return lower in {
        "yes", "yeah", "yep", "sure", "do it", "go ahead",
        "start", "start it", "get started", "begin", "please do",
    } or any(p in lower for p in ["yes start", "yeah start", "go ahead"])


def is_rejection(command: str) -> bool:
    lower = (command or "").lower().strip(" .,!?:;")
    return lower in {
        "no", "nope", "not now", "skip", "cancel", "forget it",
        "leave it", "don't", "do not",
    }
