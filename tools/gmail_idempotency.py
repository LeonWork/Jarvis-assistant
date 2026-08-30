"""Application-level send-idempotency for Gmail (Phase 3, #8).

Gmail's ``users.messages.send`` has NO native idempotency key, so a crash
between "user confirmed" and "Gmail accepted" could double-send if the user
manually retries the same confirmed request. This module records a request_id
+ outcome around the real send so a retry of the SAME request returns the prior
outcome instead of hitting Gmail again.

Persistence reuses the existing jarvis.db connection (memory.memory.get_connection)
and a small dedicated table — the same per-concern-table convention as
approval_store / workflow_store. No new persistence mechanism.

Design choice (favor NOT double-sending, per the invariant this closes):
  • before send → mark request_id SENDING
  • send succeeds → mark SENT (+ cache the result string)
  • send raises   → clear the row, so a genuine failure can be legitimately retried
  • retry sees SENT    → return cached result, do NOT re-send
  • retry sees SENDING → a prior attempt reached Gmail but never recorded
    completion; since Gmail gives us no idempotency token to make a safe retry,
    we do NOT re-send (a duplicate email is worse than a missed one here).
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from memory.memory import get_connection  # noqa: E402

SENDING = "sending"
SENT = "sent"


def _ensure_table():
    conn = get_connection()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gmail_send_log (
            request_id  TEXT    PRIMARY KEY,
            kind        TEXT    NOT NULL,
            status      TEXT    NOT NULL,   -- 'sending' | 'sent'
            result      TEXT,               -- cached outcome string once SENT
            created_at  REAL    NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


_ensure_table()


def _lookup(request_id: str):
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT * FROM gmail_send_log WHERE request_id = ?", (request_id,)
        ).fetchone()
    finally:
        conn.close()


def _begin(request_id: str, kind: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO gmail_send_log "
            "(request_id, kind, status, result, created_at) VALUES (?, ?, ?, NULL, ?)",
            (request_id, kind, SENDING, time.time()),
        )
        conn.commit()
    finally:
        conn.close()


def _complete(request_id: str, result: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE gmail_send_log SET status = ?, result = ? WHERE request_id = ?",
            (SENT, result, request_id),
        )
        conn.commit()
    finally:
        conn.close()


def _clear(request_id: str) -> None:
    conn = get_connection()
    try:
        conn.execute("DELETE FROM gmail_send_log WHERE request_id = ?", (request_id,))
        conn.commit()
    finally:
        conn.close()


def dedup_send(request_id, kind: str, do_send):
    """Run ``do_send()`` at most once per ``request_id``.

    ``do_send`` performs the actual Gmail API send and returns a result string;
    it is invoked only if this request_id has not already succeeded. Returns the
    send result (fresh or cached). If ``request_id`` is falsy, dedup is disabled
    and ``do_send`` always runs (backward-compatible with legacy callers).
    """
    if not request_id:
        return do_send()

    row = _lookup(request_id)
    if row is not None:
        if row["status"] == SENT:
            return row["result"]
        # SENDING: a prior attempt reached Gmail but never recorded completion.
        return "That message was already sent — not re-sending it."

    _begin(request_id, kind)
    try:
        result = do_send()
    except Exception:
        _clear(request_id)  # genuine failure → allow a legitimate retry
        raise
    _complete(request_id, result)
    return result
