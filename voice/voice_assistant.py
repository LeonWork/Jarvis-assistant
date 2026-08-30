"""
JARVIS VOICE ASSISTANT
Wake word → record → keyword/intent → route:
  action  → dispatch handler, speak confirmation (Claude in parallel for confirmation)
  convo   → Claude response
  hybrid  → dispatch handler + Claude in parallel

Parallel execution strategy:
  Keyword match  → action + Claude both fire immediately; total = max(action_t, claude_t)
  Non-keyword    → intent + Claude both fire immediately; total = max(intent_t, claude_t)
  Pure action    → keyword short-circuits, no intent API call needed
"""

import os
import sys
import re
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime as _dt, timedelta
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from voice.always_listener import AlwaysListener
from voice.speaker import JarvisSpeaker
from core.jarvis import JarvisBrain
from core.api_client import call_brain, THINKING_OFF
from core.conversation_manager import conversation, build_api_messages
from core.intent_classifier import classify_intent
from core.intent_router import init_router_background, semantic_classify, shadow_compare
from core.conversation_logger import log_user_turn, log_jarvis_turn

# FIDES turn-taint. Guarded exactly as gmail_calendar guards it: a core-import
# problem must never break the voice loop. Without it _new_turn() returns None,
# and fides_check fails open on a None turn — the documented wiring-gap
# behaviour, identical to how this path behaved before turns were threaded.
try:
    from core.turn_taint import TurnTaint as _TurnTaint
except Exception:  # pragma: no cover - defensive
    _TurnTaint = None


def _new_turn():
    """A fresh per-utterance TurnTaint, or None if the module is unavailable."""
    return _TurnTaint() if _TurnTaint is not None else None
from agents.mac_agent import MacAgent, route_mac_command
from tools.action_log import route_action_log_command
from tools import approval_store
from memory.memory import initialize_database
from tools.phrase_learner import (
    add_manual_phrase,
    initialize_phrase_tables,
    resolve_learned_phrase,
    route_phrase_command,
)
from tools.initiative import (
    initialize_initiative_tables,
    initiative_prompt,
    is_acceptance,
    is_rejection,
    mark_initiative,
    maybe_suggest_initiative,
)
from config.config import (
    BRAIN_MODEL_SIMPLE,
    ENABLE_GMAIL, ENABLE_CALENDAR, ENABLE_RESEARCH, MODEL_SIMPLE,
)

# Phrases that indicate Jarvis lacks a capability handler
_GAP_PHRASES = [
    "i don't have access", "i can't", "not something i can",
    "not set up", "i'm not able to", "don't have the ability",
    "can't do that", "not capable", "don't have that capability",
    "not able to", "unable to",
]

# Words that must never be treated as a contact name even when capitalised — they
# show up in waiting/monitoring phrases like "reply to whatever she says next".
PRONOUN_AND_NOISE_WORDS = {
    "whatever", "whenever", "however", "whoever",
    "she", "he", "they", "her", "him", "them",
    "next", "back", "later", "soon", "now",
    "what", "that", "this", "it",
    "says", "said", "sends", "sent", "replies", "replied", "say", "send", "reply",
    "just", "please", "maybe", "also", "and", "or",
}

STOP_COMMANDS = {"stop", "stop talking", "shut up", "quiet", "cancel", "nevermind", "jarvis stop"}

RESUME_PHRASES = [
    "continue", "go on", "keep going", "finish what you were saying",
    "what were you saying", "you were saying", "go ahead", "finish that",
    "what was that", "say that again",
]

# ── Quiet mode intent matching (substring, any match triggers) ────────────
# Flexible: "can you be quiet", "shh", "I need some quiet", "take a break" all work.
QUIET_KEYWORDS = [
    "be quiet", "go quiet", "stop listening", "shut up",
    "go away", "leave me alone", "don't listen",
    "pause yourself", "take a break", "shh",
    "quiet mode", "quiet for",
]
WAKE_KEYWORDS = [
    "back", "wake", "listen", "unmute", "return", "here",
    "need you", "ready", "come back", "i'm back", "online",
    "activate", "hey", "talk to me", "you there",
]

# ── Do-not-disturb intent matching ───────────────────────────────────────
DND_ENABLE_PHRASES  = [
    "ignore background", "people around", "people talking",
    "filter background", "don't listen to others",
]
DND_DISABLE_PHRASES = ["listen normally", "normal mode", "you can listen normally"]

# ── Explicit mode-exit intent ─────────────────────────────────────────────
# Returns Jarvis to idle from ANY sticky mode (learning/business/mission/focus),
# which otherwise have no in-band exit (they're excluded from the 30s auto-reset).
# Phrases were checked against _keyword_classify — all classify as None, so none
# collide with a real command. Deliberately NOT using "business"/"mission" alone
# ("exit business mode" keyword-classifies to 'mission' — the report's collision)
# nor bare "done"/"that's all" (too easily said mid-conversation); these are caught
# EARLY (before routing) so even "exit business mode" is handled as an exit.
EXIT_MODE_PHRASES = [
    "exit mode", "exit this mode", "exit that mode", "exit the mode",
    "exit focus mode", "exit focus", "leave focus mode", "leave focus",
    "exit business mode", "exit mission mode", "exit learning mode",
    "leave this mode", "back to normal", "reset mode", "clear mode",
    "get out of focus", "get out of this mode",
]

# ── Keyword pre-classifier (<1ms, no API call) ────────────────
# Maps action_type → list of keyword patterns. Checked as lowercase substrings.
KEYWORD_ACTIONS: dict[str, list[str]] = {
    "spotify": [
        "play ", "pause", "unpause", "resume", "skip", "stop the music",
        "next song", "previous song", "volume up", "volume down", "shuffle",
        "next track", "previous track", "play something", "play my",
        "what song", "what's playing", "whats playing", "now playing",
        "queue ",
    ],
    "imessage": [
        "message ", "text ", "imessage ", "imessage", "send a message",
        "i meant imessage", "via imessage", "through imessage", "use imessage",
        "read my messages", "read messages from", "what did",
        "reply to", "respond to", "schedule a message",
        "scheduled message", "cancel my message",
        # Scheduled send fallback patterns
        "send in ", "message in ",
        # Broader read patterns
        "last few messages", "recent messages", "show me messages",
        "show messages from", "any messages from", "texts from",
        "show me",
        # Whisper mishearings of "read"
        "reed my messages", "reed messages from",
        "red my messages", "red messages from",
        # Contact-saved confirmation phrasing
        "you do have her contact saved on my contacts",
        "her contact saved", "his contact saved",
        "contact saved on my contacts", "saved in my contacts",
        # Contextual reply / incoming-reply triggers (session-context aware).
        # Kept specific — broad bare words like "answer"/"reply" would misroute
        # ordinary questions; the handler's CONTEXTUAL_REPLY list is broader.
        "answer her", "answer him", "answer them", "answer what",
        "reply to that", "reply to her", "reply to him", "reply to them",
        "respond to her", "respond to him", "respond to them",
        "you read it", "you saw it",
        "she replied", "he replied", "they replied", "replied to",
        "did she reply", "did he reply", "did she respond", "did he respond",
        "what did she say back", "what did he say back", "say back",
        # Wait-for-reply / monitor triggers (handled by WAIT_FOR_REPLY_PATTERNS)
        "reply to whatever", "respond to whatever", "answer whatever",
        "whatever she says", "whatever he says", "whatever they say",
        "let me know when she", "let me know when he", "let me know when they",
        "tell me when she", "tell me when he", "tell me when they",
        "keep me updated on that", "keep me updated", "keep me posted",
        "keep me in the loop", "update me when they reply",
        "wait for her reply", "wait for his reply", "wait for their reply",
        "watch for her reply", "watch for his reply", "keep an eye on it",
        "reply when she", "reply when he", "reply when they",
        "stop watching", "cancel the watch", "cancel watching", "stop the watch",
        # Follow-up "keep me posted" phrasings (handled by KEEP_UPDATED_PHRASES)
        "let me know when", "watch for", "tell me when",
        "notify me when", "alert me when", "text me when",
        "when she texts", "when he texts", "when rika",
        "texts back", "replies back", "keep an eye on",
        "monitor that", "stay on that",
        # Combined "text X and <meta-instruction>" commands
        "and reply to what", "and answer what", "and respond to her",
        "and respond to him", "and answer her", "and answer him",
        "and reply to her", "and reply to him", "and just answer",
        # Bare contact-name triggers for messaging follow-ups
        "rika", "text rika", "message rika", "rika said",
    ],
    "calendar": [
        "what's on my calendar", "what is on my calendar",
        "am i busy", "next meeting", "my schedule", "check my calendar",
        "morning briefing", "daily briefing", "set briefing time",
    ],
    "email": [
        "check my emails", "any emails", "open my emails", "read my emails",
        "check emails", "my inbox",
    ],
    "mac_automation": [
        "save this as", "save this layout", "save my layout",
        "save my current", "save current layout",
        "save it as", "save as my",
        "remember this layout", "remember this as",
        "remember my layout", "store this layout", "keep this layout",
        "apply layout", "apply my layout", "apply my",
        "apply coding", "apply focus", "apply gaming",
        "restore layout", "restore my layout",
        "load layout", "load my layout",
        "go back to my", "switch to my", "use my",
        "clean my desktop", "clean desktop",
        "organize my downloads", "organize downloads",
        "close everything", "close all apps",
        "close everything except",
        "what automations", "list automations",
        "arrange my windows",
        "start my coding", "start my focus", "start my gaming",
        "gaming setup", "gaming mode", "start gaming", "game mode",
        "start my work", "start my morning",
        "start coding", "start my coding setup", "start coding setup",
        "launch my", "begin my", "set up for",
        "coding setup", "set up for coding",
        "from now on when i say", "always do",
        "put safari", "put vscode", "put cursor",
        "put chrome", "put terminal", "put arc",
        "move safari", "move vscode", "move cursor",
        "move chrome", "move terminal",
        "setup where", "setup with",
        "disk space", "how much disk", "check my disk",
        "free disk space", "space on my disk", "space left on my",
    ],
    "mac_control": [
        "open spotify", "open roblox", "open safari", "open chrome",
        "open ", "close ", "take a screenshot", "screenshot",
        "lock screen", "sleep mac", "system info",
        "make a note", "make note", "create a note", "create note",
        "new note", "write a note", "add a note", "note that",
        "note saying", "add to my note", "append to my note",
        "to my note", "to that note", "append ",
        "what am i working on", "what are you seeing",
        "what did i copy", "clipboard",
        "read this page", "summarize this page",
        "summarize what i'm reading", "what's this about",
        "explain this page",
        "i meant to recap", "recap this", "give me a recap", "recap that",
        "open this link", "open this url", "open this page",
    ],
    "web_search": [
        "what's the weather", "whats the weather", "weather today",
        "weather in calgary", "weather outside", "how cold", "how hot",
        "what's it like outside", "do i need a jacket", "is it raining",
        "weather forecast", "temperature outside", "temperature today",
    ],
    "self_code": [
        "fix yourself", "fix your code", "read your logs",
        "debug yourself", "what's broken", "check your logs",
        "add a feature", "learn about", "research ",
        "commit your changes", "push to github",
        "what do you know about", "what did you research", "recall ",
        "test fix", "try it first", "test before commit",
        "revert changes", "undo changes",
        "deep research", "comprehensive research", "exhaustive research",
        "research everything about", "continue deep research",
        "resume research", "continue researching",
        "restart yourself", "restart jarvis", "restart the server",
        "what have you built", "built recently", "recently built",
        "show me your builds", "what did you build",
        "what phrases have you fixed", "what have you learned recently",
        "what have you fixed", "phrases you've fixed", "phrases you fixed",
        "auto fixes", "auto-fixes",
        "give yourself access", "can you give yourself access to it",
        "grant yourself access", "give yourself the ability",
    ],
    "workflow": [
        "run my ", "what workflows", "list workflows",
        "create a workflow", "automate ",
        "schedule my ", "schedule workflow",
    ],
    "mission": [
        "mission mode", "mission control", "business command center",
        "business mode", "money mode", "business status", "mission status",
        "operator briefing", "daily operator", "daily money move",
        "money move", "approve proposal", "reject proposal",
        "what are my missions", "show missions", "list missions",
        "next move", "new mission", "create mission", "add mission",
        "make me a mission", "make a mission", "build me a mission",
        "track opportunity", "add opportunity", "track idea", "add idea",
        "learn ", "study ",
    ],
    "focus": [
        "focus timer", "pomodoro", "focus session",
        "start a focus", "start focus", "focus for",
        "work for ", "concentrate for",
        "stop focus timer", "cancel focus", "end focus",
    ],
    "browser": [
        "go to ", "browse to ", "navigate to ", "pull up ", "bring up ",
        "open the website", "open website", "open browser", "open the browser",
        "in the browser", "in chrome go", "close the browser", "close browser",
        "search for", "click on", "click the", "scroll down the page",
        "scroll up the page", "fill out the form", "fill the form",
        "read the page", "what's on the page", "whats on the page",
        "book ", "order ", "reserve ",
    ],
    "vision": [
        "do this on my screen", "do that on my screen",
        "handle this for me", "do this for me", "fill this out",
        "click this on screen", "take over my screen", "control my screen",
        "operate my screen",
    ],
    "macro": [
        "start recording", "stop recording", "record a macro", "record my actions",
        "run my ", "run macro", "play the macro", "replay macro",
        "what macros", "list macros", "list my macros", "show my macros",
        "delete my macro",
    ],
    "accessibility": [
        # Editor / IDE introspection (Cursor, VS Code) — read state via AX tree.
        "what file is open", "what file's open", "which file is open",
        "what file am i editing",
        "read the editor", "what's in the editor", "whats in the editor",
        "read the code",
        "get selected text", "what's selected", "whats selected",
        "read the selection", "what did i select",
        "what's in the terminal", "whats in the terminal",
        "read terminal output", "read the terminal", "terminal output",
        "command palette", "run command palette",
    ],
}


def _keyword_classify(command: str) -> str | None:
    """
    Return action_type if command matches a keyword pattern, else None.
    O(n) substring scan; completes in <1ms for any realistic input.
    """
    lower = command.lower()
    # Scheduled iMessage/text commands must be caught before the generic keyword
    # scan, otherwise "message X in 5 minutes" can fall through to intent API.
    if re.search(
        r'\b(?:send\s+\w+\s+a\s+)?(?:message|text|imessage)\b.+\b(?:in\s+\d+\s+(?:minute|hour|min|hr)|at\s+\d+(?::\d+)?\s*(?:am|pm))\b',
        lower,
    ):
        return "imessage"
    # Bare "send <name> <body> in N min / at TIME" — no "message/text" noun, just
    # the verb "send" + a schedule expression. Without this, "send Mom I'll be
    # late in 2 minutes" returns None here, falls through to the intent API, and
    # gets mis-classified as an email action (confirmed). Excluded when the
    # command is explicitly email/calendar so real scheduled email/invites still
    # route correctly.
    if (re.search(r'\b(?:in\s+\d+\s+(?:minute|hour|min|hr)s?|at\s+\d+(?::\d+)?\s*(?:am|pm))\b', lower)
            and re.search(r'\bsend\b', lower)
            and not any(w in lower for w in ("email", "e-mail", "gmail", "calendar",
                                             "invite", "event", "meeting", "reminder"))):
        return "imessage"
    # "send [name] a message/text" → always iMessage regardless of name
    if re.search(r'\bsend\s+\w+\s+a\s+message\b', lower):
        return "imessage"
    if re.search(r'\bsend\s+\w+\s+a\s+text\b', lower):
        return "imessage"
    # "[name] replied", "did [name] reply", "did she respond" → check their reply
    if re.search(r'\b\w+\s+replied\b', lower) or \
       re.search(r'\bdid\s+\w+\s+(?:reply|respond)\b', lower):
        return "imessage"
    # Wait-for-reply with a name (pronoun variants are in KEYWORD_ACTIONS):
    # "wait for Rika's reply", "let me know when Rika replies", "watch for Rika's text"
    if re.search(r"\bwait for (?:[\w']+\s+)?(?:to\s+)?(?:repl|respond|text)\b", lower) or \
       re.search(r"\b(?:let me know|tell me|notify me)\s+(?:the\s+\w+\s+|when\s+)[\w']+\s*(?:repl|respond|text|writes|messages)", lower) or \
       re.search(r"\bwatch for [\w']+(?:'s)?\s+(?:repl|respond|text|message)", lower):
        return "imessage"
    if any(p in lower for p in [
        "mission mode", "mission control", "business command center",
        "business mode", "money mode", "business status", "mission status",
    ]):
        return "mission"
    if re.match(r'\s*(?:learn|study)\b', lower):
        return "mission"
    # Macro record/replay must beat the generic "run my " workflow pattern.
    if any(p in lower for p in ["start recording", "stop recording",
                                "record a macro", "record my actions"]):
        return "macro"
    if "macro" in lower and re.search(r'\b(?:record|run|play|replay|delete|list|show|what)\b', lower):
        return "macro"
    # On-screen vision tasks — but NOT screen-awareness questions ("what's on my screen").
    if not lower.lstrip().startswith(("what", "whats", "what's")) and any(p in lower for p in [
        "do this on my screen", "do that on my screen", "handle this for me",
        "do this for me", "fill this out", "take over my screen",
        "control my screen", "operate my screen",
    ]):
        return "vision"
    # Accessibility — read/control a specific Mac app (Cursor, VS Code, Notion,
    # Slack, Discord, Arc) via the AX tree. Must beat browser's "click" and
    # mac_control's "open " whenever an app context like "in cursor" is present,
    # plus the editor/terminal-introspection phrases.
    if (any(p in lower for p in [
                "what file is open", "what file's open", "which file is open",
                "what file am i editing",
                "read the editor", "what's in the editor", "whats in the editor",
                "read the code",
                "get selected text", "what's selected", "whats selected",
                "read the selection", "what did i select",
                "what's in the terminal", "whats in the terminal",
                "read terminal output", "read the terminal", "terminal output",
                "command palette",
            ])
            or re.search(r'\brun command .+ in (?:cursor|vs ?code|code)\b', lower)
            or re.search(r'\bopen .+ in (?:cursor|vs ?code|code)\b', lower)
            or re.search(
                r'\b(?:click|type|describe|what\'?s in|what is in|whats in|read)\b.+\bin '
                r'(?:cursor|vs ?code|vscode|notion|slack|discord|arc)\b', lower)
            or re.search(
                r"\b(?:what'?s in|what is in|whats in|read|describe)\s+(?:the\s+)?"
                r"(?:cursor|vs ?code|vscode|notion|slack|discord|arc)\b", lower)):
        return "accessibility"
    # Browser navigation/search — explicit web verbs beat mac_control's app "open ".
    if (re.search(r'\b(?:go to|browse to|navigate to|pull up|bring up)\s+\S', lower)
            or re.search(r'\bopen (?:the )?(?:website|browser)\b', lower)
            or "in the browser" in lower or "close the browser" in lower
            or "close browser" in lower
            or re.search(r'\bsearch\s+(?:for\s+)?.+\bon\s+\w', lower)
            or re.search(r'\bclick (?:on |the )', lower)):
        return "browser"
    # Email state changes ("archive that", "mark it as read/unread", "clean up my
    # inbox") → the gmail.modify handler. Caught BEFORE the commitment block,
    # whose bare \bmark\b would otherwise hijack "mark ... as read". "archive" is
    # email-only in this app, so it routes on its own; "mark" needs an email cue
    # (email/inbox/newsletter word, or a word-boundary read/unread so "already"
    # and "thread" don't false-match).
    _email_modify = (
        "archive" in lower
        or any(p in lower for p in ("clean up my inbox", "clean out my inbox",
                                    "clean up my email"))
        or ("mark" in lower
            and (any(w in lower for w in ("email", "emails", "inbox", "mail",
                                          "newsletter", "newsletters", "promo",
                                          "promotional"))
                 or re.search(r"\b(?:read|unread)\b", lower)))
    )
    if _email_modify:
        return "email"
    # Commitments / accountability — explicit management & query phrases. Kept
    # specific (and ahead of the generic scan) so "show my goals" / "drop the
    # report" don't get hijacked by broader patterns. Statements like "I'll do X"
    # are NOT routed here — those are caught passively after the normal response.
    _commit_excl = any(w in lower for w in (
        "message", "text", "imessage", "watch", "timer", "alarm", "reminder",
        "subscription", "the music", "song", "playback", "recording",
    ))
    _commit_explicit = any(p in lower for p in (
        "my commitment", "my commitments", "my goals", "what have i committed",
        "what did i commit", "committed to", "review my commitment",
        "add commitment", "log commitment", "remind me to",
        "don't let me forget to", "dont let me forget to",
    ))
    _commit_manage = not _commit_excl and (
        re.search(r"\bsnooze\b", lower)
        or re.search(r"\b(?:mark|finished|done with|completed|checked off)\b", lower)
        or re.search(r"\b(?:drop|forget about|cancel)\b\s+\w", lower)
    )
    if _commit_explicit or _commit_manage:
        return "commitment"

    for action_type, patterns in KEYWORD_ACTIONS.items():
        for pattern in patterns:
            if pattern in lower:
                return action_type
    return None


def _should_skip_gap_detector(command: str, action_type: str) -> bool:
    """True when the self-coder's capability-gap detector must NOT fire.

    Messaging and known-domain commands routinely fall through to Claude during
    routing (a contact miss, a not-yet-wired phrase), and Claude often answers
    "I can't…" — which previously tripped the gap detector and let the self-coder
    autonomously edit source files mid-session. The gap detector should only fire
    for genuinely unknown, non-domain commands.

    Note: whole-word matching is used deliberately — substring matching on "he"/
    "she" would match inside "the"/"where" and skip on nearly everything.
    """
    lower = command.lower()
    if re.search(
        r'\b(?:message|messages|text|texts|imessage|send|sent|reply|replied|replies|'
        r'respond|responds|said|says|chat|dm|instagram|contact|contacts|phone|'
        r'number|she|he|her|him|they|them|wait|watch|watching|monitor|monitoring|'
        r'rika)\b',
        lower,
    ):
        return True
    known_domains = {
        "imessage", "instagram", "spotify", "calendar", "email",
        "mac_control", "mac_automation", "mission", "workflow",
        "focus", "self_code", "web_search", "browser", "vision", "macro",
        "accessibility",
    }
    if action_type in known_domains:
        return True
    if _keyword_classify(command) is not None:
        return True
    return False


