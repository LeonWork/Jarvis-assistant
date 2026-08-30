"""
JARVIS CONVERSATION MANAGER
Rolling session history + system prompt assembly.
Singleton: from core.conversation_manager import conversation, build_api_messages
"""

import uuid
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import save_message, get_connection
from config.config import USER_NAME

_PROMPT_FILE = Path(__file__).parent.parent / "system_prompt.txt"  # project root
_MAX_TURNS = 20   # user+assistant pairs; cap = MAX_TURNS * 2 messages

# Phrases that signal a potentially irreversible / wide-blast-radius action.
# When one is present we prime Claude to pause and confirm — without changing
# any routing or tool dispatch.
_HIGH_RISK_PHRASES = (
    "delete all", "delete everything", "remove everything", "remove all",
    "factory reset", "format", "wipe", "erase everything",
    "send to everyone", "email everyone", "reply all",
    "post this publicly", "post publicly", "make this public",
    "uninstall all", "uninstall everything", "rm -rf",
)


def is_high_risk_command(text: str) -> bool:
    """True if the text contains a destructive / irreversible action phrase."""
    if not text:
        return False
    lower = text.lower()
    return any(phrase in lower for phrase in _HIGH_RISK_PHRASES)


_WIT_LEVEL_LABELS = {
    0: "pure function — no commentary, no asides",
    1: "minimal wit — pushback only on risky actions",
    2: "default J.A.R.V.I.S. personality",
    3: "maximum sass — frequent asides, sharper pushback, bolder opinions",
}


def _recent_memory_facts(limit: int = 5) -> str:
    """
    Last `limit` facts from the long_term_memory table as plain sentences.
    Used to fill the {memory_context} slot in the persona template.
    """
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT key, value FROM long_term_memory ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        conn.close()
        facts = [f"- {r['key']}: {r['value']}" for r in rows]
        return "\n".join(facts) if facts else "No stored memories yet."
    except Exception:
        return "No stored memories yet."


# ── Action → natural language ──────────────────────────────────

_ACTION_TEMPLATES: dict[str, str] = {
    # Spotify
    "spotify_play":    "Playing {track} on Spotify.",
    "spotify_queue":   "I've queued {track} on Spotify.",
    "spotify_pause":   "Paused.",
    "spotify_resume":  "Resumed.",
    "spotify_skip":    "Skipped to the next track.",
    "spotify_volume":  "Spotify volume at {level}.",
    # Apps / Mac
    "open_app":        "Opened {app}.",
    "close_app":       "Closed {app}.",
    "set_volume":      "Volume set to {level}.",
    "screenshot":      "Screenshot saved.",
    "lock_screen":     "Screen locked.",
    "sleep":           "Going to sleep.",
    # Calendar / Gmail
    "calendar_create": 'Added "{title}" to your calendar.',
    "gmail_send":      "Email sent to {to}.",
    "gmail_draft":     "Draft saved for {to}.",
    # Generic action keys used by dispatcher
    "spotify":         "{result}",
    "mac_control":     "{result}",
    "calendar":        "{result}",
    "email":           "{result}",
    "web_search":      "{result}",
    "action":          "{result}",
}


def _format_action(action: str, result) -> str:
    """Convert an (action, result) pair into a natural assistant sentence."""
    if isinstance(result, dict):
        r = result
    else:
        s = str(result).strip()
        if s and not s.startswith("{"):
            return s  # already a readable sentence
        r = {}

    tmpl = _ACTION_TEMPLATES.get(action)
    if tmpl:
        try:
            return tmpl.format(**r, result=r.get("result", str(result)))
        except (KeyError, IndexError):
            pass

    if isinstance(result, dict) and result:
        first_val = next(iter(result.values()))
        return f"Done — {str(first_val)}."
    return f"Done — {action.replace('_', ' ')}."


# ── API message helpers ────────────────────────────────────────

def build_api_messages(history: list[dict]) -> list[dict]:
    """
    Build a valid Claude API message list from conversation history.
    - Trims trailing assistant messages (API requires last message from user)
    - Merges consecutive same-role messages to prevent API validation errors
    """
    msgs = list(history)

    # Trim trailing assistant messages
    while msgs and msgs[-1]["role"] != "user":
        msgs.pop()

    if not msgs:
        return []

    # Merge consecutive same-role messages
    cleaned: list[dict] = []
    for msg in msgs:
        if cleaned and cleaned[-1]["role"] == msg["role"]:
            cleaned[-1] = {
                "role": msg["role"],
                "content": cleaned[-1]["content"] + "\n\n" + msg["content"],
            }
        else:
            cleaned.append(dict(msg))

    return cleaned


# ── Manager ───────────────────────────────────────────────────

