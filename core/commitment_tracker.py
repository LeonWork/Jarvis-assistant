"""
JARVIS COMMITMENT & ACCOUNTABILITY TRACKER
==========================================
Jarvis passively listens for commitments Leon makes in conversation, stores them,
and holds him accountable — a nightly debrief, a morning count, and voice commands
to review or close them out. No manual logging.

Extraction is two-stage so it costs nothing when there's nothing to find:
  Stage 1 — a microsecond regex over the utterance. If it doesn't hit, we stop.
  Stage 2 — only on a Stage-1 hit, a short Haiku call decides whether it's a real
            commitment (filtering rhetorical / hypothetical / past-tense lines)
            and extracts a clean action + deadline.

Everything here is defensive: extraction never raises into the voice pipeline and
emits nothing at INFO level when it finds nothing.
"""

from __future__ import annotations

import difflib
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection
from config.config import MODEL_FAST

MAX_OPEN_COMMITMENTS = 20
FUZZY_THRESHOLD = 0.6

# Set when a commitment is freshly stored; conversation_manager reads it once to
# weave a brief acknowledgment into the next response, then clears it.
_pending_ack: str | None = None

# Track the one-time "you have 20 open commitments" warning.
_warned_full = False


# ── Stage 1: fast local pattern match ─────────────────────────────────────────

COMMITMENT_PATTERNS = [
    r"\bI'll\b", r"\bI will\b", r"\bI'm going to\b", r"\bI am going to\b",
    r"\bI want to\b", r"\bI need to\b", r"\bI should\b", r"\bI have to\b",
    r"\bI've got to\b", r"\bI gotta\b", r"\bmy goal is\b", r"\bI plan to\b",
    r"\bI'm planning to\b", r"\bI promise\b", r"\bI commit to\b",
    r"\bremind me to\b", r"\bdon'?t let me forget\b",
]
_COMMITMENT_RE = re.compile("|".join(COMMITMENT_PATTERNS), re.IGNORECASE)


def looks_like_commitment(utterance: str) -> bool:
    return bool(utterance) and bool(_COMMITMENT_RE.search(utterance))


# ── DB helpers ────────────────────────────────────────────────────────────────

def _ensure_table() -> None:
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS commitments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            deadline TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'open',
            resolved_at DATETIME,
            source_utterance TEXT
        )
    """)
    conn.commit()
    conn.close()


def get_open_commitments() -> list[dict]:
    _ensure_table()
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM commitments WHERE status = 'open' ORDER BY "
        "CASE WHEN deadline IS NULL THEN 1 ELSE 0 END, deadline ASC, created_at ASC"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def add_commitment(action: str, deadline: str | None = None,
                   source: str | None = None) -> tuple[bool, str]:
    """Store a commitment. Returns (stored, message). Enforces the open-cap."""
    global _warned_full
    _ensure_table()
    action = (action or "").strip()
    if not action:
        return False, ""
    open_rows = get_open_commitments()
    # Dedup: don't store the same action twice while it's still open.
    for r in open_rows:
        if r["action"].lower().strip() == action.lower():
            return False, ""
    if len(open_rows) >= MAX_OPEN_COMMITMENTS:
        if not _warned_full:
            _warned_full = True
            return False, ("You have 20 open commitments, sir. Consider clearing "
                           "some before adding more.")
        return False, ""
    conn = get_connection()
    conn.execute(
        "INSERT INTO commitments (action, deadline, source_utterance) VALUES (?, ?, ?)",
        (action, deadline, source),
    )
    conn.commit()
    conn.close()
    _warned_full = False
    return True, action


def mark_status(commitment_id: int, status: str) -> None:
    _ensure_table()
    conn = get_connection()
    conn.execute(
        "UPDATE commitments SET status = ?, resolved_at = datetime('now') WHERE id = ?",
        (status, commitment_id),
    )
    conn.commit()
    conn.close()


def snooze(commitment_id: int, new_deadline: str | None) -> None:
    _ensure_table()
    conn = get_connection()
    conn.execute(
        "UPDATE commitments SET deadline = ?, status = 'open' WHERE id = ?",
        (new_deadline, commitment_id),
    )
    conn.commit()
    conn.close()


def fuzzy_find(query: str) -> dict | None:
    """Best fuzzy match (≥0.6) against open commitments' action text."""
    query = _strip_command_verbs(query)
    if not query:
        return None
    rows = get_open_commitments()
    if not rows:
        return None
    actions = [r["action"] for r in rows]
    matches = difflib.get_close_matches(query.lower(),
                                        [a.lower() for a in actions],
                                        n=1, cutoff=FUZZY_THRESHOLD)
    if matches:
        for r in rows:
            if r["action"].lower() == matches[0]:
                return r
    # Substring fallback — "VS Code" inside "finish the VS Code integration".
    for r in rows:
        a = r["action"].lower()
        if query.lower() in a or a in query.lower():
            return r
    return None


