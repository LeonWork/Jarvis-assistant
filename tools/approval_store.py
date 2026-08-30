"""
JARVIS APPROVAL STORE

Persisted, queryable backing for the destructive-action confirmation gate that
used to live in a single in-memory slot (voice_assistant._pending_message).

Why this exists
---------------
The old gate held ONE pending action at a time. Staging a new KIND while another
was already pending silently overwrote it — a documented sharp edge. It also lost
all pending state on restart and offered no way to ask "what's waiting?" or
"what did I approve last week?".

This module keeps the EXACT safety semantics of that gate (same exact-phrase
confirmation, same 120s / 4-turn TTL defaults, same set of gated kinds) while:
  • letting actions of DIFFERENT kinds coexist (fixes the cross-kind overwrite),
  • still REFUSING a second action of the SAME kind (unchanged behaviour) unless
    the caller opts into supersede-on-restage (the message-draft kinds, which may
    freely re-stage to update a draft),
  • persisting across restarts in jarvis.db, and
  • exposing get_pending() / get_history() for queries.

Expiry is LAZY: rows past their expires_at or max_turns are flipped to 'expired'
when queried via get_pending() — no background sweeper. get_focus() deliberately
does NOT lazy-expire, so the voice gate can still see a just-expired row and tell
the user "that expired" before resolving it.

Stored as DATA in the shared jarvis.db (table `approvals`), matching how
skill_library / workflows / macro_recorder manage their tables.
"""

import json
import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection  # noqa: E402  (path append above)

# Resolved/terminal statuses — everything except 'pending'.
PENDING = "pending"
CONFIRMED = "confirmed"
CANCELLED = "cancelled"
EXPIRED = "expired"


def _ensure_table():
    conn = get_connection()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS approvals (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            kind            TEXT    NOT NULL,
            payload         TEXT    NOT NULL DEFAULT '{}',   -- JSON
            staged_at       REAL    NOT NULL,
            expires_at      REAL    NOT NULL,
            turn_count      INTEGER NOT NULL DEFAULT 0,
            max_turns       INTEGER NOT NULL,
            status          TEXT    NOT NULL DEFAULT 'pending',
            resolved_at     REAL,
            confirm_phrases TEXT    NOT NULL DEFAULT '[]',   -- JSON list
            cancel_phrases  TEXT    NOT NULL DEFAULT '[]'    -- JSON list
        )
        """
    )
    conn.commit()
    conn.close()


_ensure_table()


def _row_expired(row, now: float) -> bool:
    """Past the time TTL OR the turn TTL. Matches the legacy gate's `>` checks:
    expires when now is PAST expires_at, or turn_count is GREATER THAN max_turns
    (so the Nth allowed turn does not yet expire)."""
    return now > row["expires_at"] or row["turn_count"] > row["max_turns"]


def is_expired(row) -> bool:
    """Public helper for callers holding a row (e.g. the voice gate's focus)."""
    return _row_expired(row, time.time())


def stage(kind: str, payload: dict, ttl_seconds: float, max_turns: int,
          confirm_phrases=(), cancel_phrases=(), allow_restage: bool = False):
    """Arm a pending action. Returns the new row id, or None if refused.

    Same-kind collision: if an un-expired pending action of the SAME kind exists,
    refuse (return None) — UNLESS allow_restage is True (message-draft kinds),
    in which case the existing one is superseded (marked 'cancelled') and the new
    draft replaces it. A same-kind row that has already expired is reaped and does
    NOT block staging. DIFFERENT kinds always coexist.
    """
    now = time.time()
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM approvals WHERE kind = ? AND status = ?",
            (kind, PENDING),
        ).fetchall()
        for r in rows:
            if _row_expired(r, now):
                conn.execute(
                    "UPDATE approvals SET status = ?, resolved_at = ? WHERE id = ?",
                    (EXPIRED, now, r["id"]),
                )
            elif allow_restage:
                conn.execute(
                    "UPDATE approvals SET status = ?, resolved_at = ? WHERE id = ?",
                    (CANCELLED, now, r["id"]),
                )
            else:
                conn.commit()
                return None  # un-expired same-kind already pending → refuse
        cur = conn.execute(
            """INSERT INTO approvals
                   (kind, payload, staged_at, expires_at, turn_count, max_turns,
                    status, confirm_phrases, cancel_phrases)
               VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)""",
            (kind, json.dumps(payload), now, now + ttl_seconds, max_turns,
             PENDING, json.dumps(list(confirm_phrases)),
             json.dumps(list(cancel_phrases))),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_focus():
    """The most-recently-staged still-pending row, WITHOUT lazy-expiring.

    Internal to the gate's confirm/cancel resolution: confirm/cancel phrases are
    shared across kinds, so they apply LIFO to the newest pending action. Returns
    a row even if it is past its TTL — the gate detects that via is_expired() and
    emits its 'that expired' message before resolving it. Returns None if nothing
    is pending.
    """
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT * FROM approvals WHERE status = ? ORDER BY staged_at DESC, id DESC LIMIT 1",
            (PENDING,),
        ).fetchone()
    finally:
        conn.close()


def get_pending(kind=None):
    """Pending, not-yet-expired rows (most recent first), lazily expiring on read.

    Any pending row past its expires_at or max_turns is flipped to 'expired'
    first, so the returned list reflects what is genuinely still actionable. Pass
    kind to filter. This is the query that backs "what's pending right now".
    """
    now = time.time()
    conn = get_connection()
    try:
        conn.execute(
            """UPDATE approvals SET status = ?, resolved_at = ?
                   WHERE status = ? AND (? > expires_at OR turn_count > max_turns)""",
            (EXPIRED, now, PENDING, now),
        )
        conn.commit()
        q = "SELECT * FROM approvals WHERE status = ?"
        params = [PENDING]
        if kind is not None:
            q += " AND kind = ?"
            params.append(kind)
        q += " ORDER BY staged_at DESC, id DESC"
        return conn.execute(q, params).fetchall()
    finally:
        conn.close()


def bump_turns():
    """Age every pending action by one unrelated conversational turn."""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE approvals SET turn_count = turn_count + 1 WHERE status = ?",
            (PENDING,),
        )
        conn.commit()
    finally:
        conn.close()


def resolve(approval_id: int, status: str) -> None:
    """Mark a row terminal ('confirmed' | 'cancelled' | 'expired')."""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE approvals SET status = ?, resolved_at = ? WHERE id = ?",
            (status, time.time(), approval_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_history(since=None, limit: int = 50):
    """Resolved (non-pending) rows, most recently resolved first.

    since: optional unix timestamp lower bound on resolved_at.
    """
    conn = get_connection()
    try:
        q = "SELECT * FROM approvals WHERE status != ?"
        params = [PENDING]
        if since is not None:
            q += " AND resolved_at >= ?"
            params.append(since)
        q += " ORDER BY resolved_at DESC, id DESC LIMIT ?"
        params.append(limit)
        return conn.execute(q, params).fetchall()
    finally:
        conn.close()
