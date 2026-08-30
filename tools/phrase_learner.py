"""
JARVIS PHRASE LEARNER
Logs every command and learns Leon's natural speech patterns over time.
"""

import re
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))
from memory.memory import get_connection

SUGGESTION_THRESHOLD = 25


def _normalize_phrase(text: str) -> str:
    text = (text or "").lower().strip()
    text = re.sub(r"^(?:hey\s+)?jarvis[,\s]+", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" \t\r\n.,!?\"'")


# ── Built-in command phrases (collision guard source of truth) ───────────────
# A learned alias must never shadow a built-in fast-path answer. There is no
# single canonical table for these: the built-in "instant" phrases are defined
# inline in TWO places that are not identical —
#   • web/server.py         `_INSTANT`   (chat/WS path, 12 keys)
#   • voice/voice_assistant.py `INSTANT_MAP` (voice path, 9 keys)
# Neither is importable here (one is a function-local; importing voice_assistant
# would be circular). So this frozenset is the normalized UNION of both tables'
# current keys, and add_manual_phrase() rejects any alias that collides with it.
# TECH DEBT: if a key is added to either table, mirror it here — ideally both
# tables should one day derive their keys from this set (out of scope for the
# alias-collision-guard change that introduced it).
_BUILTIN_RAW_PHRASES = (
    # web/server.py _INSTANT
    "what time", "what's the time", "what is the time", "current time",
    "time is it", "tell me the time", "today's date", "what's today's",
    "what date", "what day", "what's today", "what year",
    # voice/voice_assistant.py INSTANT_MAP (extras beyond the above)
    # (all of INSTANT_MAP's keys are already covered by the _INSTANT list above)
)
BUILTIN_COMMAND_PHRASES = frozenset(
    _normalize_phrase(p) for p in _BUILTIN_RAW_PHRASES
)


def collides_with_builtin(phrase: str) -> bool:
    """True if `phrase` normalizes to a built-in fast-path command name."""
    return _normalize_phrase(phrase) in BUILTIN_COMMAND_PHRASES