# ── Deadline parsing ──────────────────────────────────────────────────────────

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday",
             "friday", "saturday", "sunday"]


def parse_deadline(text: str | None) -> str | None:
    """Turn 'today'/'tomorrow'/'friday'/'2026-06-20' into an ISO date, else None."""
    if not text:
        return None
    t = text.lower().strip()
    if t in ("null", "none", ""):
        return None
    today = datetime.now().date()
    if t == "today":
        return today.isoformat()
    if t == "tomorrow":
        return (today + timedelta(days=1)).isoformat()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return t
    for i, wd in enumerate(_WEEKDAYS):
        if wd in t:
            delta = (i - today.weekday()) % 7
            delta = delta or 7  # "friday" said on a Friday means next Friday
            return (today + timedelta(days=delta)).isoformat()
    return None


def _human_deadline(iso: str | None) -> str:
    if not iso:
        return "no deadline"
    try:
        d = datetime.fromisoformat(iso).date()
    except Exception:
        return iso
    today = datetime.now().date()
    if d == today:
        return "today"
    if d == today + timedelta(days=1):
        return "tomorrow"
    if d < today:
        return "overdue"
    return d.strftime("%A")


def _is_due_or_overdue(iso: str | None) -> bool:
    if not iso:
        return False
    try:
        return datetime.fromisoformat(iso).date() <= datetime.now().date()
    except Exception:
        return False


# ── Stage 2: Haiku extraction (only on a Stage-1 hit) ─────────────────────────

def _extract_with_haiku(utterance: str) -> dict | None:
    from core.api_client import call_model
    prompt = (
        "Extract the commitment from this statement. Return JSON only.\n"
        "If it's a genuine commitment or intention, return:\n"
        '{"is_commitment": true, "action": "short description of what they '
        'committed to", "deadline": "today/tomorrow/friday/2026-06-20/null"}\n'
        "If it's not a real commitment (rhetorical, hypothetical, past tense), "
        'return:\n{"is_commitment": false}\n\n'
        f'Statement: "{utterance}"'
    )
    try:
        resp = call_model(
            messages=[{"role": "user", "content": prompt}],
            system="You extract commitments. Output only JSON, nothing else.",
            model=MODEL_FAST,
            max_tokens=100,
            timeout=8.0,
        )
        text = resp.content[0].text.strip()
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            return None
        return json.loads(m.group(0))
    except Exception:
        return None


def maybe_extract(utterance: str) -> str | None:
    """Two-stage passive extraction. Returns the stored action if one was found,
    else None. Never raises. Call this fire-and-forget (off the response path)."""
    global _pending_ack
    try:
        if not looks_like_commitment(utterance):
            return None
        data = _extract_with_haiku(utterance)
        if not data or not data.get("is_commitment"):
            return None
        action = (data.get("action") or "").strip()
        if not action:
            return None
        deadline = parse_deadline(data.get("deadline"))
        stored, _msg = add_commitment(action, deadline, source=utterance)
        if stored:
            _pending_ack = action
            print(f"[Commitment] stored: {action!r} (deadline={deadline})")  # not INFO-noisy
            return action
        return None
    except Exception as e:  # never leak into the voice pipeline
        print(f"[DBG Commitment] extract failed: {e}")
        return None


def pop_pending_ack() -> str | None:
    """Return and clear the freshly-stored commitment (for prompt acknowledgment)."""
    global _pending_ack
    ack, _pending_ack = _pending_ack, None
    return ack


# ── Voice command router ──────────────────────────────────────────────────────

_VERB_PREFIXES = (
    "mark ", "i finished ", "i've finished ", "ive finished ", "finished ",
    "done with ", "i'm done with ", "im done with ", "completed ", "complete ",
    "drop ", "forget about ", "cancel ", "snooze ", "add commitment ",
    "remind me to ", "don't let me forget to ", "dont let me forget to ",
    "log commitment ", "i finished the ", "done with the ",
)


def _strip_command_verbs(text: str) -> str:
    t = (text or "").strip().lower()
    for p in sorted(_VERB_PREFIXES, key=len, reverse=True):
        if t.startswith(p):
            t = t[len(p):]
            break
    t = re.sub(r"\bas done\b|\bas complete\b|\bas finished\b", "", t)
    t = re.sub(r"\bthe commitment\b|\bmy commitment\b", "", t)
    return t.strip(" .,")


