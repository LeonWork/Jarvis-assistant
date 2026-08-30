"""
JARVIS SECURITY-EVENTS AUDIT STORE

Persisted, queryable audit trail for the guardrails/security scanning layer
(core/guardrails.py). Every scan — pass OR flag — is recorded here so the
WARN-mode rollout can be reviewed on real traffic before any blocking behaviour
is ever switched on.

Why this exists
---------------
The guardrails engine runs on live conversation input, the assistant reply,
self-coder-generated code, and outbound email. In WARN mode it changes nothing;
its only output is this trail. Being able to ask "what fired, on what kind of
content, how often, with how many false positives" is the whole point of the
detection-first rollout — you cannot responsibly flip a scanner to BLOCK without
it.

What is (and is NOT) stored
---------------------------
METADATA ONLY. When a secret is detected we store the detector name, the line it
was on, and a NON-reversible fingerprint (sha256 prefix of the matched token) —
never the raw secret. The scanned content itself is never persisted; only its
length and a sha256 (for correlating repeat scans of the same payload). This is
deliberate: an audit table that stored the very secrets it flagged would be a
worse leak than the one it is meant to catch.

Stored as DATA in the shared jarvis.db (table `security_events`), matching how
approval_store / skill_library / macro_recorder manage their tables.
"""

import json
import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection  # noqa: E402  (path append above)

# Verdicts.
PASS = "pass"
FLAG = "flag"


def _ensure_table():
    conn = get_connection()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS security_events (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            ts             REAL    NOT NULL,
            direction      TEXT    NOT NULL,           -- 'input' | 'output'
            source         TEXT    NOT NULL,           -- 'conversation' | 'self_coder' | 'gmail' | ...
            scanner        TEXT    NOT NULL,           -- 'secrets'
            verdict        TEXT    NOT NULL,           -- 'pass' | 'flag'
            mode           TEXT    NOT NULL,           -- 'warn' (this session never blocks)
            finding_count  INTEGER NOT NULL DEFAULT 0,
            findings       TEXT    NOT NULL DEFAULT '[]', -- JSON: [{type,line,fingerprint}] — metadata, NEVER the raw secret
            content_len    INTEGER NOT NULL DEFAULT 0,
            content_sha256 TEXT,                        -- hash of scanned content for correlation (not reversible)
            session_id     TEXT,
            latency_ms     REAL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_security_events_ts ON security_events(ts)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_security_events_verdict ON security_events(verdict)"
    )
    conn.commit()
    conn.close()


_ensure_table()


def record(
    *,
    direction: str,
    source: str,
    scanner: str,
    verdict: str,
    mode: str,
    finding_count: int = 0,
    findings=None,
    content_len: int = 0,
    content_sha256: str = "",
    session_id: str = "",
    latency_ms: float = 0.0,
) -> int | None:
    """Append one scan result. Returns the new row id, or None on failure.

    Fully guarded: an audit-write failure must never break the flow being
    audited, so callers get None rather than an exception.
    """
    try:
        conn = get_connection()
        try:
            cur = conn.execute(
                """INSERT INTO security_events
                       (ts, direction, source, scanner, verdict, mode,
                        finding_count, findings, content_len, content_sha256,
                        session_id, latency_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    time.time(), direction, source, scanner, verdict, mode,
                    int(finding_count), json.dumps(findings or []),
                    int(content_len), content_sha256 or "", session_id or "",
                    float(latency_ms),
                ),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()
    except Exception:
        return None


def get_recent(limit: int = 50, verdict: str | None = None, source: str | None = None):
    """Most-recent scan rows first. Optionally filter by verdict/source.

    Backs "show me the last N guardrail events" review queries.
    """
    conn = get_connection()
    try:
        q = "SELECT * FROM security_events"
        clauses, params = [], []
        if verdict is not None:
            clauses.append("verdict = ?")
            params.append(verdict)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY ts DESC, id DESC LIMIT ?"
        params.append(limit)
        return conn.execute(q, params).fetchall()
    finally:
        conn.close()


def counts_since(since: float | None = None) -> dict:
    """Aggregate pass/flag counts (optionally since a unix ts) — quick health check."""
    conn = get_connection()
    try:
        q = "SELECT verdict, COUNT(*) AS n FROM security_events"
        params = []
        if since is not None:
            q += " WHERE ts >= ?"
            params.append(since)
        q += " GROUP BY verdict"
        rows = conn.execute(q, params).fetchall()
        return {r["verdict"]: r["n"] for r in rows}
    finally:
        conn.close()