def initialize_phrase_tables():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS command_history (
            id INTEGER PRIMARY KEY,
            raw_input TEXT NOT NULL,
            routed_to TEXT NOT NULL,
            was_correct INTEGER DEFAULT 1,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS phrase_patterns (
            id INTEGER PRIMARY KEY,
            phrase TEXT NOT NULL,
            normalized TEXT NOT NULL,
            intent TEXT NOT NULL,
            success_count INTEGER DEFAULT 1,
            notified INTEGER DEFAULT 0,
            last_used DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(normalized, intent)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS learned_phrase_aliases (
            id INTEGER PRIMARY KEY,
            phrase TEXT NOT NULL,
            normalized TEXT NOT NULL UNIQUE,
            target TEXT NOT NULL,
            target_type TEXT DEFAULT 'command',
            use_count INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            last_used DATETIME
        )
    """)
    # migrate existing tables that lack the notified column
    try:
        conn.execute("ALTER TABLE phrase_patterns ADD COLUMN notified INTEGER DEFAULT 0")
        conn.commit()
    except Exception:
        pass
    conn.commit()
    conn.close()


def log_phrase(raw_input: str, routed_to: str):
    """Log every command and update frequency tracking."""
    if not raw_input or not routed_to:
        return
    try:
        conn = get_connection()
        conn.execute(
            "INSERT INTO command_history (raw_input, routed_to) VALUES (?, ?)",
            (raw_input.strip(), routed_to)
        )
        normalized = _normalize_phrase(raw_input)
        conn.execute("""
            INSERT INTO phrase_patterns (phrase, normalized, intent, success_count, last_used)
            VALUES (?, ?, ?, 1, CURRENT_TIMESTAMP)
            ON CONFLICT(normalized, intent) DO UPDATE SET
                success_count = success_count + 1,
                last_used = CURRENT_TIMESTAMP
        """, (raw_input.strip(), normalized, routed_to))
        conn.commit()
        conn.close()
    except Exception:
        pass  # never let logging crash the server


def get_top_patterns(limit: int = 20) -> list:
    try:
        conn = get_connection()
        rows = conn.execute("""
            SELECT phrase, intent, success_count, last_used
            FROM phrase_patterns
            ORDER BY success_count DESC
            LIMIT ?
        """, (limit,)).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def add_manual_phrase(phrase: str, target: str, target_type: str = "command") -> str:
    """Teach Jarvis that one phrase should expand to a command or fixed response."""
    phrase = (phrase or "").strip()
    target = (target or "").strip()
    target_type = target_type if target_type in {"command", "response"} else "command"
    normalized = _normalize_phrase(phrase)
    if not normalized or not target:
        return "Tell me the phrase and what it should mean."
    # Collision guard: a learned alias must not shadow a built-in command.
    # Built-ins win at dispatch (see the precedence reorder in web/server.py and
    # voice_assistant.py), so teaching this alias could never take effect — reject
    # it up front with a clear message instead of silently storing a dead row.
    if normalized in BUILTIN_COMMAND_PHRASES:
        return (
            f"'{phrase}' is a built-in command, so I can't teach an alias for it — "
            f"built-in commands always take priority. Try a different phrase."
        )
    try:
        conn = get_connection()
        conn.execute("""
            INSERT INTO learned_phrase_aliases (phrase, normalized, target, target_type)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(normalized) DO UPDATE SET
                phrase = excluded.phrase,
                target = excluded.target,
                target_type = excluded.target_type
        """, (phrase, normalized, target, target_type))
        conn.commit()
        conn.close()
    except Exception:
        return "I couldn't save that phrase."
    if target_type == "response":
        return f"Learned. When you say '{phrase}', I'll say '{target}'."
    return f"Learned. When you say '{phrase}', I'll treat it as '{target}'."


def resolve_learned_phrase(command: str) -> dict | None:
    """Return a manually taught alias for an exact phrase match."""
    normalized = _normalize_phrase(command)
    if not normalized:
        return None
    try:
        conn = get_connection()
        row = conn.execute("""
            SELECT phrase, target, target_type, use_count
            FROM learned_phrase_aliases
            WHERE normalized = ?
        """, (normalized,)).fetchone()
        if not row:
            conn.close()
            return None
        conn.execute("""
            UPDATE learned_phrase_aliases
            SET use_count = use_count + 1, last_used = CURRENT_TIMESTAMP
            WHERE normalized = ?
        """, (normalized,))
        conn.commit()
        conn.close()
        return dict(row)
    except Exception:
        return None


def parse_teach_command(command: str) -> tuple[str, str, str] | None:
    """Parse natural teaching commands like: when I say 'x', I mean 'y'."""
    text = (command or "").strip()
    command_patterns = [
        r"""(?:teach|remember)\s+(?:this\s+)?(?:phrase|command)?\s*['"](.+?)['"]\s+(?:means|as|to mean|should mean)\s*['"](.+?)['"]\s*$""",
        r"""when\s+i\s+say\s+['"](.+?)['"]\s*,?\s*(?:i\s+mean|it\s+means|treat\s+it\s+as|run|do)\s+['"](.+?)['"]\s*$""",
        r"""if\s+i\s+say\s+['"](.+?)['"]\s*,?\s*(?:i\s+mean|it\s+means|treat\s+it\s+as|run|do)\s+['"](.+?)['"]\s*$""",
        r"""when\s+i\s+say\s+(.+?)\s*,?\s+(?:i\s+mean|it\s+means|treat\s+it\s+as|run|do)\s+(.+?)\s*$""",
        r"""if\s+i\s+say\s+(.+?)\s*,?\s+(?:i\s+mean|it\s+means|treat\s+it\s+as|run|do)\s+(.+?)\s*$""",
    ]
    response_patterns = [
        r"""when\s+i\s+say\s+['"](.+?)['"]\s*,?\s*(?:say|respond|reply)\s+['"](.+?)['"]\s*$""",
        r"""if\s+i\s+say\s+['"](.+?)['"]\s*,?\s*(?:say|respond|reply)\s+['"](.+?)['"]\s*$""",
        r"""when\s+i\s+say\s+(.+?)\s*,?\s+(?:say|respond|reply)\s+(.+?)\s*$""",
        r"""if\s+i\s+say\s+(.+?)\s*,?\s+(?:say|respond|reply)\s+(.+?)\s*$""",
    ]
    # Response patterns FIRST: a "say/respond/reply" alias body can contain words
    # like "do" that would otherwise be mis-caught by a command connector.
    for pattern in response_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip(), match.group(2).strip(), "response"

    for pattern in command_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip(), match.group(2).strip(), "command"
    return None


def get_learned_context() -> str:
    """Returns a context string injected into Claude's memory."""
    patterns = get_top_patterns(15)
    aliases = []
    try:
        conn = get_connection()
        aliases = conn.execute("""
            SELECT phrase, target, target_type, use_count
            FROM learned_phrase_aliases
            ORDER BY COALESCE(last_used, created_at) DESC
            LIMIT 15
        """).fetchall()
        conn.close()
    except Exception:
        aliases = []
    if not patterns and not aliases:
        return ""
    lines = ["LEARNED PHRASES (Leon's usage patterns):"]
    for p in patterns:
        lines.append(f"  '{p['phrase']}' → {p['intent']} ({p['success_count']} uses)")
    for a in aliases:
        mode = "say" if a["target_type"] == "response" else "means"
        lines.append(f"  '{a['phrase']}' {mode} '{a['target']}' ({a['use_count']} uses)")
    return "\n".join(lines)


def get_pending_suggestion() -> str | None:
    """Return a nudge once per phrase when it crosses the suggestion threshold."""
    try:
        conn = get_connection()
        row = conn.execute("""
            SELECT id, phrase, intent, success_count FROM phrase_patterns
            WHERE success_count >= ? AND notified = 0
            ORDER BY last_used DESC LIMIT 1
        """, (SUGGESTION_THRESHOLD,)).fetchone()
        if not row:
            conn.close()
            return None
        # Mark as notified so this never fires again for this phrase
        conn.execute("UPDATE phrase_patterns SET notified = 1 WHERE id = ?", (row['id'],))
        conn.commit()
        conn.close()
        return (
            f"Heads up — I've noticed you say '{row['phrase']}' a lot "
            f"({row['success_count']} times). I'll keep routing that automatically."
        )
    except Exception:
        return None


def forget_phrase(phrase: str) -> str:
    try:
        conn = get_connection()
        normalized = _normalize_phrase(phrase)
        conn.execute(
            "DELETE FROM phrase_patterns WHERE normalized = ?",
            (normalized,)
        )
        conn.execute(
            "DELETE FROM learned_phrase_aliases WHERE normalized = ?",
            (normalized,)
        )
        conn.commit()
        conn.close()
    except Exception:
        pass
    return f"Forgot the pattern for '{phrase}'."


def show_learned_patterns() -> str:
    patterns = get_top_patterns(10)
    aliases = []
    try:
        conn = get_connection()
        aliases = conn.execute("""
            SELECT phrase, target, target_type, use_count
            FROM learned_phrase_aliases
            ORDER BY COALESCE(last_used, created_at) DESC
            LIMIT 10
        """).fetchall()
        conn.close()
    except Exception:
        aliases = []
    if not patterns and not aliases:
        return "I haven't learned any patterns yet — keep talking to me and I'll adapt."
    lines = ["Here's what I've learned about how you talk to me:\n"]
    for a in aliases:
        mode = "say" if a["target_type"] == "response" else "means"
        lines.append(f"  '{a['phrase']}' {mode} '{a['target']}' ({a['use_count']} uses)")
    for p in patterns:
        lines.append(f"  '{p['phrase']}' → {p['intent']} ({p['success_count']} uses)")
    return "\n".join(lines)


def route_phrase_command(command: str) -> str | None:
    lower = command.lower()

    taught = parse_teach_command(command)
    if taught:
        phrase, target, target_type = taught
        return add_manual_phrase(phrase, target, target_type)

    if any(p in lower for p in ["what have you learned", "what did you learn",
                                  "learned about me", "my patterns", "what you know"]):
        return show_learned_patterns()

    if "forget" in lower and any(w in lower for w in ["phrase", "means", "pattern", "alias", "that"]):
        # "forget that X means Y" / "forget X means" → capture X before "means"
        m = re.search(r"forget (?:that )?['\"]?(.+?)['\"]?\s+means", lower)
        if not m:
            # "forget the phrase X" / "forget the alias X" / "forget the pattern X"
            m = re.search(r"forget (?:the |that )?(?:phrase|alias|pattern)\s+['\"]?(.+?)['\"]?\s*$", lower)
        if not m:
            # bare "forget X"
            m = re.search(r"forget\s+['\"]?(.+?)['\"]?\s*$", lower)
        if m:
            return forget_phrase(m.group(1).strip())

    return None