def handle_command(command: str) -> str | None:
    """Route an explicit commitment voice command. Returns spoken text, or None
    to let the command fall through to normal processing."""
    lower = command.lower().strip()

    # Query — list open commitments grouped by deadline.
    if any(p in lower for p in (
        "what are my commitment", "what have i committed", "what did i commit",
        "show my commitment", "list my commitment", "my commitments",
        "show my goals", "my goals", "review my commitment", "what's on my list",
    )):
        return _speak_open_list()

    # Add directly — bypasses extraction entirely.
    m = re.search(r"\b(?:add commitment|log commitment|remind me to|"
                  r"don'?t let me forget to)\b\s+(.+)", command, re.IGNORECASE)
    if m:
        action = m.group(1).strip(" .,")
        deadline = parse_deadline(_sniff_deadline(lower))
        # Strip a trailing deadline word so it doesn't double up in the action.
        action = re.sub(
            r"\s*(?:\bby\b|\bon\b)?\s*(?:today|tomorrow|" + "|".join(_WEEKDAYS)
            + r"|\d{4}-\d{2}-\d{2})\s*$",
            "", action, flags=re.IGNORECASE).strip(" .,") or action
        stored, msg = add_commitment(action, deadline, source=command)
        if not stored:
            return msg or "I've already got that one, sir."
        when = _human_deadline(deadline)
        return (f"Noted — {action}." if when == "no deadline"
                else f"Noted — {action}, by {when}.")

    # Snooze — move a deadline.
    if lower.startswith("snooze ") or " snooze " in lower:
        target = fuzzy_find(command)
        new_dl = parse_deadline(_sniff_deadline(lower)) or \
            (datetime.now().date() + timedelta(days=1)).isoformat()
        if target:
            snooze(target["id"], new_dl)
            return f"Moved to {_human_deadline(new_dl)}."
        return "I couldn't find that one, sir."

    # Done — mark complete.
    if any(p in lower for p in (
        "mark ", "i finished", "ive finished", "i've finished", "done with",
        "i'm done with", "im done with", "completed ", "checked off",
    )):
        target = fuzzy_find(command)
        if target:
            mark_status(target["id"], "done")
            return f"Marked done: {target['action']}."
        return None  # no confident match — let it process normally

    # Drop — abandon.
    if any(p in lower for p in ("drop ", "forget about ", "cancel ")):
        target = fuzzy_find(command)
        if target:
            mark_status(target["id"], "slipped")
            return "Removed."
        return None

    return None


def _sniff_deadline(lower: str) -> str | None:
    for kw in ("today", "tomorrow", *_WEEKDAYS):
        if kw in lower:
            return kw
    m = re.search(r"\d{4}-\d{2}-\d{2}", lower)
    return m.group(0) if m else None


def _speak_open_list() -> str:
    rows = get_open_commitments()
    if not rows:
        return "Your slate's clean, sir — no open commitments."
    due, later = [], []
    for r in rows:
        (due if _is_due_or_overdue(r["deadline"]) else later).append(r)
    parts = [f"You have {len(rows)} open commitment{'s' if len(rows) != 1 else ''}."]
    if due:
        parts.append("Due now: " + ", ".join(r["action"] for r in due[:5]) + ".")
    if later:
        extras = later[:5]
        parts.append("Also on the list: "
                     + ", ".join(r["action"] for r in extras) + ".")
    return " ".join(parts)


# ── Debrief + morning briefing builders ───────────────────────────────────────

def build_debrief() -> tuple[str, list[dict]] | None:
    """Return (spoken_summary, items) for the 9pm check-in, or None if nothing's
    open."""
    rows = get_open_commitments()
    if not rows:
        return None
    slipped = [r for r in rows if _is_due_or_overdue(r["deadline"])]
    open_future = [r for r in rows if not _is_due_or_overdue(r["deadline"])]
    parts = [f"Evening check-in, sir. You have {len(rows)} open "
             f"commitment{'s' if len(rows) != 1 else ''}."]
    if slipped:
        parts.append("Due today and not yet marked done: "
                     + ", ".join(r["action"] for r in slipped) + ".")
    if open_future:
        parts.append("Still on the list: "
                     + ", ".join(r["action"] for r in open_future[:3]) + ".")
    parts.append("Want to go through them?")
    return " ".join(parts), rows


def morning_commitments_line() -> str | None:
    """One line for the 8:30 briefing: count of commitments due today."""
    rows = get_open_commitments()
    due_today = [r for r in rows if _is_due_or_overdue(r["deadline"])]
    if not due_today:
        return None
    n = len(due_today)
    return (f"You have {n} commitment{'s' if n != 1 else ''} due today — "
            "want me to run through them?")