def _voice_action_response(raw: str) -> str:
    """Sanitise an action handler's return string for direct voice playback."""
    if not raw or not raw.strip():
        return "Done."
    text = re.sub(r'\*+', '', raw)
    text = re.sub(r'#+\s*', '', text)
    text = re.sub(r'```[\s\S]*?```', '', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    text = re.sub(r'\s+', ' ', text).strip()
    sentences = re.split(r'(?<=[.!?])\s+', text)
    if len(sentences) > 20:
        text = ' '.join(sentences[:20])
    return text or "Done."


import time as _time

def _log_jarvis(session_id, message, t0, model, intent):
    proc_ms = int((_time.time() - t0) * 1000) if t0 else None
    log_jarvis_turn(session_id, message, proc_ms, model, intent)


# Duplicate-suppression window, shared by the UI gate in _emit_ui and the spoken
# bare-wake ack. These were separate once: the UI deduped and the audio did not,
# so two "Jarvis." utterances 4.3s apart showed one "Yeah?" on screen but spoke
# two. One constant keeps the two channels from drifting apart again.
UI_DEDUP_SECONDS = 5.0

INSTANT_MAP = {
    "what time":       lambda: f"It's {_dt.now().strftime('%I:%M %p')}.",
    "what's the time": lambda: f"It's {_dt.now().strftime('%I:%M %p')}.",
    "current time":    lambda: f"It's {_dt.now().strftime('%I:%M %p')}.",
    "today's date":    lambda: f"{_dt.now().strftime('%B %d, %Y')}.",
    "what's today's":  lambda: f"{_dt.now().strftime('%A, %B %d, %Y')}.",
    "what date":       lambda: f"{_dt.now().strftime('%B %d, %Y')}.",
    "what day":        lambda: f"{_dt.now().strftime('%A, %B %d')}.",
    "what's today":    lambda: f"{_dt.now().strftime('%A, %B %d')}.",
    "what year":       lambda: str(_dt.now().year) + ".",
}

# Track how many responses since startup for normalisation logging
_response_count = 0


class VoiceAssistant:
    def __init__(self, control_agent=None):
        initialize_database()
        initialize_phrase_tables()
        initialize_initiative_tables()
        self.brain    = JarvisBrain()
        self.mac      = MacAgent()
        # ── Voice pipeline selection (P5 cutover) ─────────────────────────────
        # JARVIS_LOCAL_VOICE=1 → fully-local pipeline (Moonshine STT + Silero VAD +
        # smart-turn + Kokoro TTS + local barge-in), everything in-process, no
        # network STT/TTS. Default (unset/0) → the Deepgram/ElevenLabs cloud path.
        # LocalListener/LocalSpeaker are drop-ins for AlwaysListener/JarvisSpeaker
        # (LocalListener subclasses AlwaysListener so all routing is inherited
        # verbatim; LocalSpeaker subclasses JarvisSpeaker).
        #
        # ⚠️ STATE (2026-07-25): The active production path is the CLOUD path
        # (Deepgram STT + ElevenLabs TTS), JARVIS_LOCAL_VOICE=0. The local
        # pipeline was fully built (P1–P5), shipped, and *worked* live, but was
        # reverted — permanently, no near-term re-attempt — after two real bugs
        # surfaced during live testing:
        #   1. Output sample-rate mismatch corrupting audio (24k Kokoro synth vs
        #      48k device) — FOUND AND FIXED (see local_speaker.py resampling).
        #   2. Moonshine STT greedy-decode repetition loop on trailing audio
        #      (e.g. "it's it's it's it's") — DIAGNOSED, NOT FIXED at revert time.
        # All local-voice code (local_listener.py, local_speaker.py,
        # local_voice.py, barge_in.py, silero_vad.py, thread_watch.py, and the
        # speaker_id.py speaker-recognition work) is deliberately LEFT IN PLACE,
        # inert, in case of a future re-attempt. Do NOT treat it as dead code to
        # prune, and do NOT treat its known follow-ups (stray Deepgram client log
        # line, unported filler-ACK/silence-mask) as live bugs — they are dormant
        # with the cloud path active. Flip JARVIS_LOCAL_VOICE=1 to re-enter it.
        if os.getenv("JARVIS_LOCAL_VOICE", "0").strip().lower() in ("1", "true", "yes", "on"):
            from voice.local_speaker import LocalSpeaker
            from voice.local_listener import LocalListener
            print("🎙️  Voice pipeline: LOCAL (Moonshine + Kokoro) — JARVIS_LOCAL_VOICE=1")
            self.speaker  = LocalSpeaker()
            self.listener = LocalListener()
        else:
            self.speaker  = JarvisSpeaker()
            self.listener = AlwaysListener()
        # Speaker opens the conversational window when it finishes talking.
        self.speaker.listener = self.listener

        # Optional hook: the web server sets this so spoken commands and replies
        # are mirrored to the UI chat. Signature: ui_emit(role, text).
        self.ui_emit = None

        # Optional hook: set by server.py to push live voice/VAD state
        # (idle/listening/thinking/speaking) to UI clients for the orb.
        # Signature: ui_state(state: str, volume: float | None = None).
        self.ui_state = None

        # Optional hook: set by server.py to push mode changes to UI clients.
        # Signature: server_set_mode(mode: str, context: dict).
        self.server_set_mode = None

        # True while on_command() is executing (API call + TTS). AlwaysListener
        # checks this to block window-based ambient commands during long searches.
        self.processing = False

        # Warm the semantic intent router off-thread (~2s ONNX model load);
        # until ready semantic_classify() returns None and routing is unchanged.
        init_router_background()

        self.spotify        = None
        self.gmail          = None
        self.calendar       = None
        self.research       = None
        self.mac_controller = None
        self.self_coder     = None
        self.workflow_engine = None
        self.mission_manager = None
        # web/server.py injects its shared instance. Standalone voice mode creates
        # one after its screen-control drivers are ready below.
        self.control_agent = control_agent
        # ── Unified pending-action gate (ONE slot for every kind) ─────────────
        # Holds the currently-armed pending action: message sends (imessage /
        # gmail_reply / instagram / gmail) AND the non-send kinds folded in by
        # the Part-1 generalization (vision_resume / initiative_accept /
        # bulk_archive / bulk_app_close / pattern_gap_teach / contact_lookup).
        # Staged via _stage_pending_message (sends) or _stage_pending_action
        # (non-send, with same-kind collision guard); dispatched by
        # _pending_message_check; expired by the shared TTL.
        #
        # The slot is now PERSISTED in tools.approval_store (jarvis.db): multiple
        # different-kind actions coexist, each with its own TTL/turn counter, and
        # there's a queryable history. `_pending_message` is a read-only compat
        # property over the store's LIFO focus (most-recently-staged pending row),
        # so every external reader (web/server.py, the voice gate) is unchanged.
        # Assigning `self._pending_message = None` resolves that focus row.
        self._pending_message_content_request = False  # waiting for user to supply message body
        self._pending_message_content_contact = None   # contact stored while waiting for body
        self._last_message_thread: dict | None = None  # {contact, messages, t} for "show me" re-emit
        self._active_imessage_contact: str | None = None  # last person messaged/read this session
        self._watching_for_reply: str | None = None  # contact we're told to watch for a reply from
        self._active_reply_watcher = None  # stop Event for the running reply watcher, if any
        self._last_emit: dict = {"content": "", "t": 0.0}  # _emit_ui dedup gate
        self._last_ack: float = 0.0  # bare-wake ack dedup gate (audio side)
        # iMessage thread card stashed by _handle_imessage; emitted exactly once by
        # the caller (voice pipeline or websocket) so it's never displayed twice.
        self._pending_thread_card: str | None = None
        # Separate, deliberately-NOT-folded gates (assessed safe in the report):
        # proactive alerts already carry a 30s TTL + non-destructive payload.
        self._pending_proactive: dict | None = None  # {on_accept, expires} from a proactive voice alert
        self._awaiting_followup: dict | None = None  # {key, ctx, expires} "Shall I…" offer awaiting yes/no
        self._followup_depth: int = 0  # chaining guard — never offer twice in a row
        self._commitment_review: dict | None = None  # 9pm debrief review state machine
        self._focus_timer_cancel = threading.Event()
        self._interrupted_response: str | None = None  # last spoken response, cleared on new command
        self.cough_detector = None
        self.screen_watcher = None
        self.mac_automations = None

        try:
            from agents.mac_controller import MacController
            self.mac_controller = MacController()
        except Exception as e:
            print(f"[DBG VA] MacController init failed: {e}")

        try:
            from tools.spotify import JarvisSpotify
            sp = JarvisSpotify()
            if sp.connected:
                self.spotify = sp
        except Exception:
            pass

        if ENABLE_GMAIL or ENABLE_CALENDAR:
            try:
                from tools.gmail_calendar import JarvisGmail, JarvisCalendar
                if ENABLE_GMAIL:    self.gmail    = JarvisGmail()
                if ENABLE_CALENDAR: self.calendar = JarvisCalendar()
            except Exception as e:
                import traceback
                print(f"[DBG VA] Gmail/Calendar init failed: {e}")
                traceback.print_exc()

        if ENABLE_RESEARCH:
            try:
                from tools.research import JarvisResearch
                self.research = JarvisResearch()
                self.brain.set_research(self.research)
            except Exception:
                pass

        try:
            from tools.imessage import set_notify_hook
            def _imsg_notify(text: str):
                try:
                    gid = self.speaker.reset()
                    self.speaker.speak(text, gen_id=gid)
                except Exception:
                    pass
            set_notify_hook(_imsg_notify)
        except Exception as e:
            print(f"[DBG VA] iMessage notify hook failed: {e}")

        try:
            from agents.self_coder import SelfCoder
            self.self_coder = SelfCoder()
            print("✅ Self-coder agent ready")
        except Exception as e:
            print(f"[DBG VA] SelfCoder init failed: {e}")

        try:
            from tools.workflows import WorkflowEngine
            def _wf_notify(text: str):
                try:
                    gid = self.speaker.reset()
                    self.speaker.speak(text, gen_id=gid)
                except Exception:
                    pass
                self._emit_ui("jarvis", text)
            self.workflow_engine = WorkflowEngine(
                gmail=self.gmail,
                calendar=self.calendar,
                research=self.research,
                notify_fn=_wf_notify,
            )
            print("✅ Workflow engine ready")
        except Exception as e:
            print(f"[DBG VA] WorkflowEngine init failed: {e}")

        try:
            from tools.missions import MissionManager
            self.mission_manager = MissionManager(research=self.research)
            print("✅ Mission manager ready")
        except Exception as e:
            print(f"[DBG VA] MissionManager init failed: {e}")

        try:
            from tools.cough_detector import CoughDetector
            self.cough_detector = CoughDetector()
            if self.cough_detector.start():
                self.listener._cough_detector = self.cough_detector
                self.listener._resume_callback = self._on_cough_resume
        except Exception as e:
            print(f"[DBG VA] CoughDetector init failed: {e}")

        try:
            from tools.screen_watcher import ScreenWatcher
            self.screen_watcher = ScreenWatcher(
                mac_controller=self.mac_controller,
                voice_ui_emit=self._emit_ui,
            )
            self.screen_watcher.start()
            self.screen_watcher.speaker = self.speaker
            print("✅ Screen watcher started")
        except Exception as e:
            self.screen_watcher = None
            print(f"[DBG VA] ScreenWatcher init failed: {e}")

        try:
            from tools.mac_automations import MacAutomationEngine
            self.mac_automations = MacAutomationEngine(
                mac_controller=self.mac_controller,
                screen_watcher=self.screen_watcher,
            )
            print("✅ Mac automation engine ready")
        except Exception as e:
            self.mac_automations = None
            print(f"[DBG VA] MacAutomations init failed: {e}")

        # ── Browser agent (Playwright), vision control loop, macro recorder ──
        self.browser_agent = None
        self.vision_control = None
        self.macro_recorder = None
        try:
            from tools.browser_agent import BrowserAgent
            self.browser_agent = BrowserAgent()
            print(f"✅ Browser agent ready (playwright: {self.browser_agent.available})")
        except Exception as e:
            print(f"[DBG VA] BrowserAgent init failed: {e}")
        try:
            # Prefer the GPT-first Computer Use loop; fall back to legacy vision control.
            from tools.computer_use_control import ComputerUseControl
            self.vision_control = ComputerUseControl()
            print(f"✅ Computer Use control ready (pyautogui: {self.vision_control.available})")
        except Exception as e:
            print(f"[DBG VA] ComputerUseControl init failed ({e}), trying legacy VisionControl")
            try:
                from tools.vision_control import VisionControl
                self.vision_control = VisionControl()
                print(f"✅ Vision control ready (pyautogui: {self.vision_control.available})")
            except Exception as e2:
                print(f"[DBG VA] VisionControl init also failed: {e2}")
        try:
            from tools.macro_recorder import MacroRecorder
            self.macro_recorder = MacroRecorder()
            print(f"✅ Macro recorder ready (capture: {self.macro_recorder.available})")
        except Exception as e:
            print(f"[DBG VA] MacroRecorder init failed: {e}")

        # ── Accessibility control (AXUIElement — full Mac app control) ──
        self.accessibility_control = None
        try:
            from tools.accessibility_control import AccessibilityControl
            # Inject the already-built unified vision driver so perform_action's
            # deep-fallback and the ui_action router share ONE screen driver
            # instance (consistent resume/cancel state), not two.
            self.accessibility_control = AccessibilityControl(vision=self.vision_control)
            print(f"✅ Accessibility control ready (AX: {self.accessibility_control.available})")
        except Exception as e:
            print(f"[DBG VA] AccessibilityControl init failed: {e}")
        # Let the screen watcher inject the frontmost editor's AX tree into context.
        if self.screen_watcher is not None and self.accessibility_control is not None:
            self.screen_watcher.accessibility = self.accessibility_control

        # Give arbitrary spoken actions the same compositional planner as web chat.
        # Both interfaces reuse the same visual and Accessibility drivers.
        if self.control_agent is None:
            try:
                from agents.control_agent import ControlAgent
                self.control_agent = ControlAgent(
                    mac=self.mac,
                    mac_controller=self.mac_controller,
                    accessibility=self.accessibility_control,
                    vision=self.vision_control,
                )
            except Exception as e:
                print(f"[DBG VA] ControlAgent init failed: {e}")
        else:
            if self.accessibility_control is not None:
                self.control_agent.accessibility = self.accessibility_control
            if self.vision_control is not None:
                self.control_agent.vision = self.vision_control
        if self.control_agent is not None:
            print("✅ Unified GPT-first control agent ready for voice")

        print("🎙️  Voice assistant ready")

    def start(self):
        print("Always listening — say 'Jarvis' anytime.")
        self.listener.start(self.on_command, speaker=self.speaker)
        try:
            while True:
                time.sleep(0.1)
        except KeyboardInterrupt:
            print("\nVoice assistant stopped.")
            self.listener.stop()

    # ── Command handler ───────────────────────────────────────

    def _emit_ui(self, role: str, text: str):
        """Mirror a spoken command/reply to the web UI (no-op if unset)."""
        if self.ui_emit and text and text.strip():
            # Final dedup gate: even if both pipelines (voice + websocket) call
            # _emit_ui with identical jarvis content within 5s — e.g. the same
            # thread card from a command the orb and the mic both heard — only the
            # first goes through. Scoped to jarvis so repeated user inputs aren't lost.
            if role == "jarvis":
                now = time.time()
                if (text == self._last_emit["content"]
                        and now - self._last_emit["t"] < UI_DEDUP_SECONDS):
                    print(f"[DBG VA] _emit_ui dedup suppressed: {text[:40]!r}")
                    return
                self._last_emit["content"] = text
                self._last_emit["t"] = now
            try:
                self.ui_emit(role, text)
            except Exception as e:
                print(f"[DBG VA] ui_emit failed: {e}")

    def _emit_pending_thread_card(self) -> bool:
        """Emit the iMessage thread card stashed by _handle_imessage exactly once,
        then clear it. Single source of truth for thread display: both the voice
        pipeline and the websocket handler call this after _handle_imessage, and
        the _emit_ui dedup gate drops the duplicate if both fire for one utterance.
        Returns True if a card was stashed (so the caller can skip its own emit)."""
        card = self._pending_thread_card
        self._pending_thread_card = None
        if card:
            self._emit_ui("jarvis", card)
            return True
        return False

    def _emit_state(self, state: str, volume: float | None = None):
        """Best-effort push of the live voice/VAD state to the UI orb."""
        if self.ui_state:
            try:
                self.ui_state(state, volume)
            except Exception:
                pass

    def on_command(self, command: str, t0: float = 0.0):
        global _response_count
        # FIDES turn boundary for the voice surface: one utterance = one turn.
        # Deliberately a LOCAL threaded by parameter, never instance state — the
        # voice listener thread, the /ws executor pool and the background
        # monitor/proactive threads all share this one VoiceAssistant, so an
        # attribute would let two concurrent turns share a slot (and let a
        # background send read someone else's taint). This mirrors how
        # gmail_calendar / workflows / control_agent each scope their turn.
        # contextvars are not an option: verified that a ContextVar set on the
        # event loop is NOT visible inside run_in_executor (Python 3.13.7).
        turn = _new_turn()
        self.processing = True
        # A non-empty command means we're about to process → thinking. A bare
        # wake word (empty command) means we heard the wake word and are waiting
        # for the actual request → listening. The speaker emits speaking/idle
        # around TTS; the finally below returns the orb to idle.
        self._emit_state("thinking" if command.strip() else "listening")
        try:
          self._on_command_inner(command, t0, turn=turn)
        finally:
            self.processing = False
            self._emit_state("idle")

    def _on_command_inner(self, command: str, t0: float = 0.0, turn=None):
        global _response_count
        t_cmd_start = time.time()
        print(f"[DBG VA] on_command() called: {command!r}  t0={t0:.3f}")
        lower = command.lower().strip()

        # Every user-initiated command resets the follow-up chaining depth, so the
        # next info action is free to offer again. (A follow-up *execution* bumps
        # this back up before it can re-offer — see _execute_followup.)
        self._followup_depth = 0

        # ── Commitment debrief review (one-by-one walk-through) ───────────────
        if self._commitment_review:
            if self._commitment_review_step(command, t0):
                return

        # ── "Shall I…" confirmation window (must precede all classification) ──
        # If a follow-up offer is live, the next utterance is interpreted as a
        # yes/no first. Anything else clears the offer and falls through to normal
        # processing so the new command isn't lost.
        if self._awaiting_followup:
            handled = self._followup_confirm_check(command, t0, turn=turn)
            if handled:
                return

        # ── Cough resume: re-speak what was interrupted by a cough ───────────
        if self._interrupted_response and any(p in lower for p in RESUME_PHRASES):
            resp = self._interrupted_response
            self._interrupted_response = None
            gen_id = self.speaker.reset()
            self._emit_ui("jarvis", resp)
            self.speaker.speak(resp, gen_id=gen_id)
            return

        # New real command — clear any stale interrupted response
        self._interrupted_response = None

        # ── Quiet mode wake trigger (deactivate) ─────────────────────────────
        # The listener only lets "jarvis" utterances through when quiet_mode is True,
        # so any on_command() call while quiet_mode is True means the user addressed
        # Jarvis — deactivate quiet mode, then continue processing the command.
        # Exception: if quiet_mode was set by the UI mute button (ui_muted=True),
        # never auto-reset it — only the UI toggle may clear it.
        if self.listener.quiet_mode and not self.listener.ui_muted:
            self.listener.quiet_mode = False
            print("[DBG VA] Quiet mode deactivated")
            # Pure wake phrase (no real command attached) → ack and return.
            # Use substring matching so "wake up", "I'm back", etc. all work.
            if not lower or any(kw in lower for kw in WAKE_KEYWORDS):
                gen_id = self.speaker.reset()
                self._emit_ui("jarvis", "Back online.")
                self.speaker.speak("Back online.", gen_id=gen_id)
                return
            # Otherwise fall through and process the actual command

        # ── Quiet mode activate ───────────────────────────────────────────────
        if any(kw in lower for kw in QUIET_KEYWORDS):
            self.listener.quiet_mode = True
            self.speaker.stop()
            gen_id = self.speaker.reset()
            msg = "Going quiet. Say 'Jarvis, I need you' when you're ready."
            self._emit_ui("jarvis", msg)
            self.speaker.speak(msg, gen_id=gen_id)
            return

        # ── Do-not-disturb ────────────────────────────────────────────────────
        if any(kw in lower for kw in DND_ENABLE_PHRASES):
            self.listener.do_not_disturb = True
            gen_id = self.speaker.reset()
            msg = "Got it, I'll only respond when you address me directly."
            self._emit_ui("jarvis", msg)
            self.speaker.speak(msg, gen_id=gen_id)
            return

        if any(kw in lower for kw in DND_DISABLE_PHRASES):
            self.listener.do_not_disturb = False
            gen_id = self.speaker.reset()
            msg = "Back to normal mode."
            self._emit_ui("jarvis", msg)
            self.speaker.speak(msg, gen_id=gen_id)
            return

        # ── Explicit mode exit (learning/business/mission/focus → idle) ─────────
        # Caught here, BEFORE routing, so "exit business mode" (which keyword-
        # classifies to 'mission') doesn't re-enter the mode it's trying to leave.
        if any(p in lower for p in EXIT_MODE_PHRASES):
            msg = self._handle_exit_mode()
            gen_id = self.speaker.reset()
            self._emit_ui("jarvis", msg)
            self.speaker.speak(msg, gen_id=gen_id)
            return

        # ── Wit calibration ("tone it down" / "be more yourself") ───────────────
        wit_msg = self._handle_wit_command(lower)
        if wit_msg is not None:
            gen_id = self.speaker.reset()
            self._emit_ui("user", command)
            self._emit_ui("jarvis", wit_msg)
            self.speaker.speak(wit_msg, gen_id=gen_id)
            return

        # ── "What's pending?" query (read-only; before the gate) ─────────────────
        # A bare status question must not be swallowed by the gate as an unrelated
        # turn — answer it directly from the approval store.
        if self._is_pending_query(lower):
            readout = self._pending_status_readout()
            gen_id = self.speaker.reset()
            self._emit_ui("user", command)
            self._emit_ui("jarvis", readout)
            self.speaker.speak(readout, gen_id=gen_id)
            return

        # ── "What was approved?" history query (read-only; before the gate) ──────
        if self._is_history_query(lower):
            readout = self._approval_history_readout(lower)
            gen_id = self.speaker.reset()
            self._emit_ui("user", command)
            self._emit_ui("jarvis", readout)
            self.speaker.speak(readout, gen_id=gen_id)
            return

        # ── Unified pending-action gate (before STOP so "cancel" works) ──────────
        # ONE slot now carries every pending kind: message sends, the destructive
        # confirms (vision_resume / initiative_accept / bulk_archive /
        # bulk_app_close) and the stateful prompts (pattern_gap_teach /
        # contact_lookup). _pending_message_check dispatches by kind; here we just
        # tag the UI/log with the kind's model. (Proactive alerts keep their own
        # separate 30s-TTL gate below — safe payload, out of this primitive.)
        if self._pending_message:
            _pk = (self._pending_message.get("kind")
                   or self._pending_message.get("platform") or "imessage")
            _pspec = self._pending_action_spec(_pk)
            _pmodel = _pspec.get("model", "imessage") if _pspec else "imessage"
            pending_result = self._pending_message_check(command)
            if pending_result is not None:
                self._emit_ui("user", command)
                self._emit_pending_thread_card()  # single card emit, if a thread was read
                self._emit_ui("jarvis", pending_result)
                _pgen = self.speaker.reset()
                _psess = conversation.session_id
                log_user_turn(_psess, command)
                def _on_start_pend(r=pending_result, m=_pmodel):
                    _log_jarvis(_psess, r, t0, None, m)
                self.speaker.speak(pending_result, gen_id=_pgen, on_audio_start=_on_start_pend)
                conversation.add_user_message(command)
                conversation.add_assistant_message(pending_result)
                return

        # ── Proactive alert follow-up ("Shall I read it?" → yes/no <30s) ──────
        if self._pending_proactive:
            followup_result = self._proactive_followup_check(command)
            if followup_result is not None:
                self._emit_ui("user", command)
                self._emit_ui("jarvis", followup_result)
                _pg = self.speaker.reset()
                _psess = conversation.session_id
                log_user_turn(_psess, command)
                def _on_start_proactive(r=followup_result):
                    _log_jarvis(_psess, r, t0, None, "proactive")
                self.speaker.speak(followup_result, gen_id=_pg, on_audio_start=_on_start_proactive)
                conversation.add_user_message(command)
                conversation.add_assistant_message(followup_result)
                return

        # ── Pending on-screen vision task awaiting "go ahead"/"stop" ──────────
        if (self.vision_control is not None
                and getattr(self.vision_control, "_pending", None) is not None):
            vis_result = self._handle_vision(command)
            if vis_result is not None:
                self._emit_ui("user", command)
                self._emit_ui("jarvis", vis_result)
                _vg = self.speaker.reset()
                _vsess = conversation.session_id
                log_user_turn(_vsess, command)
                def _on_start_vis(r=vis_result):
                    _log_jarvis(_vsess, r, t0, None, "vision")
                self.speaker.speak(vis_result, gen_id=_vg, on_audio_start=_on_start_vis)
                conversation.add_user_message(command)
                conversation.add_assistant_message(vis_result)
                return

        # ── STOP: kill TTS immediately ────────────────────────────────────────
        if lower in STOP_COMMANDS:
            self.speaker.stop()
            return

        # Bare wake word ("Jarvis" alone) → quick acknowledgement, no API call.
        if not lower:
            # Dedup the ack on the AUDIO side too, not just the UI side. The
            # command queue is serialised and speak() blocks, so a second ack
            # never overlaps the first — it queues up behind it and Jarvis says
            # "Yeah?" twice for one attempt to get his attention. Same window as
            # _emit_ui so the spoken and displayed transcripts always agree.
            now = time.time()
            if now - self._last_ack < UI_DEDUP_SECONDS:
                print("[DBG VA] bare-wake ack dedup suppressed")
                return
            self._last_ack = now
            ack = "Yeah?"
            gen_id = self.speaker.reset()
            self._emit_ui("jarvis", ack)
            self.speaker.speak(ack, gen_id=gen_id)
            return

        # Manual phrase teaching: "when I say 'x', I mean 'y'."
        phrase_resp = route_phrase_command(command)
        if phrase_resp:
            gen_id = self.speaker.reset()
            session_id = conversation.session_id
            self._emit_ui("user", command)
            self._emit_ui("jarvis", phrase_resp)
            log_user_turn(session_id, command)
            conversation.add_user_message(command)
            def _on_start_phrase(r=phrase_resp):
                _log_jarvis(session_id, r, t0, None, "phrase_learner")
            self.speaker.speak(phrase_resp, gen_id=gen_id, on_audio_start=_on_start_phrase)
            conversation.add_assistant_message(phrase_resp)
            return

        # ── Built-in instant answers — checked BEFORE learned aliases ─────────
        # PRECEDENCE: a built-in must win over a learned alias of the same text,
        # so this runs before resolve_learned_phrase (which would otherwise
        # rewrite `command` to the alias target and shadow the built-in). The
        # add_manual_phrase collision guard refuses to teach such an alias in the
        # first place; this ordering is the runtime guarantee behind it. The
        # second INSTANT_MAP pass further below still runs on an alias's expanded
        # target, so an alias that expands TO a built-in keeps working.
        for phrase, fn in INSTANT_MAP.items():
            if phrase in lower:
                resp = fn()
                gen_id = self.speaker.reset()
                session_id = conversation.session_id
                self._emit_ui("user", command)
                self._emit_ui("jarvis", resp)
                log_user_turn(session_id, command)
                print(f"[DBG VA] Instant answer (built-in, pre-alias): {resp!r}")
                def _on_start_instant_builtin(r=resp):
                    _log_jarvis(session_id, r, t0, None, "instant")
                self.speaker.speak(resp, gen_id=gen_id, on_audio_start=_on_start_instant_builtin)
                return

        learned = resolve_learned_phrase(command)
        if learned:
            if learned.get("target_type") == "response":
                learned_resp = learned["target"]
                gen_id = self.speaker.reset()
                session_id = conversation.session_id
                self._emit_ui("user", command)
                self._emit_ui("jarvis", learned_resp)
                log_user_turn(session_id, command)
                conversation.add_user_message(command)
                def _on_start_learned_response(r=learned_resp):
                    _log_jarvis(session_id, r, t0, None, "phrase_learner")
                self.speaker.speak(learned_resp, gen_id=gen_id, on_audio_start=_on_start_learned_response)
                conversation.add_assistant_message(learned_resp)
                return
            print(f"[DBG VA] Learned phrase expanded {command!r} → {learned['target']!r}")
            command = learned["target"]
            lower = command.lower().strip()

        # Mirror the spoken command to the UI as a user message.
        self._emit_ui("user", command)

        gen_id     = self.speaker.reset()
        session_id = conversation.session_id

        log_user_turn(session_id, command)

        # Instant local answers — no API call
        for phrase, fn in INSTANT_MAP.items():
            if phrase in lower:
                resp = fn()
                print(f"[DBG VA] Instant answer: {resp!r}")
                self._emit_ui("jarvis", resp)
                def _on_start_instant(r=resp):
                    _log_jarvis(session_id, r, t0, None, "instant")
                self.speaker.speak(resp, gen_id=gen_id, on_audio_start=_on_start_instant)
                return

        # Memory commands (cheap keyword check, no API)
        mem_resp = self.brain.handle_memory_command(command)
        if mem_resp:
            conversation.add_user_message(command)
            self._emit_ui("jarvis", mem_resp)
            def _on_start_mem(r=mem_resp):
                _log_jarvis(session_id, r, t0, None, "memory")
            self.speaker.speak(mem_resp, gen_id=gen_id, on_audio_start=_on_start_mem)
            conversation.add_assistant_message(mem_resp)
            return

        conversation.add_user_message(command)
        prior_history = conversation.get_history()[:-1]

        try:
            # ── Step 1: keyword pre-classifier (<1ms) ────────────────────
            t_classify = time.time()
            kw_type = _keyword_classify(command)
            route_source = "keyword"
            if kw_type is None:
                # Semantic hybrid router (Foundation #2): catches action
                # phrasings the substring tables miss (~4ms local) before
                # paying ~500ms for the Haiku classifier. None → unchanged
                # fallback chain below.
                kw_type = semantic_classify(command)
                if kw_type:
                    route_source = "semantic"
            else:
                # A/B telemetry only — log semantic vs keyword agreement.
                threading.Thread(target=shadow_compare,
                                 args=(command, kw_type), daemon=True).start()

            response      = None
            raw_result    = None
            intent        = None
            action_type   = None
            confidence    = 1.0      # intent-classifier confidence (1.0 = keyword)
            already_spoken = False   # True when speak_stream() handled TTS
            completed      = False
            card_shown    = False    # True once an iMessage thread card is emitted

            if kw_type:
                # ── Keyword match: run the action, skip the LLM on success ───
                print(f"[TIMING] Intent/keyword classification — "
                      f"{(time.time()-t_classify)*1000:.0f}ms ({route_source}: {kw_type})")
                print(f"[DBG VA] {route_source.capitalize()} match → {kw_type} (keyword_match: true)")
                intent      = "action"
                action_type = kw_type

                # Token saving: previously an LLM "confirmation" call fired in
                # parallel on EVERY keyword command and was discarded whenever the
                # action succeeded (~500 wasted input tokens per command, and the
                # blind reply could contradict reality). Now we run the action
                # first and only call the conversational brain when it returns nothing.
                raw_result = self._dispatch_action(command, kw_type, turn=turn)

                if raw_result and not str(raw_result).lstrip().startswith(("{", "[")):
                    # Clean Jarvis-style result — speak it directly, no API call.
                    conversation.add_action_result(kw_type, raw_result)
                    response = _voice_action_response(raw_result)
                else:
                    # Action did nothing (e.g. "spotify" mentioned conversationally)
                    # — fall back to a real conversational reply.
                    response = self._claude_response(True, 180, None)
                    raw_result = None

                print(f"[DBG VA] Keyword path done — action_result={bool(raw_result)}")

            else:
                # ── Non-keyword: classify, then stream the brain for convo/hybrid ──
                print(f"[DBG VA] No keyword match — classifying intent")

                executor = ThreadPoolExecutor(max_workers=1)
                t_intent = executor.submit(classify_intent, command, prior_history)

                t_intent_start = time.time()
                classification = t_intent.result()
                intent      = classification["intent"]
                action_type = classification.get("action_type")
                confidence  = classification.get("confidence", 1.0)
                print(f"[TIMING] Intent classification — "
                      f"{(time.time()-t_intent_start)*1000:.0f}ms")
                print(f"[DBG VA] Intent: {intent}  action_type: {action_type}  "
                      f"confidence: {classification.get('confidence', '?'):.2f}")

                if intent == "action":
                    raw_result = self._dispatch_action(command, action_type, turn=turn)
                    if raw_result:
                        conversation.add_action_result(action_type or "action", raw_result)
                        response = _voice_action_response(raw_result)
                    else:
                        response = "Done."
                    executor.shutdown(wait=False)

                else:  # convo or hybrid — stream Claude directly
                    if intent == "hybrid":
                        raw_result = self._dispatch_action(command, action_type, turn=turn)
                        if raw_result:
                            conversation.add_action_result(action_type or "action", raw_result)

                    # Tiered history: convo → 3 exchanges, hybrid → 4 (Task 3).
                    _msgs  = build_api_messages(conversation.get_trimmed_history(intent))
                    _uname = os.getenv("USER_NAME", "")
                    _sctx  = self.screen_watcher.get_context_string() if self.screen_watcher else ""
                    _sys   = conversation.get_system_prompt(
                        voice_mode=True, user_name=_uname, screen_context=_sctx,
                    )
                    if raw_result:
                        _sys += f"\n\n[ACTION JUST COMPLETED]: {raw_result}"
                    if _sctx and ("Editing:" in _sctx or "Last cmd:" in _sctx):
                        _sys += (
                            f"\n\nCODING CONTEXT: {_sctx}\n"
                            "Leon may say 'fix this', 'explain this', 'what's wrong here', "
                            "'what did my last command do' — use the context above to answer "
                            "without asking which file or what happened."
                        )

                    def _on_stream_start():
                        if t0:
                            print(f"[TIMING] Audio playback started (stream) — "
                                  f"total: {(time.time()-t0)*1000:.0f}ms")
                        print(f"[DBG SPK] Stream audio started — intent={intent}")

                    print(f"[DBG VA] Starting brain stream (intent={intent})")
                    with call_brain(
                        messages=_msgs,
                        system=_sys,
                        model=BRAIN_MODEL_SIMPLE,
                        fallback_model=MODEL_SIMPLE,
                        stream=True,
                        max_tokens=180,
                        # Thinking shares this 180-token ceiling with the answer
                        # and streams as empty text, so leaving it on spent the
                        # entire budget reasoning invisibly and returned a
                        # mid-word fragment (or nothing). See THINKING_OFF.
                        thinking=THINKING_OFF,
                    ) as _stream:
                        completed, response = self.speaker.speak_stream(
                            _stream.text_stream,
                            gen_id=gen_id,
                            on_audio_start=_on_stream_start,
                        )

                    already_spoken = True
                    _log_jarvis(
                        session_id, response, t0,
                        getattr(_stream, "model", BRAIN_MODEL_SIMPLE), intent,
                    )
                    executor.shutdown(wait=False)

            _response_count += 1
            print(f"[DBG VA] Response #{_response_count}: {response[:120]!r}")
            print(f"[DBG VA] Total on_command time: {(time.time()-t_cmd_start)*1000:.0f}ms")

            # ── Autonomous phrase self-healer ─────────────────────────────────
            # If no action handler matched AND Claude signals a capability gap,
            # Jarvis wires the phrase into his own routing — no asking, no waiting.
            if raw_result is None and response:
                resp_lower = response.lower()
                has_gap = any(p in resp_lower for p in _GAP_PHRASES)
                skip = _should_skip_gap_detector(command, action_type or "")
                # Confidence gate: a clearly conversational line (high-confidence
                # convo) is normal chat, not a missing capability — leave it to Claude.
                confident_convo = (intent == "convo" and confidence > 0.85)
                can_autofix = (
                    has_gap and not skip and not confident_convo
                    and intent in ("action", "hybrid")
                    and self.self_coder is not None
                )
                if can_autofix:
                    # IMMEDIATE auto-fix: acknowledge, then patch in the background.
                    self._emit_ui("jarvis", "🔧 Unknown phrase — patching now...")
                    fixing = "I don't have that yet — fixing it now, one moment."
                    if already_spoken:
                        # The gap reply was already streamed — speak the ack now.
                        try:
                            _gfix = self.speaker.reset()
                            self.speaker.speak(fixing, gen_id=_gfix)
                        except Exception as e:
                            print(f"[DBG VA] autofix ack TTS failed: {e}")
                        self._emit_ui("jarvis", fixing)
                    else:
                        response = fixing
                    threading.Thread(
                        target=self._run_autofix, args=(command,), daemon=True
                    ).start()
                elif has_gap and not skip and not confident_convo:
                    # No self-coder available — fall back to the teach-me prompt.
                    self._stage_pending_action({
                        "kind": "pattern_gap_teach",
                        "command": command, "response": response})
                    if not already_spoken:
                        response = "I don't know that phrase yet. What should it mean?"
                elif not already_spoken:
                    suggestion = maybe_suggest_initiative(command, response, intent)
                    if suggestion:
                        self._stage_pending_action({
                            "kind": "initiative_accept", "initiative": suggestion})
                        response = f"{response}\n\n{initiative_prompt(suggestion)}"

            # ── iMessage thread card: single emit + readout gate (FIX 1/2) ─────
            # _handle_imessage stashed the card instead of emitting it. Emit it
            # exactly once here (the _emit_ui dedup drops it if the websocket
            # pipeline already showed it for the same utterance). When the chat
            # pipeline triggered this, the thread is already on screen — give a
            # short ack instead of reading the whole thread aloud.
            if action_type == "imessage" and self._pending_thread_card:
                card_shown = self._emit_pending_thread_card()
                chat_triggered = time.time() < getattr(
                    self.listener, "_chat_suppress_until", 0.0)
                if chat_triggered:
                    _c = self._active_imessage_contact or "them"
                    response = f"Showing your messages with {_c}."

            # The card is the single UI representation of the thread — don't also
            # emit the (voice) summary as a duplicate bubble. It's still spoken below.
            if not card_shown:
                self._emit_ui("jarvis", response)

            if not already_spoken:
                def _on_start(r=response, i=intent, _t0=t0):
                    if _t0:
                        print(f"[TIMING] Audio playback started — total: "
                              f"{(time.time()-_t0)*1000:.0f}ms")
                    print(f"[DBG SPK] Audio playback started — intent={i}")
                    _log_jarvis(session_id, r, t0, MODEL_SIMPLE, i)
                completed = self.speaker.speak(response, gen_id=gen_id, on_audio_start=_on_start)

            # Store for cough-resume only if speech was genuinely interrupted.
            # If was_interrupted is False (cough handler cleared it), the callback
            # already has the response — don't double-store it.
            if not completed and self.speaker.was_interrupted:
                self._interrupted_response = response
            else:
                self._interrupted_response = ""

            conversation.add_assistant_message(response)
            if completed:
                self.brain._extract_and_remember(command, response)
                # "Shall I…" — offer the next logical action once the main response
                # has finished speaking (only for info actions that earned a real
                # result; suppression handled inside).
                if raw_result:
                    self._maybe_offer_followup(command, action_type, raw_result)

            # Passive commitment extraction — fire-and-forget so it never delays
            # the response. Only Leon's utterance is examined, never Jarvis's reply.
            # Skipped for explicit commitment commands (already handled) and the
            # debrief review.
            if action_type != "commitment" and not self._commitment_review:
                def _extract(u=command):
                    try:
                        from core.commitment_tracker import maybe_extract
                        maybe_extract(u)
                    except Exception:
                        pass
                threading.Thread(target=_extract, daemon=True).start()

        except Exception as e:
            print(f"⚠️  Voice command error: {e}")
            import traceback; traceback.print_exc()
            err = "Something went wrong on my end."
            self._emit_ui("jarvis", err)
            def _on_start_err(r=err):
                _log_jarvis(session_id, r, t0, None, None)
            completed = self.speaker.speak(err, gen_id=gen_id, on_audio_start=_on_start_err)
            if completed:
                conversation.add_assistant_message(err)

    # ── Action dispatcher ─────────────────────────────────────

    def _dispatch_action(self, command: str, action_type: str | None,
                         turn=None) -> str | None:
        """``turn``: the caller's per-utterance TurnTaint (FIDES). None means no
        turn context was threaded, which fails open — the documented behaviour."""
        from tools.spotify import route_spotify_command
        from tools.gmail_calendar import route_gmail_calendar_command
        from tools.research import route_research_command

        def _safe(fn) -> str | None:
            try:
                r = fn()
                if r and not str(r).startswith("CONFIRM_REQUIRED"):
                    return r
            except Exception as e:
                import traceback
                print(f"[DBG VA] _safe() caught exception: {e}")
                traceback.print_exc()
            return None

        typed_result = None
        if action_type == "mac_automation":
            typed_result = _safe(lambda: self._handle_mac_automation(command))
        elif action_type == "focus":
            typed_result = _safe(lambda: self._handle_focus(command))
        elif action_type == "self_code":
            if self.server_set_mode and "research" in command.lower():
                self.server_set_mode("research", {"topic": command[:80]})
            typed_result = _safe(lambda: self._handle_self_code(command))
        elif action_type == "workflow":
            typed_result = _safe(lambda: self._handle_workflow(command))
        elif action_type == "mission":
            mode = "learning" if any(p in command.lower() for p in ["learn ", "study "]) else "business"
            if self.server_set_mode:
                self.server_set_mode(mode, {})
            typed_result = _safe(lambda: self._handle_mission(command))
        elif action_type == "browser":
            if self.server_set_mode:
                self.server_set_mode("browser", {})
            typed_result = _safe(lambda: self._handle_browser(command, turn=turn))
        elif action_type == "vision":
            typed_result = _safe(lambda: self._handle_vision(command))
        elif action_type == "macro":
            typed_result = _safe(lambda: self._handle_macro(command))
        elif action_type == "accessibility":
            typed_result = _safe(lambda: self._handle_accessibility(command))
        elif action_type == "imessage":
            if self.server_set_mode:
                self.server_set_mode("messaging", {})
            typed_result = _safe(lambda: self._handle_imessage(command))
        elif action_type == "instagram":
            typed_result = _safe(lambda: self._handle_instagram(command))
        elif action_type == "spotify" and self.spotify:
            if self.server_set_mode:
                self.server_set_mode("music")
            typed_result = _safe(lambda: route_spotify_command(command, self.spotify))
        elif action_type == "mac_control":
            lower = command.lower()
            # Screen-awareness smart shortcuts
            if self.screen_watcher and any(p in lower for p in [
                "what am i working on", "what are you seeing",
                "what's on my screen", "what do you see",
                "what am i looking at",
            ]):
                ctx   = self.screen_watcher.get_context()
                app   = ctx.get("app", "unknown")
                title = ctx.get("title", "")
                url   = ctx.get("url", "")
                vision = ctx.get("vision_summary", "")
                parts = [f"You're in {app}"]
                if title:  parts.append(f"working on {title}")
                if url:    parts.append(f"at {url[:60]}")
                if vision: parts.append(vision)
                typed_result = ". ".join(parts)
            elif self.screen_watcher and any(p in lower for p in [
                "what did i copy", "what did i just copy", "did i just copy",
                "what's in my clipboard",
                "whats in my clipboard", "read my clipboard",
                "what's on my clipboard",
            ]):
                clip = self.screen_watcher.get_context().get("clipboard_preview", "")
                typed_result = f"Your clipboard has: {clip[:200]}" if clip else "Clipboard appears to be empty."
            elif self.mac_controller and any(p in lower for p in [
                "read this page", "summarize this page",
                "summarize what i'm reading", "what's this about",
                "explain this page", "what is this",
            ]):
                typed_result = _safe(lambda: self.mac_controller.see_screen(
                    "Summarize the main content of this page or document in 2-3 sentences. "
                    "Include the title or topic and key points."
                ))
            elif self.screen_watcher and any(p in lower for p in [
                "open this link", "open this url", "open this page",
            ]):
                url = self.screen_watcher.get_context().get("url", "")
                if url:
                    import subprocess as _sp
                    _sp.Popen(["open", url])
                    typed_result = f"Opening {url[:60]}"

            if not typed_result:
                typed_result = _safe(lambda: route_action_log_command(command))
            if not typed_result:
                typed_result = _safe(lambda: route_mac_command(command, self.mac))
            if not typed_result and self.mac_controller:
                from agents.mac_controller import route_mac_control_command
                typed_result = _safe(lambda: route_mac_control_command(command, self.mac_controller))
        elif action_type in ("calendar", "email"):
            print(f"[DBG VA] Dispatching calendar/email action — gmail={bool(self.gmail)} calendar={bool(self.calendar)}")
            if action_type == "calendar" and self.server_set_mode:
                self.server_set_mode("calendar", {})
            if "briefing" in command.lower():
                briefing_result = _safe(lambda: self._handle_briefing_config(command))
                if briefing_result:
                    typed_result = briefing_result
            if self.gmail or self.calendar:
                typed_result = typed_result or _safe(lambda: route_gmail_calendar_command(
                    command, self.gmail, self.calendar, assistant=self, turn=turn))
                print(f'[DBG VA] Calendar result: "{str(typed_result)[:100]}"')
            else:
                print("[DBG VA] Calendar/email action skipped — neither gmail nor calendar initialised")
        elif action_type == "web_search" and self.research:
            print(f"[DBG VA] web_search dispatch — calling route_research_command for: {command!r}")
            typed_result = _safe(lambda: route_research_command(command, self.research))
            if not typed_result:
                print(f"[DBG VA] route_research_command returned None for: {command!r}")
        elif action_type == "commitment":
            # Return directly (even None) so a non-match falls back to Claude rather
            # than the spotify/mac/gmail fallback chain stealing it.
            return _safe(lambda: self._handle_commitment(command))

        if typed_result:
            return typed_result

        # Fallback: try all handlers
        r = _safe(lambda: self._handle_imessage(command))
        if r: return r

        if self.spotify:
            r = _safe(lambda: route_spotify_command(command, self.spotify))
            if r: return r

        r = _safe(lambda: route_mac_command(command, self.mac))
        if r: return r

        if self.mac_controller:
            from agents.mac_controller import route_mac_control_command
            r = _safe(lambda: route_mac_control_command(command, self.mac_controller))
            if r: return r

        if self.gmail or self.calendar:
            r = _safe(lambda: route_gmail_calendar_command(
                command, self.gmail, self.calendar, assistant=self, turn=turn))
            if r: return r

        if self.research:
            r = _safe(lambda: route_research_command(command, self.research))
            if r: return r

        # Last resort for ACTION/HYBRID requests: let GPT compose the general Mac
        # tools instead of declaring a capability gap or returning a false "Done."
        return _safe(lambda: self._run_control_goal(command))

    # ── iMessage ──────────────────────────────────────────────

    _PRONOUNS = {"her", "him", "them", "she", "he", "they", "it", "that", "this"}

    def _set_active_imessage(self, contact: str, messages: list | None = None) -> None:
        """Remember the contact (and optionally the thread) we're messaging this
        session, so follow-ups like 'reply to her' / 'just answer what she said'
        resolve without Leon repeating the name."""
        if not contact:
            return
        self._active_imessage_contact = contact
        if messages is not None:
            self._last_message_thread = {
                "contact": contact, "messages": messages, "t": time.time(),
            }

    def _resolve_active_contact(self, command: str, max_age: float = 1800) -> str | None:
        """Resolve who an iMessage command refers to: an explicit name if present,
        otherwise the session's active contact (set on any send/read/draft within
        the last `max_age` seconds, default 30 min)."""
        c = self._extract_contact(command)
        if c and c.lower() not in self._PRONOUNS:
            return c
        if self._active_imessage_contact:
            return self._active_imessage_contact
        last = self._last_message_thread
        if last and time.time() - last.get("t", 0) < max_age:
            return last.get("contact")
        return None

    # Phrases where Leon is telling Jarvis what to DO (read the thread and draft),
    # not what to SAY. These must never be sent as literal message text.
    _META_INSTRUCTION_PATTERNS = (
        "reply to what", "reply to her", "reply to him", "reply to them",
        "reply to that", "reply to it", "reply to the last", "reply to her last",
        "reply to his last", "reply appropriately", "reply based on", "reply naturally",
        "answer what", "answer her", "answer him", "answer them",
        "answer it", "answer that",
        "respond to what", "respond to her", "respond to him", "respond to them",
        "respond to that", "respond to her message", "respond to his message",
        "her last message", "his last message", "their last message",
        "say something nice", "just answer",
    )

    def _is_meta_instruction(self, text: str | None) -> bool:
        if not text:
            return False
        t = text.lower()
        return any(p in t for p in self._META_INSTRUCTION_PATTERNS)

    def _draft_contextual_reply(self, contact: str) -> str:
        """Read the contact's real thread from chat.db and auto-draft a reply for
        approval. Used for meta-instructions ("reply to what she said"), bare
        "reply to X", and contextual follow-ups ("answer her")."""
        from tools.imessage import (
            get_messages, draft_reply, _resolve_contact_phone,
            _fuzzy_resolve_contact, _looks_like_phone_or_email,
        )
        # Verify the contact exists first (mirror the explicit-send path).
        if not _looks_like_phone_or_email(contact):
            _p = _resolve_contact_phone(contact)
            if not _p:
                _m, _p = _fuzzy_resolve_contact(contact)
                if not _p:
                    return (
                        f"I couldn't find {contact} in your contacts. Want me to try a "
                        f"different spelling, or you can give me their number directly."
                    )
        thread = get_messages(contact, count=5)
        self._set_active_imessage(contact, thread)
        draft = draft_reply(
            contact, thread,
            "read their last message and reply naturally and appropriately, in a "
            "casual, friendly texting style",
        )
        self._stage_pending_message({"kind": "imessage", "contact": contact, "message": draft})
        print(f"[DBG iMSG HANDLER] contextual draft for {contact!r}: {draft[:60]!r}")
        return f"Ready to send to {contact}: '{draft}'. Say send it to confirm."

    def _start_reply_watch(self, contact: str) -> None:
        """Start (or restart) a background watcher that polls chat.db for the next
        incoming message from `contact` and announces it when it lands."""
        from tools.imessage import start_reply_watcher, stop_reply_watcher
        if self._active_reply_watcher is not None:
            stop_reply_watcher()  # cancel any prior watch first

        def _notify(text: str | None, who: str) -> None:
            self._active_reply_watcher = None
            if text is None:
                msg = f"Still no reply from {who} — I've stopped watching for now."
            else:
                # Make this the active thread so a follow-up "answer her" works.
                self._active_imessage_contact = who
                self._watching_for_reply = None
                msg = f"{who} just replied: '{text}'. Want me to draft a response?"
            self._emit_ui("jarvis", msg)
            try:
                gen_id = self.speaker.reset()
                self.speaker.speak(msg, gen_id=gen_id)
            except Exception as e:
                print(f"[DBG VA] reply-watch TTS failed: {e}")

        self._active_reply_watcher = start_reply_watcher(contact, _notify)

    # A staged send auto-expires after this many seconds OR this many intervening
    # unrelated turns, whichever comes first, so a forgotten draft can never fire
    # many turns/minutes later. Applies to ALL kinds (imessage / instagram /
    # gmail_reply) since they all live in _pending_message.
    _PENDING_TTL_SECONDS = 120
    _PENDING_TTL_TURNS = 4

    # Exact confirmation phrases. The stripped utterance must EQUAL one of these —
    # a bare substring like "yes" inside a longer unrelated sentence ("yes, also
    # what's the weather") no longer confirms anything. Shared by every kind.
    _CONFIRM_PHRASES = frozenset({
        "yes", "yep", "yup", "yeah", "ok", "okay", "sure", "correct", "send",
        "send it", "send that", "send the reply", "send reply",
        "yes send", "yes send it", "yeah send", "do it", "confirm", "confirmed",
        "go ahead", "go ahead and send", "yes please", "please send",
    })
    _CANCEL_PHRASES = frozenset({
        "cancel", "no", "nope", "stop", "don't send", "dont send", "forget it",
        "never mind", "nevermind", "discard", "scrap it", "drop it",
    })

    # ── Strict phrase sets for DESTRUCTIVE pending kinds ──────────────────────
    # vision_resume / initiative_accept / bulk_archive / bulk_app_close gate
    # irreversible or high-impact actions (on-screen buy/pay/send/delete,
    # autonomous source edits, mass app-quit). A bare "yes"/"yeah"/"ok"/"sure"
    # must NOT be enough — the user has to say something explicit. (The Gmail
    # send gate's looser set above stays for the message kinds, which are
    # already a deliberate, drafted-content flow.)
    _STRICT_CONFIRM_PHRASES = frozenset({
        "yes do it", "do it", "confirm", "confirmed", "yes confirm",
        "go ahead", "go ahead and do it", "go ahead anyway", "approved",
        "i approve", "i authorize", "you have my permission",
    })
    _STRICT_CANCEL_PHRASES = frozenset({
        "stop", "cancel", "no", "nope", "never mind", "nevermind",
        "don't", "dont", "forget it", "abort", "leave it", "leave them",
    })

    def _pending_action_spec(self, kind: str) -> dict | None:
        """Per-kind config for the unified pending-action gate (Part 1).

        Returns None for the message-send kinds (imessage / gmail_reply /
        gmail_send / instagram) and for unknown kinds — those keep the original
        send branch of _pending_message_check. Every NON-send pending action
        (destructive confirms + teach/disambiguation states) is described here,
        so there is exactly ONE staging path, ONE TTL, and ONE confirm/cancel
        dispatch shared by voice and web. Each entry supplies either:
          - confirm/cancel phrase sets + an executor (+ optional on_cancel), or
          - a `handler` that fully owns interpretation (for the teach /
            disambiguation states whose "confirm" isn't a fixed phrase).
        plus a `model` tag for the UI badge.
        """
        specs = getattr(self, "_pending_specs_cache", None)
        if specs is None:
            specs = {
                "vision_resume": {
                    "confirm": self._STRICT_CONFIRM_PHRASES,
                    "cancel": self._STRICT_CANCEL_PHRASES,
                    "executor": self._exec_vision_resume,
                    "on_cancel": self._cancel_vision_resume,
                    "model": "vision",
                    "expired_msg": ("That on-screen step expired, so I stopped and "
                                    "didn't continue. Ask me again if you still want it."),
                },
                "initiative_accept": {
                    "confirm": self._STRICT_CONFIRM_PHRASES,
                    "cancel": self._STRICT_CANCEL_PHRASES,
                    "executor": self._exec_initiative_accept,
                    "on_cancel": self._cancel_initiative_accept,
                    "model": "initiative",
                    "expired_msg": ("That offer expired — say the word again if you'd "
                                    "like me to start it."),
                },
                "bulk_archive": {
                    "confirm": self._STRICT_CONFIRM_PHRASES,
                    "cancel": self._STRICT_CANCEL_PHRASES,
                    "executor": self._exec_bulk_archive,
                    "model": "gmail",
                    "cancel_msg": "Okay, left them in your inbox.",
                    "expired_msg": "That bulk archive expired — nothing was changed.",
                },
                "bulk_app_close": {
                    "confirm": self._STRICT_CONFIRM_PHRASES,
                    "cancel": self._STRICT_CANCEL_PHRASES,
                    "executor": self._exec_bulk_app_close,
                    "model": "mac_automation",
                    "cancel_msg": "Okay, leaving your apps open.",
                    "expired_msg": "That close-everything request expired — nothing was closed.",
                },
                "calendar_create": {
                    "confirm": self._STRICT_CONFIRM_PHRASES,
                    "cancel": self._STRICT_CANCEL_PHRASES,
                    "executor": self._exec_calendar_create,
                    "model": "gmail",
                    "cancel_msg": "Okay, I didn't add it to your calendar.",
                    "expired_msg": "That event confirmation expired — nothing was added.",
                },
                "macro_replay": {
                    "confirm": self._STRICT_CONFIRM_PHRASES,
                    "cancel": self._STRICT_CANCEL_PHRASES,
                    "executor": self._exec_macro_replay,
                    "model": "macro",
                    "cancel_msg": "Okay, I won't run that macro.",
                    "expired_msg": "That macro-run request expired — I didn't replay anything.",
                },
                "control_agent": {
                    "confirm": self._STRICT_CONFIRM_PHRASES,
                    "cancel": self._STRICT_CANCEL_PHRASES,
                    "executor": self._exec_control_agent,
                    "on_cancel": self._cancel_control_agent,
                    "model": "control_agent",
                    "cancel_msg": "Okay, I won't carry out that Mac-control step.",
                    "expired_msg": "That Mac-control approval expired — nothing was authorized.",
                },
                "pattern_gap_teach": {
                    "handler": self._handle_pending_pattern_gap,
                    "model": "phrase_learner",
                },
                "contact_lookup": {
                    "handler": self._handle_pending_contact_lookup,
                    "model": "imessage",
                },
            }
            self._pending_specs_cache = specs
        return specs.get(kind)

    # ── Persisted slot (approval_store) compat property ───────────────────────
    @property
    def _pending_message(self):
        """The LIFO focus: the most-recently-staged still-pending action's
        payload dict, or None. Read-only view over tools.approval_store so every
        external reader (web/server.py, the voice gate) keeps working unchanged.
        Returns a fresh dict each read (decoded from the stored JSON)."""
        row = approval_store.get_focus()
        if row is None:
            return None
        return json.loads(row["payload"])

    @_pending_message.setter
    def _pending_message(self, value):
        """Only None is meaningful: it resolves the current focus row as
        'cancelled'. Staging goes through _stage_pending_message /
        _stage_pending_action, which write the store directly with full TTL +
        phrase context, so a non-None assignment here is a no-op."""
        if value is None:
            row = approval_store.get_focus()
            if row is not None:
                approval_store.resolve(row["id"], approval_store.CANCELLED)

    def _stage_pending_message(self, pending: dict) -> None:
        """Arm a staged send through the unified gate. The ONLY supported way to
        stage the message-SEND kinds, which may freely re-stage to update a draft
        — so same-kind supersedes (allow_restage) rather than refusing. Persisted
        in approval_store with the looser send confirm/cancel phrase sets."""
        approval_store.stage(
            kind=pending.get("kind") or pending.get("platform") or "imessage",
            payload=pending,
            ttl_seconds=self._PENDING_TTL_SECONDS,
            max_turns=self._PENDING_TTL_TURNS,
            confirm_phrases=self._CONFIRM_PHRASES,
            cancel_phrases=self._CANCEL_PHRASES,
            allow_restage=True,
        )

    def _stage_pending_action(self, pending: dict) -> bool:
        """Arm a NON-send pending action (destructive confirm / teach /
        disambiguation), with a same-kind collision guard: if an un-expired action
        of the SAME kind is already pending, refuse (return False) so the caller
        can ask the user to resolve it first. DIFFERENT kinds now COEXIST (the
        cross-kind overwrite bug is fixed) — each carries its own TTL in the store.
        Returns True if the action was armed."""
        kind = pending.get("kind")
        spec = self._pending_action_spec(kind) or {}
        rid = approval_store.stage(
            kind=kind,
            payload=pending,
            ttl_seconds=self._PENDING_TTL_SECONDS,
            max_turns=self._PENDING_TTL_TURNS,
            confirm_phrases=spec.get("confirm", frozenset()),
            cancel_phrases=spec.get("cancel", frozenset()),
            allow_restage=False,
        )
        return rid is not None

    def _pending_expired(self) -> bool:
        """True if the focus (most-recent pending) action has aged past the time
        OR turn TTL. (get_focus does not lazy-expire, so the gate can still emit
        its 'that expired' message before resolving the row.)"""
        row = approval_store.get_focus()
        return bool(row is not None and approval_store.is_expired(row))

    def _pending_message_check(self, command: str) -> str | None:
        """
        If there is a pending draft, intercept confirm/cancel commands.
        Returns a response string to speak, or None to fall through.
        """
        if self._pending_message_content_request:
            contact = self._pending_message_content_contact
            from tools.imessage import get_messages, draft_reply
            thread = get_messages(contact, count=5)
            self._set_active_imessage(contact, thread)
            draft = draft_reply(contact, thread, command)
            self._stage_pending_message({"kind": "imessage", "contact": contact, "message": draft})
            self._pending_message_content_request = False
            self._pending_message_content_contact = None
            return f"Ready to send to {contact}: '{draft}'. Say send it to confirm."

        # ── Unified non-send pending actions (Part 1) ────────────────────────
        # Destructive confirms (vision_resume / initiative_accept / bulk_archive
        # / bulk_app_close) and stateful prompts (pattern_gap_teach /
        # contact_lookup) all live in this one slot and share the TTL below.
        pending = self._pending_message or {}
        kind = pending.get("kind") or pending.get("platform") or "imessage"
        spec = self._pending_action_spec(kind)
        if spec is not None:
            return self._pending_action_dispatch(command, kind, pending, spec)

        lower = command.lower()
        stripped_lower = lower.strip('.,!? ')

        # TTL: a stale staged send is silently dropped before it can fire. If the
        # user is now trying to confirm something that already expired, say so
        # rather than silently doing nothing.
        if self._pending_expired():
            self._resolve_focus(approval_store.EXPIRED)
            if stripped_lower in self._CONFIRM_PHRASES:
                return "I don't have anything pending to confirm — that draft expired."
            return None

        # A command that looks like a new message request (messaging verb + body)
        # must fall through to _handle_imessage(), not be swallowed here.
        words = lower.split()
        is_new_message_command = (
            any(p in lower for p in ["message ", "text ", "send ", "imessage "])
            and len(words) > 4
        )
        if is_new_message_command:
            return None

        # Exact-phrase confirmation only — the stripped utterance must BE a confirm
        # phrase, not merely contain one.
        if stripped_lower in self._CONFIRM_PHRASES:
            # Confirmed — route the staged action to its kind-specific handler.
            # This is the single dispatch point shared by every send path
            # (imessage / instagram / gmail_reply); see _confirm_pending_send.
            # Capture the focus row id BEFORE sending (the send path clears the
            # slot in its own finally), then mark it 'confirmed' in history.
            focus = approval_store.get_focus()
            result = self._confirm_pending_send()
            if focus is not None:
                approval_store.resolve(focus["id"], approval_store.CONFIRMED)
            return result
        if stripped_lower in self._CANCEL_PHRASES:
            self._resolve_focus(approval_store.CANCELLED)
            return "Cancelled."
        # An unrelated utterance while something is staged: count it toward the
        # turn-based TTL, then fall through so it's handled normally.
        approval_store.bump_turns()
        return None

    # ── Unified non-send pending-action dispatch (Part 1) ─────────────────────
    def _pending_action_dispatch(self, command: str, kind: str,
                                 pending: dict, spec: dict) -> str | None:
        """Shared confirm/cancel/expiry handling for every non-send pending kind.

        Owns the TTL drop, the cancel-phrase check, and the confirm→executor
        dispatch; kinds whose 'confirm' isn't a fixed phrase (teach /
        disambiguation) supply a `handler` that takes over entirely. Returns a
        response string to speak/broadcast, or None to fall through to normal
        routing (after counting the turn toward the TTL)."""
        lower = command.lower()
        stripped = lower.strip(" .,!?:;'\"")

        # Shared TTL — a stale action is silently dropped before it can fire.
        if self._pending_expired():
            self._resolve_focus(approval_store.EXPIRED)
            if stripped in spec.get("confirm", frozenset()):
                return spec.get("expired_msg",
                                "I don't have anything pending — that expired.")
            return None

        # Stateful kinds (pattern_gap_teach / contact_lookup) own interpretation.
        handler = spec.get("handler")
        if handler is not None:
            return handler(command, pending)

        # Cancel — explicit back-out, not just letting it expire.
        if stripped in spec.get("cancel", frozenset()):
            self._resolve_focus(approval_store.CANCELLED)
            msg = None
            on_cancel = spec.get("on_cancel")
            if on_cancel:
                try:
                    msg = on_cancel(pending)
                except Exception as e:
                    print(f"[DBG VA] pending on_cancel({kind}) failed: {e}")
            return msg or spec.get("cancel_msg", "Cancelled.")

        # Confirm — strict exact-phrase only; execute via the kind's executor.
        if stripped in spec.get("confirm", frozenset()):
            # Resolve BEFORE executing; the executor may re-arm a fresh action
            # (e.g. vision_resume re-pausing at the next destructive step).
            self._resolve_focus(approval_store.CONFIRMED)
            try:
                return spec["executor"](pending)
            except Exception as e:
                print(f"[DBG VA] pending executor({kind}) failed: {e}")
                return "Something went wrong carrying that out."

        # Unrelated utterance while armed → count toward the TTL, fall through.
        approval_store.bump_turns()
        return None

    def _resolve_focus(self, status: str) -> None:
        """Mark the current LIFO focus row terminal (confirmed/cancelled/expired)
        in the approval store. No-op if nothing is pending."""
        row = approval_store.get_focus()
        if row is not None:
            approval_store.resolve(row["id"], status)

    # ── "What's pending?" status query ────────────────────────────────────────
    _PENDING_QUERY_PHRASES = frozenset({
        "what's pending", "whats pending", "what is pending",
        "what's waiting", "whats waiting", "show pending", "show pending actions",
        "what's pending right now", "whats pending right now",
        "anything pending", "what are you waiting on", "what's awaiting confirmation",
    })

    # Friendly, human names for each gated kind in the status readout.
    _PENDING_KIND_LABELS = {
        "imessage": "an iMessage to send",
        "gmail_reply": "a Gmail reply to send",
        "gmail_send": "an email to send",
        "gmail_draft": "a Gmail draft to save",
        "instagram": "an Instagram DM to send",
        "vision_resume": "an on-screen step to resume",
        "initiative_accept": "a suggested action to start",
        "bulk_archive": "a bulk email archive",
        "bulk_app_close": "a close-all-apps request",
        "calendar_create": "a calendar event to add",
        "macro_replay": "a macro to run",
        "control_agent": "a Mac-control action",
        "pattern_gap_teach": "a phrase you're teaching me",
        "contact_lookup": "a contact to pick",
    }

    def _is_pending_query(self, lower: str) -> bool:
        return lower.strip(" .,!?:;'\"") in self._PENDING_QUERY_PHRASES

    def _pending_status_readout(self) -> str:
        """Read back every currently-pending gated action with its age, from the
        approval store. Read-only — no confirm/cancel side effects."""
        rows = approval_store.get_pending()
        if not rows:
            return "Nothing's pending — you've got no actions waiting on a confirmation."
        now = time.time()
        parts = []
        for r in rows:
            label = self._PENDING_KIND_LABELS.get(r["kind"], r["kind"])
            age = max(0, int(now - r["staged_at"]))
            age_str = f"{age}s ago" if age < 60 else f"{age // 60}m ago"
            parts.append(f"{label} (staged {age_str})")
        n = len(parts)
        head = f"You have {n} action{'s' if n != 1 else ''} pending: "
        return head + "; ".join(parts) + "."

    # ── "What was approved?" history query ────────────────────────────────────
    _HISTORY_MAX_SPOKEN = 10   # cap entries read back even if the window holds more

    @staticmethod
    def _fmt_ago(seconds: float) -> str:
        s = max(0, int(seconds))
        if s < 60:
            return f"{s}s ago"
        if s < 3600:
            return f"{s // 60}m ago"
        if s < 86400:
            return f"{s // 3600}h ago"
        return f"{s // 86400}d ago"

    def _is_history_query(self, lower: str) -> bool:
        s = lower.strip(" .,!?:;'\"").lower()
        if "approval" in s and "history" in s:           # "show approval history"
            return True
        if s in {"approval history", "approvals", "approval log"}:
            return True
        # "what was approved / what did I approve / what have I approved …"
        if re.search(r"\bwhat (was|did i|have i|got)\b.*\bapprov", s):
            return True
        if re.search(r"\bwhat (did i|have i)\b.*\b(confirm|cancel|expire)", s):
            return True
        return False

    def _history_window(self, lower: str):
        """Parse a rough time window from the phrasing → (cutoff_unix_ts, label).
        Defaults to the last 7 days when no window is named."""
        now = time.time()
        m = re.search(r"\b(?:last|past)\s+(\d+)\s+day", lower)
        if m:
            n = max(1, int(m.group(1)))
            return now - n * 86400, f"in the last {n} days"
        if "today" in lower:
            t = _dt.now().replace(hour=0, minute=0, second=0, microsecond=0)
            return t.timestamp(), "today"
        if "yesterday" in lower:
            t = (_dt.now() - timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0)
            return t.timestamp(), "since yesterday"
        if "this week" in lower:
            d = _dt.now()
            t = (d - timedelta(days=d.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0)
            return t.timestamp(), "this week"
        if "this month" in lower:
            t = _dt.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            return t.timestamp(), "this month"
        # "last week" / "past week" and the no-window default → last 7 days.
        return now - 7 * 86400, "in the last 7 days"

    def _approval_history_readout(self, lower: str) -> str:
        """Read back resolved approvals (kind + status + how long ago) within the
        parsed window, newest first, capped at _HISTORY_MAX_SPOKEN. Read-only."""
        since, label = self._history_window(lower)
        # Pull a generous slice so the count past the cap is accurate.
        rows = approval_store.get_history(since=since, limit=200)
        if not rows:
            return f"No approvals {label} — nothing was confirmed, cancelled, or expired."
        now = time.time()
        shown = rows[:self._HISTORY_MAX_SPOKEN]
        parts = []
        for r in shown:
            kind = self._PENDING_KIND_LABELS.get(r["kind"], r["kind"])
            kind = re.sub(r"^an? ", "", kind)   # drop the leading article for this phrasing
            resolved = r["resolved_at"] or r["staged_at"]
            parts.append(f"{kind} — {r['status']} ({self._fmt_ago(now - resolved)})")
        n = len(rows)
        head = f"{n} approval{'s' if n != 1 else ''} {label}: "
        body = "; ".join(parts)
        if n > self._HISTORY_MAX_SPOKEN:
            body += f"; …and {n - self._HISTORY_MAX_SPOKEN} more"
        return head + body + "."

    # ── vision_resume kind ───────────────────────────────────────────────────
    def _arm_vision_resume(self) -> None:
        """Gate a paused destructive on-screen step through the shared primitive
        (strict confirm + TTL), replacing vision_control's old loose in-module
        bare-'yes' resume."""
        self._stage_pending_action({"kind": "vision_resume"})

    def _exec_vision_resume(self, pending: dict) -> str:
        """Resume the paused on-screen task for exactly the one approved step,
        then re-arm if the loop pauses again at the NEXT destructive step — no
        blanket auto-approve cascades across the rest of the sequence."""
        if not self.vision_control:
            return "Vision control isn't available."
        result = self.vision_control.resume(
            progress_callback=lambda m: self._emit_ui("jarvis", m))
        if getattr(self.vision_control, "_pending", None) is not None:
            self._arm_vision_resume()
        return result or "Done."

    def _cancel_vision_resume(self, pending: dict) -> str:
        if self.vision_control:
            return self.vision_control.cancel()
        return "Cancelled the on-screen task."

    # ── unified control-agent kind ──────────────────────────────────────────
    def _control_progress(self, message: str) -> None:
        """Mirror planner progress to the HUD without speaking every tool step."""
        self._emit_ui("jarvis", message)

    def _run_control_goal(self, command: str) -> str | None:
        """Run an unmatched spoken action through the GPT-first Mac planner.

        If the planner reaches a risky step, persist the original goal in the
        shared approval store. The existing voice/web pending gate then owns
        strict confirmation, cancellation, expiry, and history.
        """
        if self.control_agent is None:
            return None
        result = self.control_agent.do(
            command,
            progress_callback=self._control_progress,
            approve_risky=False,
        )
        description = getattr(self.control_agent, "pending_desc", None)
        if not description:
            return result or "Done."
        armed = self._stage_pending_action({
            "kind": "control_agent",
            "goal": command,
            "description": description,
        })
        if not armed:
            return "A Mac-control action is already awaiting confirmation."
        return f"{description}\nSay 'confirm' to authorize it, or 'cancel' to stop."

    def _exec_control_agent(self, pending: dict) -> str:
        if self.control_agent is None:
            return "The Mac control agent isn't available."
        goal = str(pending.get("goal", "")).strip()
        if not goal:
            return "That Mac-control request no longer has a valid goal."
        return self.control_agent.do(
            goal,
            progress_callback=self._control_progress,
            approve_risky=True,
        )

    def _cancel_control_agent(self, pending: dict) -> str:
        if self.control_agent is not None:
            self.control_agent.pending_desc = None
        return "Okay, I won't carry out that Mac-control step."

    # ── initiative_accept kind ───────────────────────────────────────────────
    def _exec_initiative_accept(self, pending: dict) -> str:
        """Run an accepted proactive initiative. Destructive-tier: gates real
        source edits (self_coder.test_fix) and the mission learn/business path."""
        from tools.initiative import mark_initiative
        sug = pending.get("initiative", {})
        mark_initiative(sug.get("signature", ""), "accepted")
        ikind = sug.get("kind")
        topic = sug.get("topic", "")
        if ikind in {"learn", "business"} and self.mission_manager:
            if self.server_set_mode:
                self.server_set_mode("learning", {"topic": topic})
            from tools.missions import route_mission_command
            return route_mission_command(sug.get("command", ""), self.mission_manager)
        if ikind == "build" and self.self_coder:
            if self.server_set_mode:
                self.server_set_mode("coding", {"topic": topic})
            return self.self_coder.test_fix(
                f"Add this Jarvis capability after reading the existing routing patterns: {topic}. "
                "Keep the change minimal, run tests, and do not commit until Leon approves."
            )
        return "I can do that once the matching Jarvis module is available."

    def _cancel_initiative_accept(self, pending: dict) -> str:
        from tools.initiative import mark_initiative
        sug = pending.get("initiative", {})
        mark_initiative(sug.get("signature", ""), "rejected")
        return "Understood. I'll leave it parked."

    # ── bulk_archive kind ────────────────────────────────────────────────────
    def _exec_bulk_archive(self, pending: dict) -> str:
        from tools.gmail import archive_threads
        ids = pending.get("thread_ids", [])
        n = archive_threads(ids)
        return f"Archived {n} thread{'s' if n != 1 else ''}."

    # ── bulk_app_close kind ──────────────────────────────────────────────────
    def _exec_bulk_app_close(self, pending: dict) -> str:
        if not self.mac_automations:
            return "Mac automation engine not available."
        return self.mac_automations._exec_close_except({"keep": pending.get("keep", [])})

    # ── macro_replay kind ─────────────────────────────────────────────────────
    def _exec_macro_replay(self, pending: dict) -> str:
        """Replay the confirmed macro through the three-tier resolver.
        Reached only after a strict exact-phrase confirm through the unified gate.

        A step that could only be located by screen position stops the run and
        asks for a SECOND, separate confirmation: the first confirm authorised
        replaying this macro, not clicking at an unverified point. That second
        approval is armed here as a fresh macro_replay pending action carrying
        `coordinate_approved`, so it goes through the same strict-phrase gate
        rather than inventing a new approval channel."""
        if not self.macro_recorder:
            return "Macro recorder not available."
        name = pending.get("name", "")
        cb = lambda m: self._emit_ui("jarvis", m)
        result = self.macro_recorder.replay(
            name, progress_callback=cb,
            coordinate_approved=bool(pending.get("coordinate_approved")),
        )
        outcome = getattr(self.macro_recorder, "last_replay_outcome", None)
        if outcome is not None and getattr(outcome, "needs_coordinate_approval", False):
            armed = self._stage_pending_action(
                {"kind": "macro_replay", "name": name, "coordinate_approved": True})
            if armed:
                result += (" Say 'go ahead' if you want me to click by position "
                           "anyway, without verifying the target.")
        return result

    # ── calendar_create kind (double-book confirm) ───────────────────────────
    def _exec_calendar_create(self, pending: dict) -> str:
        """Create a calendar event the user confirmed despite a conflict. Only
        reached when find_conflicts() flagged an overlap and the user said an
        explicit confirm phrase — the no-conflict path creates inline without a
        gate. Returns the pre-built success message so the day/time/assumptions
        the user just confirmed are echoed back."""
        if not self.calendar:
            return "Calendar isn't connected."
        result = self.calendar.create_event(
            pending.get("title", "New event"), pending.get("start"),
            pending.get("end"), description=pending.get("description", ""),
            confirm=False)
        if isinstance(result, str) and result.startswith("Failed"):
            return result
        return pending.get("success_msg") or result or "Added it to your calendar."

    # ── pattern_gap_teach kind (stateful handler) ─────────────────────────────
    def _handle_pending_pattern_gap(self, command: str, pending: dict) -> str | None:
        """Bind a taught response to an unknown phrase, or clear the gap.

        FIX: 'never mind' (with a space) and other dismissals now clear the gap
        instead of doing nothing and leaving a stale trigger that silently
        captures a later, unrelated teach. Unrelated turns count toward the TTL
        so the gap can't survive across sessions any more."""
        lower = command.lower()
        stripped = lower.strip(" .,!?:;")
        if stripped in self._STRICT_CANCEL_PHRASES or any(
            p in lower for p in ["never mind", "nevermind", "forget it",
                                 "skip it", "skip", "leave it", "cancel"]
        ):
            self._pending_message = None
            return "Okay, I'll leave it as is."

        teach_match = re.search(
            r"""(?:it\s+means|that\s+means|treat\s+it\s+as|run|do)\s+['"]?(.+?)['"]?\s*$""",
            command, re.IGNORECASE,
        )
        if teach_match:
            self._pending_message = None
            return add_manual_phrase(pending["command"], teach_match.group(1).strip(), "command")

        say_match = re.search(
            r"""(?:say|respond|reply)\s+['"]?(.+?)['"]?\s*$""",
            command, re.IGNORECASE,
        )
        if say_match:
            self._pending_message = None
            return add_manual_phrase(pending["command"], say_match.group(1).strip(), "response")

        if any(p in lower for p in ["add a handler", "add it to your code", "code it", "build it"]):
            self._pending_message = None
            if not self.self_coder:
                return "Self-coder not available — can't add that automatically."
            # Route through the safe harness: clean-tree precondition → branch →
            # test gate → commit on branch → PR. Never auto-commits to main.
            return self.self_coder.autonomous_change(
                f"Add support for this command to Jarvis: '{pending['command']}'. "
                f"Read voice/voice_assistant.py and web/server.py to understand "
                f"the existing patterns, then add the keyword pattern, handler "
                f"function, and routing. Test it works."
            )
        if any(p in lower for p in ["yes", "yeah", "sure", "go ahead", "please"]):
            return "Tell me what it should mean. For example: it means 'open Spotify'."
        # Unrelated → count toward the TTL and fall through to normal routing.
        self._pending_message_turns += 1
        return None

    # ── contact_lookup kind (stateful handler, read-only → keeps loose accept) ─
    def _handle_pending_contact_lookup(self, command: str, pending: dict) -> str | None:
        """'Did you mean X?' disambiguation for a message READ. Read-only, so the
        looser accept set is kept (per the report); the shared TTL above is what
        was missing and is now applied."""
        lower = command.lower()
        if any(p in lower for p in ["yes", "yeah", "correct", "yep", "yup",
                                    "that's right", "sure"]):
            self._pending_message = None
            if pending.get("action") == "read":
                from tools.imessage import get_messages
                messages = get_messages(pending["contact"])
                if messages:
                    self._last_message_thread = {
                        "contact": pending["contact"], "messages": messages, "t": time.time()}
                    self._pending_thread_card = self._format_thread_for_ui(
                        pending["contact"], messages)
                    return self._format_thread_for_voice(pending["contact"], messages)
                return f"Still couldn't find messages from {pending['contact']}."
            return None
        if any(p in lower for p in ["no", "nope", "wrong", "cancel", "nevermind", "never mind"]):
            self._pending_message = None
            return "Who did you want to read messages from?"
        self._pending_message_turns += 1
        return None

    # ── Confirmed-send dispatch ───────────────────────────────
    # One gate stages a draft into self._pending_message; _pending_message_check
    # owns the confirm/cancel VOCABULARY (unchanged). Once a send is confirmed,
    # the WHAT-TO-DO is routed here by the staged dict's `kind`. Each kind may
    # carry its own field shape (imessage: contact/message[/scheduled_time];
    # instagram: recipient_id/message; gmail_send: to/subject/body) — the handler
    # knows what its kind needs. Adding a new action type = adding one entry to
    # the table in _confirm_pending_send(), NOT editing the confirm/cancel logic
    # or growing an if/elif chain.

    def _confirm_pending_send(self) -> str:
        """Execute the confirmed pending send by routing on its `kind`.

        Reads `kind` from the staged dict (falling back to the legacy
        `platform` field, then 'imessage', so older staging sites that set
        neither still work). Clears _pending_message afterward regardless of
        outcome so a failed send can't leave a stuck pending state.
        """
        pending = self._pending_message or {}
        kind = pending.get('kind') or pending.get('platform') or 'imessage'
        dispatch = {
            'imessage':   self._send_pending_imessage,
            'instagram':  self._send_pending_instagram,
            'gmail_reply': self._send_pending_gmail_reply,  # real Gmail reply send
            'gmail_send':  self._send_pending_gmail_send,   # real Gmail compose-and-send
            'gmail_draft': self._save_pending_gmail_draft,  # real server-side draft
        }
        handler = dispatch.get(kind)
        try:
            if handler is None:
                return f"I don't know how to send a {kind} message."
            return handler(pending)
        finally:
            self._pending_message = None

    def _send_pending_imessage(self, pending: dict) -> str:
        """imessage kind: immediate send, or scheduled send if the staged dict
        carries a `scheduled_time` (the scheduler is invoked only here, after
        confirmation)."""
        contact = pending['contact']
        message = pending['message']
        scheduled_time = pending.get('scheduled_time')
        if scheduled_time:
            from tools.imessage import schedule_message
            schedule_message(contact, message, scheduled_time)
            time_str = scheduled_time.strftime("%I:%M %p")
            return f"Scheduled. I'll send '{message}' to {contact} at {time_str}."
        from tools.imessage import send_message
        return send_message(contact, message)

    def _send_pending_gmail_reply(self, pending: dict) -> str:
        """gmail_reply kind: send the confirmed reply via the live Gmail service.

        Staged by route_gmail_calendar_command with {email, body}. Reached only
        after an exact-phrase confirmation through the unified gate."""
        if not self.gmail:
            return "Gmail isn't connected, so I can't send that reply."
        return self.gmail.send_reply(pending["email"], pending["body"], confirm=False,
                                     request_id=pending.get("request_id"))

    def _send_pending_instagram(self, pending: dict) -> str:
        """instagram kind: DM via the Instagram tool. (Note: nothing live stages
        this today — _handle_instagram is a hard-stop stub — but the dispatch
        entry is kept so the gate stays kind-complete and ready if it returns.)"""
        from tools.instagram import send_dm
        return send_dm(pending['recipient_id'], pending['message'])

    def _send_pending_gmail_send(self, pending: dict) -> str:
        """gmail_send kind: send a confirmed compose-and-send email via the live
        Gmail service.

        Staged by route_gmail_calendar_command with {to, subject, body}. Reached
        only after an exact-phrase confirmation through the unified gate — the
        same disciplined confirm + 120s/4-turn TTL path that gmail_reply uses."""
        if not self.gmail:
            return "Gmail isn't connected, so I can't send that email."
        to = pending.get("to")
        subject = pending.get("subject") or "(no subject)"
        body = pending.get("body") or ""
        return self.gmail.send_email(to, subject, body, confirm=False,
                                     request_id=pending.get("request_id"))

    def _save_pending_gmail_draft(self, pending: dict) -> str:
        """gmail_draft kind: create a real, persistent server-side Gmail draft
        (users().drafts().create) rather than sending anything.

        Staged by route_gmail_calendar_command with {email, body}. Reached only
        after an exact-phrase confirmation through the unified gate — the same
        disciplined confirm + 120s/4-turn TTL path the send kinds use. Nothing
        is sent; the draft simply appears in the user's Gmail Drafts folder."""
        if not self.gmail:
            return "Gmail isn't connected, so I can't save that draft."
        return self.gmail.draft_reply(pending["email"], pending["body"])

    # _pending_contact_lookup_check was folded into the unified gate
    # (_handle_pending_contact_lookup, kind="contact_lookup").

    def _extract_contact(self, command: str) -> str | None:
        """Extract contact name or phone number from a voice command."""
        # "and reply to whatever she says next" is a follow-up clause — drop the
        # leading "and " so it doesn't skew extraction.
        command = re.sub(r'^\s*and\s+', '', command)
        EXCLUDE = {
            "read", "show", "me", "my", "recent", "last", "messages", "message",
            "texts", "imessage", "jarvis", "what", "did", "say", "were", "them",
            "the", "few", "from", "check", "get", "find", "any", "new",
            "send", "sending", "sent", "saying", "says", "tell", "text",
            "write", "type", "draft", "reply", "respond",
            # Leading politeness/filler words: "Can you send Daniel a text..."
            # previously extracted "Can" via the first-capitalised-word fallback
            # (2f) — it left a garbage "Can" row in contacts_cache. "would"/
            # "will" are deliberately NOT excluded: no such phrasings in
            # command_history, and Will is a real given name.
            "can", "could", "you", "please", "hey",
        }

        # ── Instagram: must run FIRST before any prefix/fallback logic ────
        m = re.search(
            r'\bsend\s+([A-Za-z][A-Za-z\s]{1,25}?)\s+an?\s+instagram',
            command, re.IGNORECASE
        )
        print(f"[DBG EXTRACT] instagram regex result: {m!r}, group1={m.group(1).strip().title() if m else None!r}")
        if m:
            name = m.group(1).strip().title()
            if name and name.lower() not in {w.lower() for w in EXCLUDE}:
                print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {name!r}")
                return name

        def _words_until_exclude(text: str) -> str:
            result = []
            for word in text.split():
                w = re.sub(r'[^a-zA-Z0-9]', '', word).lower()
                if w in EXCLUDE:
                    break
                result.append(word)
            return " ".join(result).strip()

        lower_orig = command.lower()

        # Pronoun-led messaging command ("reply to her", "text him an apology",
        # "send them a note", "answer her") → resolve to the active session contact
        # instead of extracting the pronoun (or garbage) as a name.
        if getattr(self, "_active_imessage_contact", None) and re.search(
            r'\b(?:reply to|respond to|message|messaging|text|send|dm|answer|tell)\s+'
            r'(?:her|him|them|she|he|they)\b', lower_orig
        ):
            print(f"[DBG EXTRACT] pronoun-led → active contact "
                  f"{self._active_imessage_contact!r}")
            return self._active_imessage_contact

        for prefix in [
            "instagram dms from ", "instagram dm from ", "instagram messages from ",
            "instagram dm to ", "instagram message to ",
            "ig dm to ", "ig message to ", "dm to ",
            "instagram dm ", "instagram message ", "ig dm ", "ig message ",
        ]:
            if prefix in lower_orig:
                remainder = lower_orig.split(prefix, 1)[1].strip()
                for marker in [" on instagram", " an instagram", " a instagram",
                               " ig dm", " instagram dm"]:
                    if marker in remainder:
                        remainder = remainder.split(marker)[0]
                        break
                remainder = re.sub(
                    r'\s+(?:on\s+)?(?:instagram|ig)\s*$', '', remainder,
                    flags=re.IGNORECASE
                ).strip()
                for content_marker in [" saying ", " that says ", " with message ",
                                       " with the message ", " to say ", " telling "]:
                    if content_marker in remainder:
                        remainder = remainder.split(content_marker)[0]
                        break
                if remainder:
                    _r = remainder.title()
                    print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (instagram prefix loop)")
                    return _r

        m = re.search(
            r'\b(?:send|dm)\s+([a-zA-Z][a-zA-Z\s]{1,25}?)\s+(?:an?\s+)?(?:instagram|ig)\b',
            command, re.IGNORECASE,
        )
        if m:
            name = m.group(1).strip().title()
            if name:
                print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {name!r} (instagram send/dm regex)")
                return name

        # ── Step 1: strip possessives ──────────────────────────────────────
        cmd = command.replace("'s", "").replace("'s", "")
        lower = cmd.lower()

        # ── Step 2: patterns in priority order ────────────────────────────

        # 2a. After "from "
        if " from " in lower or lower.startswith("from "):
            start = lower.find(" from ") + 6 if " from " in lower else 5
            contact = _words_until_exclude(lower[start:].strip())
            if contact:
                _r = contact.title()
                print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (2a: from)")
                return _r

        # 2b. After "with "
        if " with " in lower:
            contact = _words_until_exclude(lower.split(" with ", 1)[1].strip())
            if contact:
                _r = contact.title()
                print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (2b: with)")
                return _r

        # 2c. After "read/reed/red " — stop before exclude words or noise tokens
        if any(f"{w} " in lower for w in ("read", "reed", "red")):
            for word in ("read", "reed", "red"):
                idx = lower.find(f"{word} ")
                if idx != -1:
                    remainder = lower[idx + len(word) + 1:].strip()
                    break
            remainder = re.sub(r'^(?:my|the|last|recent|few|any|new)\s+', '', remainder)
            remainder = re.sub(r'\b(?:messages|texts|imessage)\b.*$', '', remainder).strip()
            contact = _words_until_exclude(remainder)
            if contact:
                _r = contact.title()
                print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (2c: read)")
                return _r

        # 2d. After "what did/were " — stop before "say/said/messages/texts"
        for phrase in ("what did ", "what were "):
            if phrase in lower:
                remainder = lower.split(phrase, 1)[1].strip()
                remainder = re.sub(r'\s+(?:say|said|messages|texts)\b.*$', '', remainder).strip()
                contact = _words_until_exclude(remainder)
                if contact:
                    _r = contact.title()
                    print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (2d: what did/were)")
                    return _r

        # 2e. After "show me " — stop before exclude words
        if "show me " in lower:
            contact = _words_until_exclude(lower.split("show me ", 1)[1].strip())
            if contact:
                _r = contact.title()
                print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (2e: show me)")
                return _r

        # 2f. First capitalised word in the command that isn't a noise word
        for word in cmd.split():
            clean = re.sub(r'[^a-zA-Z0-9]', '', word)
            if (clean and clean[0].isupper()
                    and clean.lower() not in EXCLUDE
                    and clean.lower() not in PRONOUN_AND_NOISE_WORDS):
                _r = clean.title()
                print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (2f: capitalised word)")
                return _r

        # ── Send / reply patterns (fallback for all-lowercase STT output) ─
        _CONTACT_NOISE = {"a", "an", "the", "in", "my", "message", "text", "send", "imessage"}
        for prefix in [
            "send a message to ", "send message to ",
            "reply to ", "respond to ",
            "messages from ", "texts from ",
            "message is from ", "message from ",
            "message ", "text ", "imessage ",
        ]:
            if prefix in lower:
                remainder = lower.split(prefix, 1)[1].strip()
                for marker in [" saying ", " that says ", " with the message ",
                               " with message ", " to say ", " telling ", " about ",
                               # "text rika and reply to what she said" → "rika"
                               " and reply", " and answer", " and respond", " and tell",
                               " and just"]:
                    if marker in remainder:
                        remainder = remainder.split(marker)[0]
                        break
                remainder = re.sub(
                    r'\s+(?:say|said|wrote|send|have sent|sent|please)\s*$', '', remainder
                ).strip()
                remainder = re.sub(
                    r'\s+(?:on\s+)?(?:instagram|ig)\s*$', '', remainder,
                    flags=re.IGNORECASE
                ).strip()
                # Skip leading noise tokens (e.g. "send Daniel a message" → skip "a")
                parts = remainder.split()
                while parts and parts[0].lower() in _CONTACT_NOISE:
                    parts = parts[1:]
                remainder = " ".join(parts)
                # Reject all-noise remainders like "whatever she says next" — those
                # are waiting/monitoring phrases, not contact names.
                non_noise = [w for w in parts
                             if re.sub(r'[^a-z]', '', w.lower()) not in PRONOUN_AND_NOISE_WORDS]
                if remainder and non_noise:
                    _r = remainder.title()
                    print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (send/reply prefix={prefix!r})")
                    return _r

        # ── Phone number anywhere in command ──────────────────────────────
        m = re.search(r'\+?\d[\d\s\-\(\)]{6,}', command)
        if m:
            _r = m.group(0).strip()
            print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning {_r!r} (phone number)")
            return _r

        # Last resort: a bare pronoun reference with an active session contact.
        if getattr(self, "_active_imessage_contact", None) and re.search(
            r'\b(?:her|him|them|she|he|they)\b', lower_orig
        ):
            print(f"[DBG EXTRACT] pronoun fallback → active contact "
                  f"{self._active_imessage_contact!r}")
            return self._active_imessage_contact

        print(f"[DBG EXTRACT] _extract_contact({command!r}) → returning None")
        return None

    def _extract_message_content(self, command: str) -> str | None:
        """Extract the message body from an iMessage command."""
        lower = command.lower()
        lower = re.sub(r'\b(saying|says|say),', r'\1', lower)
        lower = re.sub(r'\b(telling|told),', r'\1', lower)
        patterns = [
            r'(?:saying|that says|say that|that say)\s+(.+)$',
            r'with the message\s+(.+)$',
            r'with message\s+(.+)$',
            r'to say\s+(.+)$',
            r'telling (?:him|her|them|him/her)\s+(.+)$',
            # High-level instruction → Claude drafts it
            # (e.g. "message Daniel and apologize for being late")
            r'\b(?:and|then|to|please|,)\s+((?:apologi[sz]e|tell|ask|let|thank|'
            r'wish|remind|congratulate|invite|confirm|reply|respond)\b.*)$',
        ]
        for pat in patterns:
            m = re.search(pat, lower)
            if m:
                return m.group(1).strip()

        # Directive phrasings with no explicit body — "send X a compliment",
        # "text X an apology", "send X a happy birthday". These carry enough
        # intent for Claude to draft, so return a canonical instruction whose
        # wording contains a draft-directive keyword (see _DRAFT_DIRECTIVE_WORDS
        # in tools/imessage.py) — that routes it to Claude rather than sending
        # the directive literally. Literal "saying X" content is caught by the
        # patterns above and is left untouched.
        directives = [
            (r'\bcompliment\b',                                'give them a genuine, specific compliment'),
            (r'\b(?:thank you|thank-you|thanks)\b',            'thank them warmly'),
            (r'\b(?:apolog(?:y|ize|ise)|sorry)\b',             'apologize sincerely'),
            (r'\bhappy birthday\b|\bbirthday\b',               'wish them a happy birthday'),
            (r'\b(?:funny joke|joke)\b',                       'tell them a short, funny joke'),
            (r'\b(?:words of encouragement|encourag\w+)\b',    'offer them genuine words of encouragement'),
            (r'\b(?:congratulations|congrats|congratulate)\b', 'congratulate them'),
            (r'\bgood morning\b',                              'send a warm good morning message'),
            (r'\b(?:good night|goodnight)\b',                  'send a warm good night message'),
            (r'\bgood luck\b',                                 'wish them good luck'),
            (r'\bget well\b',                                  'send a kind get well message'),
        ]
        for pat, instruction in directives:
            if re.search(pat, lower):
                return instruction
        return None

    def _extract_scheduled_time(self, command: str) -> "_dt | None":
        """Parse 'at 4pm', 'in 30 minutes', 'at 9am tomorrow' etc."""
        lower = command.lower()
        now = _dt.now()

        # "in N hours/minutes"
        m = re.search(r'in\s+(\d+)\s+(hour|hours|hr|hrs|minute|minutes|min|mins)', lower)
        if m:
            n = int(m.group(1))
            unit = m.group(2)
            delta = timedelta(hours=n) if 'h' in unit else timedelta(minutes=n)
            return now + delta

        # "at H[:MM]am/pm [tomorrow]"
        m = re.search(r'at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)', lower)
        if m:
            hour   = int(m.group(1))
            minute = int(m.group(2)) if m.group(2) else 0
            ampm   = m.group(3)
            if ampm == 'pm' and hour != 12:
                hour += 12
            elif ampm == 'am' and hour == 12:
                hour = 0
            dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if 'tomorrow' in lower:
                dt += timedelta(days=1)
            elif dt <= now:
                dt += timedelta(days=1)
            return dt

        return None

    def _format_thread_for_voice(self, contact: str, messages: list[dict]) -> str:
        """Format a message thread as spoken output. Long messages are truncated for TTS."""
        if not messages:
            return f"No messages found from {contact}."
        lines = [f"Last {len(messages)} message{'s' if len(messages) != 1 else ''} with {contact}."]
        for msg in messages:
            who = "You" if msg.get('is_from_me') == 1 else contact
            text = msg.get('text', '').strip()
            if text:
                if len(text) > 150:
                    text = text[:150] + "..."
                lines.append(f"{who} said: '{text}'.")
        return " ".join(lines)

    def _format_thread_for_ui(self, contact: str, messages: list[dict]) -> str:
        """Format a message thread as a readable card for the web UI (full text, no truncation)."""
        if not messages:
            return f"No messages found from {contact}."
        sep = "─" * 21
        lines = [f"\U0001f4ac Messages with {contact}", sep]
        for msg in messages:
            who = "You" if msg.get('is_from_me') == 1 else contact
            text = msg.get('text', '').strip()
            if text:
                lines.append(f"{who}: {text}")
        lines.append(sep)
        return "\n".join(lines)

    def _handle_imessage(self, command: str) -> str | None:
        """Route an iMessage voice command to the right action."""
        from tools.imessage import (
            get_messages, send_message, draft_reply,
            schedule_message, cancel_scheduled_message,
        )
        # Clear any stale card so a non-read command can't re-emit a previous one.
        # When a thread is read below we stash the card here; the CALLER emits it
        # exactly once (never inside this method) — fixes the double-display bug.
        self._pending_thread_card = None
        lower = command.lower()

        # Don't route terminal/system/screen/clipboard questions to iMessage.
        # ("what did" is an iMessage read keyword but also appears in
        # "what did I just copy" → that belongs to the screen/clipboard handler.)
        TERMINAL_PHRASES = [
            "terminal command", "last command", "terminal do",
            "command do", "what did jarvis", "what did you",
            "i copy", "i copied", "just copy", "clipboard",
            "on my screen", "what am i working", "what are you seeing",
        ]
        if any(p in lower for p in TERMINAL_PHRASES):
            return None

        # ── Cancel an active reply watcher ────────────────────────────────────
        if any(p in lower for p in ("stop watching", "cancel the watch",
                                    "cancel watching", "stop the watch")):
            from tools.imessage import stop_reply_watcher
            stopped = stop_reply_watcher()
            self._active_reply_watcher = None
            self._watching_for_reply = None
            return "Stopped watching." if stopped else "I wasn't watching for anything."

        # ── Keep-me-posted follow-ups ─────────────────────────────────────────
        # "keep me updated on that", "let me know when she texts back", "monitor
        # that" — Leon is asking Jarvis to watch the conversation he's already
        # talking about. Resolve to an explicitly named contact if present, else
        # fall back to the active session contact (e.g. Rika). Runs before the
        # WAIT_FOR_REPLY block so these shorter follow-ups don't slip through to
        # Claude (who wrongly claims he can't monitor in real time).
        KEEP_UPDATED_PHRASES = [
            "keep me updated", "keep me posted", "let me know when",
            "notify me when", "alert me when", "watch for her",
            "watch for his", "watch for their", "monitor that",
            "stay on that", "texts back", "replies back",
            "when she texts", "when he texts", "when rika texts",
        ]
        if any(p in lower for p in KEEP_UPDATED_PHRASES):
            # Prefer an explicit name in the command, else the active contact.
            contact = self._resolve_active_contact(command)
            if contact:
                self._start_reply_watch(contact)
                self._watching_for_reply = contact
                print(f"[DBG iMSG HANDLER] keep-updated → watching {contact!r}")
                return f"On it — I'll flag you the moment {contact} replies."
            return "Who should I watch? Tell me who you're waiting on."

        # ── Wait-for-reply / monitor instructions ─────────────────────────────
        # "reply to whatever she says next", "let me know when she replies",
        # "wait for her reply" — Leon wants Jarvis to WATCH for an incoming reply,
        # not send anything now. Must run before everything else so "whatever she
        # says next" is never parsed as a contact name. A real background watcher
        # (tools.imessage.start_reply_watcher) polls chat.db and announces the reply.
        WAIT_FOR_REPLY_PATTERNS = [
            "reply to whatever she says", "reply to whatever he says",
            "reply to whatever they say", "reply to whatever she sends",
            "reply to whatever he sends", "respond to whatever she says",
            "respond to whatever he says", "answer whatever she says",
            "answer whatever she sends", "reply when she replies",
            "reply when he replies", "reply when they reply",
            "let me know when she replies", "let me know when he replies",
            "tell me when she replies", "tell me when he responds",
            "wait for her reply", "wait for his reply", "keep an eye on it",
            "watch for her reply", "watch for his reply",
        ]
        wait_match = (
            any(p in lower for p in WAIT_FOR_REPLY_PATTERNS)
            or re.search(r'\b(?:reply|respond|answer)\s+to\s+whatever\b', lower)
            or re.search(r'\bwhatever\s+\w+\s+(?:say|says|send|sends|text|texts|repl)', lower)
            or re.search(r'\b(?:reply|respond|answer)\s+(?:to\s+\w+\s+)?when\s+(?:she|he|they|\w+)\s+(?:repl|respond)', lower)
            # "wait for her reply" / "wait for Rika's reply" / "wait for Rika to reply"
            or re.search(r"\bwait for (?:[\w']+\s+)?(?:to\s+)?(?:repl|respond|text|get back|hit you back)", lower)
            # "let me know / tell me / notify me when Rika replies"
            or re.search(r"\b(?:let me know|tell me|notify me)\s+(?:the\s+\w+\s+|when\s+)[\w']+\s*(?:repl|respond|text|writes|messages|gets back)", lower)
            or re.search(r"\bwatch for [\w']+(?:'s)?\s+(?:repl|respond|text|message)", lower)
        )
        if wait_match:
            # Who to watch: an explicit name in "whatever <name> says" / "wait for
            # <name>" / "let me know when <name> …", else the active session contact.
            contact = None
            for pat in (r'whatever\s+([a-z]+)\s+(?:say|send|text|repl)',
                        r"wait for ([\w']+?)(?:'s)?\s+(?:to\s+)?(?:repl|respond|text)",
                        r"(?:let me know|tell me|notify me)\s+(?:the\s+\w+\s+|when\s+)([\w']+?)\s*(?:repl|respond|text|writes|messages)",
                        r"watch for ([\w']+?)(?:'s)?\s+(?:repl|respond|text|message)"):
                m = re.search(pat, lower)
                if m and m.group(1) not in PRONOUN_AND_NOISE_WORDS:
                    contact = m.group(1).strip("'s").title()
                    break
            contact = contact or self._active_imessage_contact
            self._watching_for_reply = contact
            print(f"[DBG iMSG HANDLER] wait-for-reply → watching {contact!r}")
            if contact:
                self._start_reply_watch(contact)
                return f"Got it — I'll watch for {contact}'s next message and flag it for you."
            return "Got it — but I'm not sure who to watch. Tell me who, and I'll keep an eye out."

        # ── "Rika replied" / "she replied" / "what did she say back" ──────────
        # Leon is signalling a fresh incoming message — read the latest one back
        # rather than treating it as a send. Runs before READ so "what did she
        # say back" isn't mis-handled by the generic "what did" read pattern.
        replied_trigger = (
            re.search(r'\breplied\b', lower)
            or re.search(r'\bdid\s+\w+\s+(?:reply|respond)\b', lower)
            or "say back" in lower
            or re.search(r'\b(?:she|he|they)\s+(?:respond|repl)', lower)
        )
        if replied_trigger:
            contact = None
            for pat in (r'replied to\s+([a-z][a-z ]{1,20}?)(?:\s|$)',
                        r'check if\s+([a-z]+)\s+(?:replied|responded)',
                        r'\bdid\s+([a-z]+)\s+(?:reply|respond)',
                        r'\b([a-z]+)\s+replied\b'):
                m = re.search(pat, lower)
                if m and m.group(1).strip() not in self._PRONOUNS:
                    contact = m.group(1).strip().title()
                    break
            contact = contact or self._resolve_active_contact(command)
            print(f"[DBG iMSG HANDLER] replied-trigger → contact={contact!r}")
            if not contact:
                return "Who should I check?"
            messages = get_messages(contact, count=3)
            if not messages:
                return f"No recent messages with {contact}."
            self._set_active_imessage(contact, messages)
            self._pending_thread_card = self._format_thread_for_ui(contact, messages)
            incoming = [m for m in messages if not m.get("is_from_me")]
            if not incoming:
                return f"Nothing new from {contact} — the last message was from you."
            last_in = (incoming[-1].get("text") or "").strip()
            return f"{contact} said: \"{last_in}\". Want me to draft a reply?"

        # ── Contextual reply from session memory ──────────────────────────────
        # "just answer what she said", "answer her", "you read it", "reply to that"
        # → use the active thread context and auto-draft; never ask Leon to repeat.
        CONTEXTUAL_REPLY = [
            "just answer what she said", "just answer what he said",
            "answer what she said", "answer what he said",
            "just reply to what she said", "reply to what she said",
            "reply to what he said", "answer her", "answer him", "answer them",
            "respond to her", "respond to him", "respond to them",
            "you read it", "you saw it", "just answer it", "just answer",
            "answer that", "answer it", "reply to that", "reply to it",
            "reply to her", "reply to him", "reply to them",
        ]
        if any(p in lower for p in CONTEXTUAL_REPLY):
            contact = self._resolve_active_contact(command)
            print(f"[DBG iMSG HANDLER] contextual-reply → contact={contact!r}")
            if not contact:
                return "Who should I reply to?"
            return self._draft_contextual_reply(contact)

        # READ: "read my messages from John" / "what did Sarah say"
        # Also handles Whisper mishearings: "reed"/"red" instead of "read"
        READ_PATTERNS = [
            "read", "reed", "red", "show", "last few",
            "recent", "messages from", "texts from",
            "what did", "what has", "any messages",
        ]
        if any(p in lower for p in READ_PATTERNS):
            contact = self._extract_contact(command)
            if not contact:
                # "show me" / "show me messages" with no contact → re-emit last thread if recent
                if any(p in lower for p in ("show me", "show messages", "show them")):
                    last = self._last_message_thread
                    if last and time.time() - last.get("t", 0) < 300:
                        self._pending_thread_card = self._format_thread_for_ui(last["contact"], last["messages"])
                        return f"Showing your messages with {last['contact']}."
                return "Who do you want to read messages from?"
            messages = get_messages(contact, count=5)
            if not messages:
                from tools.imessage import get_contact_suggestion
                suggestion = get_contact_suggestion(contact)
                if suggestion and suggestion.lower() != contact.lower():
                    self._stage_pending_action({
                        "kind": "contact_lookup",
                        "action": "read",
                        "contact": suggestion,
                        "original": contact,
                    })
                    return f"Couldn't find {contact}. Did you mean {suggestion}?"
                return (
                    f"No messages found from {contact}. "
                    "Make sure Full Disk Access is enabled for Terminal in System Settings."
                )
            # Dedup: if this exact thread was just read (within 3s) — i.e. the voice
            # pipeline and the websocket handler both ran this command — don't read
            # the whole thread aloud again. The UI card emit is deduped separately.
            last = self._last_message_thread
            if (last and (last.get("contact") or "").lower() == contact.lower()
                    and time.time() - last.get("t", 0) < 3):
                print(f"[DBG iMSG HANDLER] thread for {contact!r} read <3s ago — short reply")
                return f"Showing your messages with {contact}."
            self._set_active_imessage(contact, messages)
            # Stash the card — the caller (on_command / websocket) emits it once.
            self._pending_thread_card = self._format_thread_for_ui(contact, messages)
            return self._format_thread_for_voice(contact, messages)

        # DRAFT + SEND: "reply to John saying..." / "message Sarah saying..."
        _SEND_NOISE = {"a", "an", "the", "in", "my", "message", "text", "send", "imessage"}
        print(f"[DBG iMSG HANDLER] DRAFT branch check: {any(p in lower for p in ['reply to', 'respond to', 'message ', 'text ', 'imessage ', 'send a message'])!r}")
        print(f"[DBG iMSG HANDLER] lower={lower!r}")
        is_send_command = (
            any(p in lower for p in ["reply to", "respond to", "message ", "text ",
                                     "imessage ", "send a message"])
            or re.search(r'\bsend\s+\w+\s+a\s+(?:message|text)\b', lower)
            # "send Rika a compliment", "send Rika a thank you" — a directive with
            # no "message"/"text" keyword. Without this they fell through to Claude,
            # which (wrongly) claimed it couldn't access Contacts.
            or re.search(r'\b(?:send|text|message)\s+\w+\s+an?\s+\w', lower)
        )
        if is_send_command:
            # Strip a trailing "and <meta-instruction>" clause first, so the
            # contact is taken from "text Rika", not "text Rika and reply to what
            # she said" (where the inner "reply to" would mis-extract "what she").
            contact_src = re.split(
                r'\s+and\s+(?:reply|answer|respond|just)\b', command,
                maxsplit=1, flags=re.IGNORECASE,
            )[0]
            contact = self._extract_contact(contact_src)
            print(f"[DBG iMSG HANDLER] _extract_contact({contact_src!r}) → {contact!r}")
            # Reject contacts that are just noise words (e.g. "Send" from "send Daniel…")
            if not contact or contact.lower() in _SEND_NOISE:
                return "Who do you want to message?"
            instruction = self._extract_message_content(command)
            print(f"[DBG iMSG HANDLER] _extract_message_content → {instruction!r}")
            # A meta-instruction is a directive to read the thread and draft, not
            # literal text to send. Check the extracted content AND the raw command
            # ("text Rika and reply to what she said"), plus bare "reply/respond to X".
            if (self._is_meta_instruction(instruction)
                    or self._is_meta_instruction(command)
                    or (not instruction and ("reply" in lower or "respond" in lower))):
                print(f"[DBG iMSG HANDLER] meta-instruction → contextual draft "
                      f"(instruction={instruction!r})")
                return self._draft_contextual_reply(contact)
            if not instruction:
                self._pending_message_content_request = True
                self._pending_message_content_contact = contact
                return f"What do you want to say to {contact}?"

            # Resolve the contact up front. If they're genuinely not in Contacts,
            # say so specifically instead of drafting then failing at send time.
            from tools.imessage import (
                _resolve_contact_phone, _fuzzy_resolve_contact,
                _looks_like_phone_or_email,
            )
            if not _looks_like_phone_or_email(contact):
                _phone = _resolve_contact_phone(contact)
                print(f"[DBG iMSG HANDLER] _resolve_contact_phone({contact!r}) → {_phone!r}")
                if not _phone:
                    _matched, _phone = _fuzzy_resolve_contact(contact)
                    print(f"[DBG iMSG HANDLER] _fuzzy_resolve_contact({contact!r}) "
                          f"→ ({_matched!r}, {_phone!r})")
                    if not _phone:
                        return (
                            f"I couldn't find {contact} in your contacts. Want me to try a "
                            f"different spelling, or you can give me their number directly."
                        )

            # Parse any scheduled time up front so we can surface it in the
            # confirmation. Scheduled sends go through the SAME approval gate as
            # immediate sends — staging a _pending_message and requiring "send it"
            # — rather than firing into the scheduler unconfirmed. (Previously the
            # scheduled branch skipped approval entirely, so a scheduled message
            # went out with no confirmation ever required.)
            scheduled_time = self._extract_scheduled_time(command)
            thread = get_messages(contact, count=5)
            self._set_active_imessage(contact, thread)
            draft = draft_reply(contact, thread, instruction)

            if scheduled_time:
                self._stage_pending_message({"kind": "imessage", "contact": contact,
                                             "message": draft,
                                             "scheduled_time": scheduled_time})
                time_str = scheduled_time.strftime("%I:%M %p")
                return (f"Ready to schedule for {contact} at {time_str}: "
                        f"'{draft}'. Say send it to confirm.")
            else:
                self._stage_pending_message({"kind": "imessage", "contact": contact,
                                             "message": draft})
                return f"Ready to send to {contact}: '{draft}'. Say send it to confirm."

        # CANCEL SCHEDULED: "cancel my scheduled message"
        if "cancel" in lower and "scheduled" in lower:
            return "To cancel a specific scheduled message, tell me the ID. Say 'list scheduled' to see pending messages."

        return None

    # ── Self-coding agent ─────────────────────────────────────

    def _focus_mode_on(self):
        """Enable listener DND so room noise/TV can't interrupt a long task."""
        if hasattr(self, 'listener') and self.listener:
            self.listener.do_not_disturb = True
            print("[DBG VA] DND enabled for research task")
        self._emit_ui("jarvis", "Going into focus mode for research — say 'Jarvis stop' to interrupt.")
        try:
            gen_id = self.speaker.reset()
            self.speaker.speak("Going into focus mode. Say Jarvis stop to interrupt.", gen_id=gen_id)
        except Exception as e:
            print(f"[DBG VA] focus-mode TTS failed: {e}")

    def _focus_mode_off(self):
        """Restore normal listening after a long task completes."""
        if hasattr(self, 'listener') and self.listener:
            self.listener.do_not_disturb = False
            print("[DBG VA] DND disabled — research complete")
        try:
            gen_id = self.speaker.reset()
            self.speaker.speak("Research complete. Back to normal.", gen_id=gen_id)
        except Exception as e:
            print(f"[DBG VA] focus-mode TTS failed: {e}")

    def _on_cough_resume(self):
        """Called by AlwaysListener when a cough is confirmed.
        Re-speaks the last response from the beginning."""
        resp = self._interrupted_response
        if not resp:
            return
        self._interrupted_response = None
        print("[DBG VA] Auto-resuming after cough confirmed")
        try:
            self.speaker.soft_resume()
        except Exception:
            pass
        gen_id = self.speaker.reset()
        self._emit_ui("jarvis", resp)
        threading.Thread(
            target=lambda: self.speaker.speak(resp, gen_id=gen_id),
            daemon=True,
        ).start()

    def _run_with_focus(self, from_voice: bool, fn):
        """Run a long task wrapped in focus mode; always restores DND, even on error."""
        if from_voice:
            self._focus_mode_on()
        try:
            return fn()
        finally:
            if from_voice:
                self._focus_mode_off()

    # ── Autonomous phrase self-healer ─────────────────────────────

    @staticmethod
    def _autofix_handler_hint(command: str) -> str:
        return "mac_automation" if any(
            w in command.lower() for w in
            ["layout", "setup", "window", "arrange", "organize", "desktop",
             "app", "screen"]
        ) else ""

    def _run_autofix(self, command: str) -> None:
        """Background worker: call fix_routing with a 45s budget. On success,
        restart Jarvis so the new routing loads. On error/timeout, fall back to
        asking Leon what the phrase should do."""
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FTimeout
        hint = self._autofix_handler_hint(command)
        ex = ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(self.self_coder.fix_routing, command, hint)
        try:
            result = fut.result(timeout=45)
        except _FTimeout:
            print("[DBG VA] Auto-fix timed out (>45s) — falling back")
            ex.shutdown(wait=False)
            self._autofix_fallback(command)
            return
        except Exception as e:
            print(f"[DBG VA] Auto-fix raised: {e}")
            self._autofix_fallback(command)
            return
        ex.shutdown(wait=False)
        print(f"[DBG VA] Auto-fix result: {result[:160]!r}")
        if result and "FIXED" in result.upper():
            self._emit_ui("jarvis", "✅ Wired. Try again.")
            done = "Done. Try that again — I've added it."
            try:
                _g = self.speaker.reset()
                self.speaker.speak(done, gen_id=_g)
            except Exception as e:
                print(f"[DBG VA] autofix done TTS failed: {e}")
            self._emit_ui("jarvis", done)
            time.sleep(0.8)
            self.self_coder.restart_jarvis()
        else:
            self._autofix_fallback(command)

    def _autofix_fallback(self, command: str) -> None:
        """Auto-wiring didn't work — ask Leon what the phrase should do, and arm
        the teach-me flow so his answer is captured."""
        self._stage_pending_action({
            "kind": "pattern_gap_teach", "command": command, "response": ""})
        self._emit_ui("jarvis", "⚠ Couldn't auto-wire that one. What should it do?")
        msg = f"Couldn't wire that automatically. What should '{command}' do?"
        try:
            _g = self.speaker.reset()
            self.speaker.speak(msg, gen_id=_g)
        except Exception as e:
            print(f"[DBG VA] autofix fallback TTS failed: {e}")
        self._emit_ui("jarvis", msg)

    def _handle_self_code(self, command: str, progress_callback=None) -> str:
        if not self.self_coder:
            return "Self-coder not available."
        if self.server_set_mode:
            self.self_coder._set_mode = self.server_set_mode

        # Voice path = no external callback. Focus mode (DND + spoken
        # announcements) only applies when triggered by voice, not web chat.
        from_voice = progress_callback is None

        # Voice pipeline (no external callback) → speak major milestones aloud,
        # minor tool-step messages only hit the UI. Web server passes its own
        # progress_callback (broadcasts to chat clients) → use it as-is, no TTS.
        if progress_callback is not None:
            cb = progress_callback
        else:
            def cb(msg: str):
                self._emit_ui("jarvis", msg)
                # Only speak final completion, not intermediate steps
                FINAL_TRIGGERS = [
                    "research complete",
                    "completed in",
                    "tests passed",
                    "tests failed",
                    "ready to commit",
                    "changes reverted",
                    "restarted successfully",
                    "back to normal",
                ]
                if any(t in msg.lower() for t in FINAL_TRIGGERS):
                    try:
                        gen_id = self.speaker.reset()
                        self.speaker.speak(msg, gen_id=gen_id)
                    except Exception as e:
                        print(f"[DBG VA] progress TTS failed: {e}")
        progress_callback = cb

        lower = command.lower()

        if any(p in lower for p in ["what phrases have you fixed",
                                      "what have you learned recently",
                                      "what have you fixed", "phrases you've fixed",
                                      "phrases you fixed",
                                      "auto fixes", "auto-fixes"]):
            return self.self_coder.get_recent_auto_fixes(5)

        if any(p in lower for p in ["what have you built", "built recently",
                                      "recently built", "show me your builds",
                                      "what did you build"]):
            return self.self_coder.get_recent_reflections(5)

        if any(p in lower for p in ["restart yourself", "restart jarvis", "restart the server"]):
            return self.self_coder.restart_jarvis()

        if any(p in lower for p in ["revert changes", "undo changes",
                                      "undo that"]):
            return self.self_coder._revert_changes()

        if any(p in lower for p in ["test fix", "try it first",
                                      "test before commit"]):
            feature = re.sub(
                r'.*(?:test fix|try it first|test before commit)\s+',
                '', lower
            ).strip()
            return self.self_coder.test_fix(
                feature or "check and fix any issues",
                progress_callback=cb
            )

        # Recall existing knowledge
        if any(p in lower for p in ["what do you know about",
                                      "what did you research",
                                      "recall "]):
            topic = re.sub(
                r'.*(?:what do you know about|what did you research'
                r'|recall)\s+',
                '', lower
            ).strip()
            if topic:
                return self.self_coder.recall_knowledge(topic)

        if any(p in lower for p in ["read your logs", "check your logs"]):
            # Read-only — just report, never modify anything
            return self.self_coder.fix_from_logs(progress_callback=cb, read_only=True)

        if any(p in lower for p in ["fix your", "fix yourself",
                                      "debug yourself", "what's broken",
                                      "debug"]):
            # Fix locally, test, ask before committing
            return self.self_coder.test_fix(
                "Read the error logs and fix any issues you find. "
                "Do not commit — I will approve before committing.",
                progress_callback=cb
            )

        if any(p in lower for p in ["continue deep research",
                                      "resume research", "continue researching"]):
            topic = re.sub(
                r'.*(?:continue deep research|resume research'
                r'|continue researching)\s+',
                '', lower
            ).strip()
            if topic:
                return self._run_with_focus(
                    from_voice,
                    lambda: self.self_coder.deep_research(
                        topic,
                        progress_callback=cb
                    )
                )

        if any(p in lower for p in ["deep research", "comprehensive research",
                                      "exhaustive research", "research everything about"]):
            # Detect depth
            if "comprehensive" in lower:
                depth = "comprehensive"
            elif "exhaustive" in lower or "everything" in lower:
                depth = "exhaustive"
            else:
                depth = "deep"
            topic = re.sub(
                r'.*(?:deep research|comprehensive research|exhaustive research'
                r'|research everything about)\s+',
                '', lower
            ).strip()
            if topic:
                return self._run_with_focus(
                    from_voice,
                    lambda: self.self_coder.deep_research(
                        topic, depth=depth,
                        progress_callback=cb
                    )
                )

        if any(p in lower for p in ["learn about", "research "]):
            topic = re.sub(r'.*(?:learn about|research)\s+', '', lower).strip()
            if topic:
                return self._run_with_focus(
                    from_voice,
                    lambda: self.self_coder.research_and_learn(topic, progress_callback=progress_callback)
                )
            return "What do you want me to research?"

        if any(p in lower for p in ["commit your changes", "push to github", "save your changes"]):
            return self.self_coder.git_commit("Auto-commit from Jarvis voice command")

        if any(p in lower for p in ["add a feature", "add support for",
                                      "can you add", "add the ability"]):
            feature = re.sub(
                r'.*(?:add a feature|add support for|add the ability to|can you add)\s+',
                '', lower
            ).strip()
            if feature:
                # Code-writing build → safe harness (branch + test gate + PR),
                # never the unguarded auto-commit+restart default.
                return self.self_coder.autonomous_change(
                    f"Add this feature to Jarvis: {feature}",
                    progress_callback=progress_callback,
                )

        # Fallthrough: any remaining self_code phrase. route_task() classifies it
        # as a read-only inspection (→ cheap model, no build flow) or a code-writing
        # build (→ Opus + the safe branch/test/PR harness). Build is the safe
        # default on ambiguity, so a real code change never lands on the cheap path.
        return self.self_coder.route_task(command, progress_callback=progress_callback)

    # _pattern_gap_check and _initiative_check were folded into the unified gate
    # (_handle_pending_pattern_gap / _exec_initiative_accept; kinds
    # "pattern_gap_teach" / "initiative_accept"). Both now share the TTL +
    # strict-confirm logic in _pending_action_dispatch.

    def _handle_wit_command(self, lower: str) -> str | None:
        """Adjust persistent wit calibration by voice. Returns a spoken
        confirmation, or None if this isn't a wit command."""
        down = ("tone it down", "tone down", "less sass", "be more serious",
                "dial it back", "less personality", "be more professional",
                "less wit")
        up = ("be more yourself", "more yourself", "more sass", "be funnier",
              "more personality", "loosen up", "be more witty", "more wit")
        from memory.memory import adjust_wit_level, get_wit_level, WIT_LEVEL_MIN, WIT_LEVEL_MAX

        if any(p in lower for p in down):
            before = get_wit_level()
            if before <= WIT_LEVEL_MIN:
                return "I'm already as plain as I get, sir. Pure function."
            after = adjust_wit_level(-1)
            return f"Toning it down. Wit level {after}." + (
                " Strictly business now." if after == 0 else ""
            )
        if any(p in lower for p in up):
            before = get_wit_level()
            if before >= WIT_LEVEL_MAX:
                return "I'm already at maximum, sir. Any sharper and it'd leave a mark."
            after = adjust_wit_level(1)
            return f"As you wish. Wit level {after}." + (
                " Don't say I didn't warn you." if after == WIT_LEVEL_MAX else ""
            )
        return None

    def _proactive_followup_check(self, command: str) -> str | None:
        """Intercept a yes/no response to a proactive alert's 'Shall I…' offer.

        Returns the spoken result if the offer was accepted, a short ack if
        declined, or None to let the command flow through normal processing
        (covers both 'no pending offer' and 'this wasn't a yes/no')."""
        pending = self._pending_proactive
        if not pending:
            return None

        # Offer expires after 30 seconds.
        if time.time() > pending.get("expires", 0):
            self._pending_proactive = None
            return None

        if is_rejection(command):
            self._pending_proactive = None
            return "Very good, sir."

        if not is_acceptance(command):
            return None  # not a confirmation — handle as a normal command

        self._pending_proactive = None
        on_accept = pending.get("on_accept")
        if not callable(on_accept):
            return "Done, sir."
        try:
            result = on_accept()
            return result or "Done, sir."
        except Exception as e:
            print(f"[DBG VA] proactive follow-up failed: {e}")
            return "I ran into a problem with that, sir."

    # ── "Shall I…" anticipation layer ─────────────────────────

    def _maybe_offer_followup(self, command: str, action_type: str | None,
                              result: str | None) -> None:
        """After an info action is delivered, speak the next logical offer and arm
        the confirmation window. No-op when suppressed (quiet/meeting/chaining/
        already-implied) or when the action warrants no follow-up."""
        from core.followup_engine import (
            classify_followup, get_followup, already_implied_in_command,
        )

        # Chaining guard — never offer twice in a row.
        if self._followup_depth >= 1:
            print("[Followup] depth guard — suppressing chained offer")
            return
        # Don't talk over quiet mode or a meeting.
        if getattr(self.listener, "quiet_mode", False):
            return
        try:
            import core.ambient_context as ambient
            if ambient.is_in_meeting():
                return
        except Exception:
            pass
        # The user already asked for the next step — don't ask again.
        if already_implied_in_command(command):
            return

        key, ctx = classify_followup(action_type, command, result)
        offer = get_followup(key, ctx) if key else None
        if not offer:
            return

        # Intentional beat so the offer feels like a thought, not a tacked-on
        # sentence. Do not remove. The main response has already finished speaking.
        time.sleep(0.8)
        self._emit_ui("jarvis", offer)
        try:
            gid = self.speaker.reset()
            self.speaker.speak(offer, gen_id=gid)
        except Exception as e:
            print(f"[DBG VA] follow-up offer TTS failed: {e}")
            return
        self._awaiting_followup = {"key": key, "ctx": ctx, "expires": time.time() + 20}
        print(f"[Followup] offered {key!r} — window open 20s")

    def _followup_confirm_check(self, command: str, t0: float = 0.0,
                                turn=None) -> bool:
        """Handle the utterance that lands inside an open follow-up window.
        Returns True if it was consumed (yes/no) and the caller should stop;
        False to fall through to normal command processing."""
        from core.followup_engine import is_confirmation, is_denial

        pending = self._awaiting_followup
        if not pending:
            return False
        # Expired → drop silently and let the command process normally.
        if time.time() > pending.get("expires", 0):
            self._awaiting_followup = None
            return False

        if is_denial(command):
            self._awaiting_followup = None
            self._speak_followup_turn(command, "Got it.", t0)
            return True

        if is_confirmation(command):
            self._awaiting_followup = None
            key, ctx = pending.get("key"), pending.get("ctx", {})
            result, chain_action = self._execute_followup(key, ctx, turn=turn)
            self._speak_followup_turn(command, result or "Done.", t0)
            # Attempt to chain — suppressed by the depth guard we just tripped.
            self._maybe_offer_followup(command, chain_action, result)
            return True

        # Neither yes nor no — clear the offer, let the new command run normally.
        self._awaiting_followup = None
        return False

    def _speak_followup_turn(self, command: str, text: str, t0: float) -> None:
        self._emit_ui("user", command)
        self._emit_ui("jarvis", text)
        gid = self.speaker.reset()
        sess = conversation.session_id
        log_user_turn(sess, command)
        def _on_start(r=text):
            _log_jarvis(sess, r, t0, None, "followup")
        self.speaker.speak(text, gen_id=gid, on_audio_start=_on_start)
        conversation.add_user_message(command)
        conversation.add_assistant_message(text)

    def _execute_followup(self, key: str, ctx: dict,
                          turn=None) -> tuple[str | None, str | None]:
        """Run the accepted follow-up action. Returns (spoken_result, chain_action)
        where chain_action is the action_type the result would classify as (used
        only to demonstrate the chaining guard)."""
        self._followup_depth += 1
        try:
            if key == "email_read":
                return self._dispatch_action("reply to that email", "email",
                                            turn=turn), "email"
            if key == "email_list":
                return ("Tell me which one and what to do — reply, archive, or flag.",
                        None)
            if key == "calendar_read":
                event = ctx.get("event", "the meeting")
                return self._dispatch_action(
                    f"search key points to prep for {event}", "web_search",
                    turn=turn), "web_search"
            if key == "calendar_conflict":
                return ("I'd move the earlier event to the next free slot — say "
                        "'reschedule it' to confirm.", None)
            if key == "search_result":
                query = ctx.get("query", "")
                return self._dispatch_action(
                    f"{query} — go deeper with specifics", "web_search",
                    turn=turn), "web_search"
            if key == "file_read":
                return self._dispatch_action(
                    "summarize the key points of that file", "web_search",
                    turn=turn), None
            if key == "system_alert":
                return self._top_cpu_processes(), None
        except Exception as e:
            print(f"[DBG VA] follow-up execution failed: {e}")
            return "I ran into a problem with that, sir.", None
        return "Done.", None

    # ── Commitments / accountability ──────────────────────────

    def _handle_commitment(self, command: str) -> str | None:
        """Route an explicit commitment voice command (query/done/drop/snooze/add)."""
        from core.commitment_tracker import handle_command
        return handle_command(command)

    def _start_commitment_review(self, items: list) -> str:
        """Begin the 9pm one-by-one walk-through. Returns the first question."""
        queue = list(items or [])
        self._commitment_review = {
            "queue": queue, "idx": 0, "done": 0, "dropped": 0,
            "snoozed": 0, "phase": "ask", "expires": time.time() + 120,
        }
        return self._commitment_question()

    def _commitment_question(self) -> str:
        rv = self._commitment_review
        item = rv["queue"][rv["idx"]]
        rv["phase"] = "ask"
        return f"Did you {item['action']}?"

    def _commitment_review_step(self, command: str, t0: float = 0.0) -> bool:
        """Drive the debrief review. Returns True if the utterance was consumed."""
        from core.followup_engine import is_confirmation, is_denial
        from core.commitment_tracker import mark_status, snooze, parse_deadline
        from datetime import timedelta as _td

        rv = self._commitment_review
        if not rv:
            return False
        if time.time() > rv.get("expires", 0):
            self._commitment_review = None
            return False

        lower = command.lower().strip()
        item = rv["queue"][rv["idx"]]
        reply = None
        advance = False

        if rv["phase"] == "ask":
            if any(w in lower for w in ("snooze", "tomorrow", "later")):
                snooze(item["id"], (datetime.now().date() + _td(days=1)).isoformat())
                rv["snoozed"] += 1
                advance = True
            elif is_confirmation(command) or any(w in lower for w in ("did", "yeah", "done", "finished")):
                mark_status(item["id"], "done")
                rv["done"] += 1
                advance = True
            elif is_denial(command) or "not yet" in lower:
                rv["phase"] = "keepdrop"
                reply = "Keep it or drop it?"
            else:
                # Unrelated — end the review and let the command process normally.
                self._commitment_review = None
                return False
        elif rv["phase"] == "keepdrop":
            if any(w in lower for w in ("drop", "forget", "cancel", "remove")):
                mark_status(item["id"], "slipped")
                rv["dropped"] += 1
            # "keep" or anything else → leave it open
            advance = True

        if advance:
            rv["idx"] += 1
            if rv["idx"] >= len(rv["queue"]):
                remaining = len(rv["queue"]) - rv["done"] - rv["dropped"]
                reply = (f"Good. {rv['done']} checked off, "
                         f"{max(0, remaining)} still open.")
                self._commitment_review = None
            else:
                reply = self._commitment_question()

        if reply is None:
            reply = self._commitment_question()
        self._speak_followup_turn(command, reply, t0)
        return True

    @staticmethod
    def _top_cpu_processes() -> str:
        """Name the heaviest CPU consumers — without killing anything unprompted."""
        try:
            import psutil
            procs = []
            for p in psutil.process_iter(["name", "cpu_percent"]):
                try:
                    procs.append((p.info["name"] or "?", p.info["cpu_percent"] or 0.0))
                except Exception:
                    continue
            procs.sort(key=lambda x: x[1], reverse=True)
            top = ", ".join(n for n, _ in procs[:3]) or "nothing unusual"
            return f"The heaviest consumers are {top}. Tell me which to quit, sir."
        except Exception:
            return "I can't reach the process table, sir."

    # ── Focus timer ───────────────────────────────────────────

    def _handle_briefing_config(self, command: str) -> str | None:
        import re
        import config.config as cfg
        lower = command.lower()
        if "briefing" not in lower:
            return None
        if "set" in lower and "time" in lower:
            match = re.search(r'\b(?:to|at)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b', lower)
            if not match:
                return "Tell me the briefing time like 'set briefing time to 7am'."
            hour = int(match.group(1))
            minute = int(match.group(2) or 0)
            meridiem = match.group(3)
            if minute > 59:
                return "That briefing time doesn't look valid."
            if meridiem:
                if hour < 1 or hour > 12:
                    return "That briefing time doesn't look valid."
                if meridiem == "pm" and hour != 12:
                    hour += 12
                if meridiem == "am" and hour == 12:
                    hour = 0
            elif hour > 23:
                return "That briefing time doesn't look valid."
            value = f"{hour:02d}:{minute:02d}"
            config_path = Path(__file__).parent.parent / "config" / "config.py"
            text = config_path.read_text()
            text = re.sub(r"^MORNING_BRIEFING_TIME\s*=.*$", f"MORNING_BRIEFING_TIME = {value!r}", text, flags=re.MULTILINE)
            config_path.write_text(text)
            cfg.MORNING_BRIEFING_TIME = value
            return f"Morning briefing time set to {value} Calgary time."
        if any(p in lower for p in ["turn off", "disable", "stop"]):
            config_path = Path(__file__).parent.parent / "config" / "config.py"
            text = config_path.read_text()
            text = re.sub(r"^MORNING_BRIEFING_ENABLED\s*=.*$", "MORNING_BRIEFING_ENABLED = False", text, flags=re.MULTILINE)
            config_path.write_text(text)
            cfg.MORNING_BRIEFING_ENABLED = False
            return "Morning briefing auto-fire is off."
        if any(p in lower for p in ["turn on", "enable"]):
            config_path = Path(__file__).parent.parent / "config" / "config.py"
            text = config_path.read_text()
            text = re.sub(r"^MORNING_BRIEFING_ENABLED\s*=.*$", "MORNING_BRIEFING_ENABLED = True", text, flags=re.MULTILINE)
            config_path.write_text(text)
            cfg.MORNING_BRIEFING_ENABLED = True
            return "Morning briefing auto-fire is on."
        return None

    def _handle_exit_mode(self) -> str:
        """Explicit, recognized 'exit mode' command — returns Jarvis to idle from
        any sticky mode (learning/business/mission/focus). For focus it also tears
        down the DND/quiet suppression and cancels the timer (so it doubles as a
        focus-stop). Safe to call when already idle. The 30s auto-reset exclusion
        for the four sticky modes is intentionally left intact — this is the ONLY
        path that clears them early."""
        self._focus_timer_cancel.set()
        if self.listener:
            self.listener.do_not_disturb = False
            self.listener.quiet_mode = False
            self.listener.ui_muted = False
        if self.server_set_mode:
            self.server_set_mode("idle", {})
        return "Back to normal."

    def _handle_focus(self, command: str) -> str:
        import re
        import threading
        lower = command.lower()
        if any(p in lower for p in ["stop", "cancel", "end"]):
            self._focus_timer_cancel.set()
            if self.listener:
                self.listener.do_not_disturb = False
                self.listener.quiet_mode = False
                self.listener.ui_muted = False
            if self.server_set_mode:
                self.server_set_mode("idle", {})
            return "Focus session stopped. DND is off."

        m = re.search(r'(\d+)\s*(minute|min|hour|hr)', lower)
        minutes = int(m.group(1)) if m else 25
        if m and ('hour' in m.group(2) or 'hr' in m.group(2)):
            minutes *= 60
        if self.listener:
            # quiet_mode is the field the listener's quiet gate AND /api/status's
            # `muted` actually read; focus previously set only do_not_disturb +
            # ui_muted, leaving quiet_mode False — so the status showed unmuted and
            # the voice quiet gate never engaged. Pair all three, like the UI mute
            # button does. (Barge-in suppression is a SEPARATE gap — see report.)
            self.listener.do_not_disturb = True
            self.listener.quiet_mode = True
            self.listener.ui_muted = True
        if self.server_set_mode:
            self.server_set_mode("focus", {"minutes": minutes})
        self._focus_timer_cancel.clear()

        def _timer():
            if self._focus_timer_cancel.wait(minutes * 60):
                return
            if self.listener:
                self.listener.do_not_disturb = False
                self.listener.quiet_mode = False
                self.listener.ui_muted = False
            msg = f"Focus session complete. {minutes} minutes done."
            self._emit_ui("jarvis", msg)
            try:
                gen_id = self.speaker.reset()
                self.speaker.speak(msg, gen_id=gen_id)
            except Exception:
                pass
            if self.server_set_mode:
                self.server_set_mode("idle", {})

        threading.Thread(target=_timer, daemon=True).start()
        return (
            f"Focus session started — {minutes} minutes. "
            f"DND is on. I'll let you know when time's up."
        )

    # ── Workflow handler ──────────────────────────────────────

    def _handle_mission(self, command: str) -> str | None:
        if not self.mission_manager:
            return "Mission manager not available."
        from tools.missions import route_mission_command
        return route_mission_command(command, self.mission_manager)

    def _handle_workflow(self, command: str) -> str | None:
        if not self.workflow_engine:
            return "Workflow engine not available."
        from tools.workflows import route_workflow_command
        return route_workflow_command(command, self.workflow_engine)

    # ── Browser / vision / macro handlers ─────────────────────

    def _handle_browser(self, command: str, progress_callback=None,
                        turn=None) -> str | None:
        """``turn``: the caller's per-utterance TurnTaint (FIDES). Threaded so web
        content flagged by the output firewall taints this turn. Record-only for
        now — no browser kind is gated on that taint yet."""
        if not self.browser_agent:
            return "Browser agent not available."
        from tools.browser_agent import route_browser_command
        cb = progress_callback or (lambda m: self._emit_ui("jarvis", m))
        if self.server_set_mode:
            self.server_set_mode("browser", {"url": self.browser_agent.current_url()})
        return route_browser_command(command, self.browser_agent,
                                     progress_callback=cb, turn=turn)

    def _handle_vision(self, command: str, progress_callback=None) -> str | None:
        if not self.vision_control:
            return "Vision control not available."
        from tools.vision_control import route_vision_command
        # Long-running on-screen task → run inside focus mode for voice so room
        # noise can't interrupt it; web passes its own progress_callback.
        from_voice = progress_callback is None
        cb = progress_callback or (lambda m: self._emit_ui("jarvis", m))
        if self.server_set_mode:
            self.server_set_mode("vision", {})
        result = self._run_with_focus(
            from_voice,
            lambda: route_vision_command(command, self.vision_control, progress_callback=cb),
        )
        # If the vision loop paused at a destructive step, gate the resume through
        # the shared pending-action primitive (strict confirm + TTL) instead of
        # vision_control's old loose bare-"yes" in-module resume.
        if getattr(self.vision_control, "_pending", None) is not None:
            self._arm_vision_resume()
        return result

    def _handle_macro(self, command: str, progress_callback=None,
                      turn=None) -> str | None:
        if not self.macro_recorder:
            return "Macro recorder not available."
        from tools.macro_recorder import route_macro_command
        cb = progress_callback or (lambda m: self._emit_ui("jarvis", m))
        # FIDES: the turn is threaded in by the caller (the /ws loop or
        # on_command). No instance-attribute fallback — see on_command for why.
        return route_macro_command(command, self.macro_recorder, progress_callback=cb,
                                   assistant=self, turn=turn)

    def _handle_accessibility(self, command: str, progress_callback=None) -> str | None:
        if not self.accessibility_control:
            return "Accessibility control not available."
        from tools.accessibility_control import route_accessibility_command
        cb = progress_callback or (lambda m: self._emit_ui("jarvis", m))
        return route_accessibility_command(
            command, self.accessibility_control, progress_callback=cb)

    # Instagram personal DMs are not accessible via the Graph API.
    # Only business inbox messages (sent via Messenger Platform) are returned.
    # Options for the future: instagrapi (unofficial, ban risk) or AppleScript.
    # Revisit when on dedicated account. For now return honest error.

    def _handle_instagram(self, command: str) -> str | None:
        """Instagram personal DMs are inaccessible via the official Graph API."""
        return (
            "Instagram DMs aren't accessible via the official API for personal "
            "accounts — that's an Instagram restriction, not a Jarvis one. "
            "You'll need to send that one yourself."
        )

    # ── Mac Automation handler ────────────────────────────────

    def _handle_mac_automation(self, command: str) -> str | None:
        if not self.mac_automations:
            return "Mac automation engine not available."
        # Deepgram Flux (STT) appends sentence punctuation — "apply layout coding."
        # — and its interim accumulation can even double an utterance. The layout
        # name-extraction regexes below are end-anchored ("…\s*$") with an
        # [a-z\s] capture, so a single trailing "." makes them fail to extract the
        # name and fall through to "Which layout?". Strip trailing sentence
        # punctuation up front so voice and typed commands parse identically.
        command = re.sub(r'[\s.!?,;:]+$', '', command)
        lower = command.lower()

        # ── 0. DISK SPACE query ────────────────────────────────
        # Read-only report from the check_disk_space() helper. Placed first so
        # it can't be shadowed by a greedier layout/automation pattern below.
        if any(p in lower for p in [
            "disk space", "how much disk", "check my disk",
            "free disk space", "space on my disk", "space left on my",
        ]):
            return self.mac_automations.check_disk_space()

        # ── 0.5 GAMING layout ──────────────────────────────────
        # Routed explicitly before APPLY/stored-lookup: "apply gaming" / "start my
        # gaming" otherwise hit the saved-window-layout path and failed with "No
        # layout named 'gaming'" because gaming is a built-in layout action, not a
        # saved window arrangement. This fullscreens the frontmost app.
        if any(p in lower for p in [
            "gaming setup", "gaming mode", "start gaming", "start my gaming",
            "apply gaming", "game mode", "set up for gaming",
        ]):
            return self.mac_automations.execute_automation("gaming setup")

        # ── 1. SAVE layout ─────────────────────────────────────
        # Must be first — "save this as coding setup" must not reach
        # the stored-automation lookup that would execute the layout.
        SAVE_PHRASES = [
            "save this as", "save this layout", "save this setup",
            "save my layout", "save my setup",
            "save my current", "save current", "save as my",
            "remember this as", "remember this layout", "remember this setup",
            "store this layout", "keep this layout",
            "save a ", "save the current",
            "save how my screen", "save it as", "call this layout",
        ]

        def _extract_save_name(cmd: str) -> str:
            lower = cmd.lower()

            # Pattern 1: "as [the/my] X [layout/setup]" — most explicit, match first
            m = re.search(
                r'\bas\s+(?:the\s+|my\s+)?([a-z][a-z\s]+?)'
                r'(?:\s+(?:layout|setup))?\s*$',
                lower,
            )
            if m:
                name = m.group(1).strip()
                for noise in ["the", "my", "a", "an"]:
                    name = re.sub(rf'^\s*{noise}\s+', '', name)
                if len(name) > 1:
                    return name.strip()

            # Pattern 2: "called/named X"
            m = re.search(
                r'\b(?:called|named)\s+(?:my\s+)?([a-z][a-z\s]+?)'
                r'(?:\s+(?:layout|setup))?\s*$',
                lower,
            )
            if m:
                return m.group(1).strip()

            # Pattern 3: "save X layout/setup" — skip noise words before real name
            NOISE = {"my", "current", "this", "the", "a", "an",
                     "screen", "how", "exactly", "where", "is"}
            m = re.search(
                r'\bsave\s+((?:[a-z]+\s+)*)(?:layout|setup)',
                lower,
            )
            if m:
                words = [w for w in m.group(1).strip().split() if w not in NOISE]
                if words:
                    return " ".join(words)

            return "custom"

        if any(p in lower for p in SAVE_PHRASES):
            name = _extract_save_name(command)
            ctx = self.screen_watcher.get_context_string() if self.screen_watcher else ""
            return self.mac_automations.save_layout(name, ctx)

        # ── 2. APPLY named layout ──────────────────────────────
        APPLY_PHRASES = [
            "apply layout", "apply my layout", "apply my",
            "load layout", "load my layout",
            "restore layout", "restore my layout",
            "go back to", "switch to my",
            "use my", "activate layout",
            "start my", "launch my", "begin my",
            "set up for", "start coding", "start focus",
        ]
        if any(p in lower for p in APPLY_PHRASES):
            m = re.search(
                r'\b(?:apply|load|restore|use|activate|to|start|launch|begin)\s+'
                r'(?:my\s+)?(?:layout\s+)?([a-z][a-z\s]+?)'
                r'(?:\s+layout)?\s*$',
                lower,
            )
            if m:
                name = m.group(1).strip()
                for noise in ["my", "the", "saved", "custom"]:
                    name = re.sub(rf'\b{noise}\b', '', name).strip()
                if name:
                    result = self.mac_automations.apply_layout(name)
                    if result and "No layout" not in result and "found but no windows" not in result:
                        return result
                    # Try without trailing "setup" word (e.g. "coding setup" → "coding")
                    short = re.sub(r'\s*\bsetup\b\s*$', '', name).strip()
                    if short and short != name:
                        result2 = self.mac_automations.apply_layout(short)
                        if result2 and "No layout" not in result2 and "found but no windows" not in result2:
                            return result2
                    return result
            return "Which layout? Say 'apply layout [name]'."

        # ── 3. LIST automations ────────────────────────────────
        if any(p in lower for p in [
            "what automations", "list automations",
            "what can you automate", "show automations",
        ]):
            autos = self.mac_automations.list_automations()
            if not autos:
                return "No automations saved yet. Teach me some."
            lines = [f"I have {len(autos)} automations:"]
            for a in autos[:8]:
                lines.append(f"'{a['trigger']}' — {a['description'] or 'no description'}")
            return "\n".join(lines)

        # ── 4. LEARN new automation ────────────────────────────
        LEARN_PATTERNS = [
            "always do", "when i say", "remember that when",
            "teach you", "learn to", "from now on",
            "every time i say", "whenever i say",
        ]
        if any(p in lower for p in LEARN_PATTERNS):
            ctx = self.screen_watcher.get_context() if self.screen_watcher else {}
            return self.mac_automations.learn_from_instruction(command, ctx)

        # ── 5. CORRECTION patterns (put X on left/right) ──────
        CORRECTION_PATTERNS = [
            r'(?:no[,.]?\s+)?(?:i want|put|move)\s+'
            r'(\w[\w\s]+?)\s+on\s+the\s+(left|right)',
            r'(?:put|move)\s+(\w[\w\s]+?)\s+'
            r'(?:to\s+the\s+)?(left|right)(?:\s+side)?',
            r'(\w[\w\s]+?)\s+(?:should be|goes)\s+'
            r'(?:on\s+the\s+)?(left|right)',
        ]
        # App-name resolution is shared (tools/mac_apps.py) — case-insensitive +
        # fuzzy, so "vscode" / "vs code" / "VS Code" all resolve the same.
        from tools.mac_apps import resolve_app
        for pattern in CORRECTION_PATTERNS:
            m = re.search(pattern, lower)
            if m:
                app_name = resolve_app(m.group(1).strip())
                side = m.group(2)
                sw, sh = self.mac_automations._get_screen_size()
                half_w = sw // 2
                menu_bar = 25
                x = 0 if side == "left" else half_w
                disp_note = self.mac_automations._primary_display_note()
                if self.mac_automations._apply_window_layout(
                    app_name, x, menu_bar, half_w, sh - menu_bar
                ):
                    return f"Done. {app_name} moved to the {side}.{disp_note}"
                break

        # ── 6. CLOSE apps ──────────────────────────────────────
        if any(p in lower for p in ["close everything", "close all apps", "quit everything"]):
            keep = self._extract_keep_apps(command)
            # NEW gate: previously this quit every visible app immediately on a
            # loose keyword match. Now it stages a confirm through the shared
            # primitive, naming exactly which apps will close, and quits nothing
            # until the user gives a strict confirm.
            to_close, _to_keep = self.mac_automations.list_closeable_apps(keep or [])
            if not to_close:
                return ("Nothing to close — everything open is protected or in "
                        "your keep list.")
            armed = self._stage_pending_action({
                "kind": "bulk_app_close", "keep": keep or [], "to_close": to_close,
            })
            if not armed:
                return ("You've already got a close-everything request waiting — "
                        "say 'go ahead' to confirm it or 'cancel' first.")
            shown = ", ".join(to_close[:8])
            more = f", and {len(to_close) - 8} more" if len(to_close) > 8 else ""
            return (f"That will quit {len(to_close)} app"
                    f"{'s' if len(to_close) != 1 else ''}: {shown}{more}. "
                    f"Say 'go ahead' to confirm, or 'cancel' to keep them open.")

        # ── 7. Stored automation lookup (fuzzy match) ──────────
        stored = self.mac_automations.get_automation(command)
        if stored:
            def _prog(msg):
                self._emit_ui("jarvis", msg)
            return self.mac_automations.execute_automation(
                stored["trigger"], progress_callback=_prog,
            )

        # ── 8. Built-in layout shortcuts (most greedy — last) ──
        if any(p in lower for p in ["coding setup", "code setup", "set up for coding"]):
            # Try saved layout first; fall back to built-in
            for try_name in ["coding", "coding setup"]:
                result = self.mac_automations.apply_layout(try_name)
                if result and "No layout" not in result and "found but no windows" not in result:
                    return result
            return self.mac_automations.execute_automation("coding setup")
        if any(p in lower for p in ["clean my desktop", "clean desktop", "tidy my desktop"]):
            return self.mac_automations.execute_automation("clean desktop")
        if any(p in lower for p in ["organize downloads", "organize my downloads",
                                     "sort my downloads"]):
            return self.mac_automations.execute_automation("organize downloads")
        if any(p in lower for p in ["focus setup"]):
            return self.mac_automations.execute_automation("focus setup")

        return None

    def _extract_layout_name(self, command: str) -> str | None:
        m = re.search(
            r'\b(?:as|called|named|layout)\s+(?:my\s+)?([a-z][a-z\s]+?)(?:\s+layout)?\s*$',
            command.lower(),
        )
        return m.group(1).strip() if m else None

    def _extract_keep_apps(self, command: str) -> list[str]:
        lower = command.lower()
        if "except" not in lower:
            return []
        after = lower.split("except")[-1]
        words = re.findall(r'[a-z][a-z]+', after)
        KNOWN = {"cursor", "terminal", "safari", "chrome", "spotify",
                 "slack", "discord", "vscode", "iterm", "finder",
                 "notes", "mail", "arc", "firefox", "xcode"}
        return [w.title() for w in words if w in KNOWN]

    # ── Claude response builder ───────────────────────────────

    def _claude_response(
        self,
        voice_mode: bool = True,
        max_tokens: int = 180,
        action_context: str | None = None,
    ) -> str:
        global _response_count
        print(f"[DBG VA] Brain API called (voice_mode={voice_mode})")
        t0 = time.time()

        user_name = os.getenv("USER_NAME", "")
        screen_ctx = ""
        if self.screen_watcher:
            screen_ctx = self.screen_watcher.get_context_string()
        if screen_ctx:
            print(f"[DBG VA] Screen context: {screen_ctx!r}")
        system = conversation.get_system_prompt(
            voice_mode=voice_mode,
            user_name=user_name,
            screen_context=screen_ctx,
        )
        if action_context:
            system += f"\n\n[ACTION JUST COMPLETED]: {action_context}"
        if screen_ctx and ("Editing:" in screen_ctx or "Last cmd:" in screen_ctx):
            system += (
                f"\n\nCODING CONTEXT: {screen_ctx}\n"
                "Leon may say 'fix this', 'explain this', 'what's wrong here', "
                "'what did my last command do' — use the context above to answer "
                "without asking which file or what happened."
            )

        # Cap history at the last 6 messages (3 exchanges) so old unrelated
        # topics don't bleed into new responses (e.g. black holes context
        # contaminating a restaurant question asked several turns later).
        history = conversation.get_history()
        messages = build_api_messages(history[-6:] if len(history) > 6 else history)
        if not messages:
            return "I'm here — what do you need?"

        print("[TIMING] Brain API call start")
        try:
            resp = call_brain(
                messages=messages,
                system=system,
                model=BRAIN_MODEL_SIMPLE,
                fallback_model=MODEL_SIMPLE,
                max_tokens=max_tokens,
                # Same ceiling-sharing hazard as the streaming path above: this
                # defaults to max_tokens=180 with the full persona prompt.
                thinking=THINKING_OFF,
            )
            result = next((b.text for b in resp.content if hasattr(b, "text")), "")
            print(f"[TIMING] Brain API first token — {(time.time()-t0)*1000:.0f}ms")
            print(f"[DBG VA] Brain response received ({(time.time()-t0)*1000:.0f}ms): {result[:80]!r}")
            return result
        except Exception as e:
            print(f"[DBG VA] Brain API error: {e}")
            return f"Something went wrong: {e}"


if __name__ == "__main__":
    VoiceAssistant().start()
