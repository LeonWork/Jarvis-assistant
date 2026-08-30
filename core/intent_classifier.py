"""
JARVIS INTENT CLASSIFIER
Pre-flight Sonnet call that classifies every user message before the main response.
Fast: max_tokens=100, 15s timeout, lean system prompt.
"""

import json
import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from config.config import MODEL_FAST
from core.api_client import call_model

_SYSTEM = """\
You are an intent classifier for J.A.R.V.I.S., a personal AI assistant.
Classify the user's latest message into exactly one intent.

INTENTS:
  convo   — Pure conversation or question. Claude replies naturally. No external action needed.
  action  — Execute a command only. A one-word confirmation is sufficient ("Done.", "On it.").
  hybrid  — Execute an action AND give a substantive conversational reply.

ACTION TYPES (required when intent is action or hybrid, use null for convo):
  spotify      — Music: play, pause, queue, skip, volume
  calendar     — View, create, or edit calendar events
  email        — Read, send, or draft emails
  mac_control  — Open/close apps, system volume, screen, lock, sleep
  web_search   — Research, current info, news, lookups
  memory       — Remember or recall something about the user
  mission      — Business command center, goals, missions, domain learning, opportunities

Examples:
  "Play Blinding Lights"              → {"intent":"action",  "action_type":"spotify",     "confidence":0.99}
  "What's on my calendar today?"      → {"intent":"hybrid",  "action_type":"calendar",    "confidence":0.95}
  "Open Safari"                       → {"intent":"action",  "action_type":"mac_control", "confidence":0.99}
  "How are you doing?"                → {"intent":"convo",   "action_type":null,          "confidence":0.98}
  "Play some jazz and tell me about Miles Davis" → {"intent":"hybrid","action_type":"spotify","confidence":0.93}
  "Send John an email saying I'm running late"   → {"intent":"action","action_type":"email","confidence":0.97}
  "Enter mission mode"                → {"intent":"action",  "action_type":"mission",    "confidence":0.97}

Respond with ONLY valid JSON on a single line. No explanation, no markdown.\
"""

_FALLBACK: dict = {"intent": "convo", "action_type": None, "confidence": 0.5}

_VALID_INTENTS = {"convo", "action", "hybrid"}
_VALID_ACTION_TYPES = {
    "spotify", "calendar", "email", "mac_control",
    "web_search", "memory", "mission",
}


def _extract_json(text: str) -> dict:
    """Extract and parse the first JSON object from the response text."""
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError:
        pass
    match = re.search(r'\{[^{}]+\}', text)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass
    return {}


def classify_intent(message: str, history: list[dict] | None = None) -> dict:
    """
    Classify the intent of `message` given recent conversation history.

    Args:
        message: The user's latest input (not yet in history).
        history: Flat message list from conversation.get_history().
                 Only the last 5 turns (10 messages) are sent.

    Returns:
        {"intent": "hybrid", "action_type": "spotify", "confidence": 0.95}
        intent is always one of: "convo", "action", "hybrid"
        action_type is None when intent is "convo"
    """
    context = (history or [])[-10:]
    messages = [*context, {"role": "user", "content": message}]

    try:
        response = call_model(
            messages=messages,
            system=_SYSTEM,
            model=MODEL_FAST,
            max_tokens=100,
            timeout=15.0,
        )
        raw = next((b.text for b in response.content if hasattr(b, "text")), "")
        result = _extract_json(raw)
    except Exception:
        return dict(_FALLBACK)

    intent = str(result.get("intent", "")).lower()
    if intent not in _VALID_INTENTS:
        return dict(_FALLBACK)

    action_type = result.get("action_type")
    if intent == "convo":
        action_type = None
    elif action_type is not None:
        action_type = str(action_type).lower()
        if action_type not in _VALID_ACTION_TYPES:
            action_type = None

    try:
        confidence = float(result.get("confidence", 0.8))
        confidence = max(0.0, min(1.0, confidence))
    except (TypeError, ValueError):
        confidence = 0.8

    return {"intent": intent, "action_type": action_type, "confidence": confidence}