class ConversationManager:
    def __init__(self):
        self._session_id: str = str(uuid.uuid4())
        self._history: list[dict] = []
        self._system_template: str = self._load_prompt()

    def _load_prompt(self) -> str:
        if _PROMPT_FILE.exists():
            return _PROMPT_FILE.read_text(encoding="utf-8")
        return ""

    def _trim(self) -> None:
        cap = _MAX_TURNS * 2
        if len(self._history) > cap:
            self._history = self._history[len(self._history) - cap:]

    def _persist(self, role: str, content: str) -> None:
        try:
            save_message(role, content, session_id=self._session_id)
        except Exception:
            pass

    # ── Public API ────────────────────────────────────────────

    def add_user_message(self, text: str) -> None:
        self._history.append({"role": "user", "content": text})
        self._trim()
        self._persist("user", text)
        self._guard_scan(text, direction="input", source="conversation")

    def add_assistant_message(self, text: str) -> None:
        self._history.append({"role": "assistant", "content": text})
        self._trim()
        self._persist("assistant", text)
        self._remember_turn(text)
        self._guard_scan(text, direction="output", source="conversation")

    def _guard_scan(self, text: str, *, direction: str, source: str) -> None:
        """Additive: hand content to the guardrails security layer for secret
        scanning. WARN mode — detection/logging only, never blocks or alters the
        message. Fire-and-forget and fully guarded so it can never affect the
        live conversation flow."""
        try:
            from core.guardrails import guard_scan
            guard_scan(text, direction=direction, source=source,
                       session_id=self._session_id)
        except Exception:
            pass

    def _remember_turn(self, assistant_text: str) -> None:
        """Additive (Phase 1): hand the just-completed turn to the semantic
        memory store. Pairs this assistant reply with the most recent user
        message. Fire-and-forget and fully guarded — this must never affect the
        live conversation flow, so any failure is swallowed. Does not touch the
        existing SQLite memory in any way."""
        try:
            last_user = ""
            for msg in reversed(self._history[:-1]):
                if msg["role"] == "user":
                    last_user = msg["content"]
                    break
            from memory.semantic_memory import remember_turn
            remember_turn(last_user, assistant_text, session_id=self._session_id)
        except Exception:
            pass

    def add_action_result(self, action: str, result) -> None:
        """
        Inject an action outcome as a natural assistant message.

        Examples:
            add_action_result("spotify", "Playing Blinding Lights by The Weeknd.")
            add_action_result("calendar", "You have 3 events today: ...")
            add_action_result("spotify_queue", {"track": "Blinding Lights"})
        """
        self.add_assistant_message(_format_action(action, result))

    def get_history(self) -> list[dict]:
        return list(self._history)

    def get_trimmed_history(self, intent: str = "convo") -> list[dict]:
        """
        Return only as much recent history as the intent needs, to avoid
        shipping up to MAX_TURNS*2 messages on every call.
            action → last 1 exchange (2 msgs) — just needs the latest turn
            hybrid → last 4 exchanges (8 msgs)
            convo  → last 3 exchanges (6 msgs) — enough for context
        """
        if intent == "action":
            return self._history[-2:]
        if intent == "hybrid":
            return self._history[-8:]
        return self._history[-6:]

    def get_system_prompt(
        self,
        voice_mode: bool = False,
        memory_context: str | None = None,
        user_name: str = "",
        screen_context: str = "",
    ) -> str:
        """
        Inject live runtime values into the J.A.R.V.I.S. persona template
        (system_prompt.txt). Stable template variables {name} {memory_context}
        {voice_addendum} are baked into the prefix; the per-call time and screen
        context are appended as a suffix so the prefix stays cache-stable.
        """
        now = datetime.now()
        hour = now.hour
        time_of_day = (
            "Morning"    if  5 <= hour < 12 else
            "Afternoon"  if 12 <= hour < 17 else
            "Evening"    if 17 <= hour < 21 else
            "Late night"
        )

        name = (user_name or USER_NAME or "Leon").strip() or "Leon"
        current_time = now.strftime("%I:%M %p").lstrip("0")

        if memory_context is None:
            memory_context = _recent_memory_facts()

        voice_addendum = (
            "\nResponses will be spoken aloud. Never use markdown, bullet points, "
            "or lists. Spell out numbers and abbreviations."
            if voice_mode else ""
        )

        # ── STABLE PREFIX (cacheable) ────────────────────────────────────────
        # Identity, personality, rules — byte-identical across every call within
        # a call-path. ONLY truly invariant values are baked in here: {name}
        # (per-user constant) and {voice_addendum} (constant per call-path:
        # always the same string for voice, always empty for text). Nothing that
        # changes between calls may appear before the cache breakpoint, or the
        # cached prefix stops matching and reads never hit. {memory_context} used
        # to live here, but it changes whenever a memory is saved — so it has
        # moved to the volatile suffix below, and its template slot now just
        # points there.
        stable = (
            self._system_template
            .replace("{name}", name)
            .replace(
                "{memory_context}",
                "Your stored memories are listed in the live context below, "
                "under STORED MEMORIES.",
            )
            .replace("{voice_addendum}", voice_addendum)
        )

        # ── VOLATILE SUFFIX (never cached) ───────────────────────────────────
        # Everything that can change within a session — time, memory facts,
        # wit/relationship counters, ambient + editor context, screen context.
        # Assembled separately and joined to the stable prefix with a single
        # boundary sentinel; api_client splits there and places the lone
        # cache_control breakpoint on the stable block.
        volatile = f"\n\nCURRENT TIME: {current_time} ({time_of_day})"

        # Stored memories — relocated here from the persona body so that saving a
        # new memory never invalidates the cached stable prefix.
        if memory_context and memory_context.strip():
            volatile += f"\n\n## STORED MEMORIES\n{memory_context}"

        # Live personality calibration + relationship history. Volatile so an
        # incrementing interaction count or a wit change never busts the cache.
        try:
            from memory.memory import get_wit_level, get_interaction_count
            wit_level = get_wit_level()
            interaction_count = get_interaction_count()
        except Exception:
            wit_level, interaction_count = 2, 0
        wit_label = _WIT_LEVEL_LABELS.get(wit_level, _WIT_LEVEL_LABELS[2])
        volatile += f"\n\nWIT CALIBRATION: level {wit_level}/3 — {wit_label}."
        volatile += (
            f"\n\nRELATIONSHIP: {interaction_count} conversations logged with {name} "
            "to date."
        )

        # High-risk priming: if the latest user turn looks destructive, tell
        # Claude to pause and confirm. Detection only — routing is untouched.
        last_user = next(
            (m["content"] for m in reversed(self._history) if m.get("role") == "user"),
            "",
        )
        if is_high_risk_command(last_user):
            volatile += (
                "\n\nHIGH-RISK ACTION: The user is about to do something potentially "
                "irreversible. Acknowledge you can do it, state the precise consequence, "
                "and ask for confirmation. Do not lecture — one sentence of caution maximum."
            )

        # Ambient situational awareness — what Leon is doing right now (changes
        # every ~15s).
        volatile += self._ambient_suffix()

        # Deep editor context (VS Code / Cursor) — live file, errors, tests.
        # Relevance-gated: only the heavyweight file snippet rides along when the
        # query is code-related or an error is present; otherwise a one-liner.
        volatile += self._editor_suffix(last_user)

        # Phase 2 semantic recall — relevant memories from PAST conversations,
        # surfaced automatically from the Mem0 store keyed on the latest user
        # turn. Bounded (top-K + min-score + char cap), audit-logged, and gated
        # by SEMANTIC_RECALL_ENABLED. Volatile by nature (query-dependent), so it
        # correctly sits after the cache breakpoint.
        volatile += self._recall_suffix(last_user)

        # Commitment acknowledgment — if one was just captured, weave a brief,
        # natural nod into the end of this response (one-shot; cleared on read).
        try:
            from core.commitment_tracker import pop_pending_ack
            ack = pop_pending_ack()
        except Exception:
            ack = None
        if ack:
            volatile += (
                f"\n\nA commitment was just detected in {name}'s last message: "
                f"\"{ack}\". At the end of your response, briefly acknowledge you've "
                "noted it — one short sentence, varied phrasing (e.g. 'Noted — I'll "
                "hold you to that.' or 'Logged. We'll revisit tonight.'). Never say "
                "'I've added that to your commitments list.'"
            )

        if screen_context:
            volatile += (
                "\n\nCURRENT SCREEN CONTEXT (use this silently — never mention you can "
                "see the screen unless asked):\n" + screen_context
            )

        # Join with the cache-split sentinel. api_client.call_claude splits on it
        # into [stable (cache_control), volatile] content blocks — the single
        # breakpoint sits exactly between the cached and uncached halves.
        from core.api_client import SYSTEM_CACHE_SPLIT
        return stable + SYSTEM_CACHE_SPLIT + volatile

    @staticmethod
    def _recall_suffix(last_user: str) -> str:
        """Phase 2: fetch semantically relevant past memories for the current
        turn and return a bounded block for the volatile suffix. Fully guarded —
        recall must never break or slow the live loop, so any failure yields ''
        and the conversation proceeds exactly as before."""
        if not (last_user or "").strip():
            return ""
        try:
            from memory.semantic_memory import recall_similar
            block, _injected = recall_similar(last_user)
            return block
        except Exception:
            return ""

    @staticmethod
    def _ambient_suffix() -> str:
        """Build the 'what Leon is doing right now' block from ambient_context.
        Cheap (dict lookup + format). Returns '' when there's nothing fresh to say
        or quiet mode is active."""
        try:
            import core.ambient_context as ambient
            snap = ambient.get_snapshot()
        except Exception:
            return ""
        if not snap or not snap.get("app"):
            return ""
        # Stale snapshot (loop not running / hung) — say nothing rather than lie.
        if time.time() - snap.get("_t", 0) > 60:
            return ""
        # Honor quiet mode.
        if snap.get("quiet"):
            return ""

        lines = ["\n\n## WHAT LEON IS DOING RIGHT NOW"]
        app = snap.get("app", "")
        window = snap.get("window")
        if snap.get("private"):
            lines.append("App: [private]")
        else:
            lines.append(f"App: {app}" + (f" — {window}" if window else ""))
            if snap.get("url"):
                lines.append(f"Browser: {snap['url']}")
            if snap.get("cwd"):
                lines.append(f"Directory: {snap['cwd']}")
            vsum = snap.get("vision_summary")
            vage = snap.get("vision_age_seconds")
            if vsum and vage is not None and vage < 300:
                lines.append(f"Screen context: {vsum}")
        if snap.get("in_meeting"):
            lines.append(
                "Leon is in a meeting. Be extremely brief — one-sentence answers "
                "only, unless he explicitly asks for more."
            )
        return "\n".join(lines)

    # Keywords that justify shipping the full file snippet along with the call.
    _CODE_QUERY_KEYWORDS = (
        "bug", "error", "fix", "this function", "this file", "what's wrong",
        "whats wrong", "what is wrong", "review", "explain this", "debug",
        "refactor", "test", "why isn't this", "why isnt this", "not working",
        "doesn't work", "doesnt work", "broken", "this code", "this line",
        "stack trace", "traceback", "exception", "lint",
    )

    @classmethod
    def _editor_suffix(cls, last_user: str) -> str:
        """Build the deep editor-context block from editor_context.

        Relevance gating (the key cost control): the full file snippet is only
        injected when the latest user turn is code-related OR an error is present.
        Otherwise this is just a one-line 'File: x.py (python, 847 lines)' lookup
        — no disk read, no token bloat on 'what's the weather'."""
        try:
            import core.editor_context as editor
            snap = editor.get_snapshot()
        except Exception:
            return ""
        if not snap or not snap.get("active_file") or snap.get("active_file") == "unknown":
            return ""
        # Stale (loop paused because editor isn't frontmost) — say nothing.
        if time.time() - snap.get("_t", 0) > 30:
            return ""

        active = snap.get("active_file", "")
        lang = snap.get("language", "")
        n = snap.get("line_count")
        has_errors = bool(snap.get("has_errors"))
        lower = (last_user or "").lower()
        code_query = any(k in lower for k in cls._CODE_QUERY_KEYWORDS)

        lines = ["\n\n## EDITOR CONTEXT (VS Code / Cursor — use silently)"]
        descriptor = f"{lang}, {n} lines" if n else lang
        lines.append(f"File: {active} ({descriptor})")

        # Errors ALWAYS surface, regardless of topic — but only as a one-line
        # nudge (the JARVIS-style unprompted mention), never the full file.
        if has_errors and snap.get("error_summary"):
            lines.append(f"⚠ Error: {snap['error_summary']}")
        if snap.get("test_status"):
            lines.append(f"Tests: {snap['test_status']}")

        # Full content only when the query is code-related (or, if there's an
        # error, when the user is actually asking about it).
        snippet = snap.get("content_snippet")
        if code_query and snippet and snippet not in ("[private]", "[file too large]"):
            lines.append(f"\nActive file content ({active}):\n```{lang}\n{snippet}\n```")
            term = snap.get("recent_terminal_output")
            if term:
                lines.append(f"\nRecent terminal output:\n```\n{term[-1500:]}\n```")
        elif snippet in ("[private]", "[file too large]"):
            lines.append(f"({snippet})")

        return "\n".join(lines)

    def clear_session(self) -> None:
        """Clear in-memory history and start a new session ID."""
        self._history.clear()
        self._session_id = str(uuid.uuid4())

    def reload_prompt(self) -> None:
        """Hot-reload system_prompt.txt without restarting."""
        self._system_template = self._load_prompt()

    @property
    def session_id(self) -> str:
        return self._session_id


# ── Singleton ─────────────────────────────────────────────────
conversation = ConversationManager()
