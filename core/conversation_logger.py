"""
JARVIS CONVERSATION LOGGER
Appends every voice turn to conversation_log in jarvis.db.
Provides transcript + response-time stats per session.
"""

import sys
from datetime import datetime
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection


def _ensure_table():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversation_log (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id          TEXT    NOT NULL,
            timestamp           TEXT    NOT NULL,
            speaker             TEXT    NOT NULL,
            message             TEXT    NOT NULL,
            processing_time_ms  INTEGER,
            model_used          TEXT,
            intent              TEXT
        )
    """)
    conn.commit()
    conn.close()


_ready = False

def _init():
    global _ready
    if not _ready:
        _ensure_table()
        _ready = True


# ── Write ─────────────────────────────────────────────────────

def log_user_turn(session_id: str, message: str, timestamp: datetime | None = None):
    _init()
    ts = (timestamp or datetime.now()).strftime("%Y-%m-%d %H:%M:%S.%f")
    conn = get_connection()
    conn.execute(
        "INSERT INTO conversation_log (session_id, timestamp, speaker, message) "
        "VALUES (?, ?, 'leon', ?)",
        (session_id, ts, message),
    )
    conn.commit()
    conn.close()


def log_jarvis_turn(
    session_id: str,
    message: str,
    processing_time_ms: int | None = None,
    model_used: str | None = None,
    intent: str | None = None,
    timestamp: datetime | None = None,
):
    _init()
    ts = (timestamp or datetime.now()).strftime("%Y-%m-%d %H:%M:%S.%f")
    conn = get_connection()
    conn.execute(
        "INSERT INTO conversation_log "
        "(session_id, timestamp, speaker, message, processing_time_ms, model_used, intent) "
        "VALUES (?, ?, 'jarvis', ?, ?, ?, ?)",
        (session_id, ts, message, processing_time_ms, model_used, intent),
    )
    conn.commit()
    conn.close()


# ── Read ──────────────────────────────────────────────────────

def get_session_log(session_id: str) -> str:
    """Return all turns as a readable transcript with blank lines between pairs."""
    _init()
    conn = get_connection()
    rows = conn.execute(
        "SELECT timestamp, speaker, message, processing_time_ms, model_used, intent "
        "FROM conversation_log WHERE session_id = ? ORDER BY id ASC",
        (session_id,),
    ).fetchall()
    conn.close()

    if not rows:
        return f"No log found for session {session_id!r}."

    lines = []
    for row in rows:
        ts_fmt = _fmt_ts(row["timestamp"])
        if row["speaker"] == "leon":
            lines.append(f"[{ts_fmt}] LEON: {row['message']}")
        else:
            parts = []
            if row["processing_time_ms"] is not None:
                parts.append(f"{row['processing_time_ms']}ms")
            if row["intent"]:
                parts.append(row["intent"])
            if row["model_used"]:
                parts.append(_shorten_model(row["model_used"]))
            suffix = f" ({' | '.join(parts)})" if parts else ""
            lines.append(f"[{ts_fmt}] JARVIS{suffix}: {row['message']}")
            lines.append("")   # blank line after each Jarvis turn

    # Remove trailing blank line
    while lines and lines[-1] == "":
        lines.pop()

    return "\n".join(lines)


def get_session_stats(session_id: str) -> dict:
    """Return timing stats and metadata for a session."""
    _init()
    conn = get_connection()
    rows = conn.execute(
        "SELECT timestamp, speaker, processing_time_ms "
        "FROM conversation_log WHERE session_id = ? ORDER BY id ASC",
        (session_id,),
    ).fetchall()
    conn.close()

    if not rows:
        return {}

    response_times = [
        r["processing_time_ms"]
        for r in rows
        if r["speaker"] == "jarvis" and r["processing_time_ms"] is not None
    ]

    total_turns = len(rows)
    avg_ms  = int(sum(response_times) / len(response_times)) if response_times else None
    fastest = min(response_times) if response_times else None
    slowest = max(response_times) if response_times else None

    try:
        t_start = _parse_ts(rows[0]["timestamp"])
        t_end   = _parse_ts(rows[-1]["timestamp"])
        secs    = int((t_end - t_start).total_seconds())
        mins, s = divmod(secs, 60)
        duration = f"{mins}m {s:02d}s"
    except Exception:
        duration = "unknown"

    return {
        "average_ms":  avg_ms,
        "fastest_ms":  fastest,
        "slowest_ms":  slowest,
        "total_turns": total_turns,
        "duration":    duration,
    }


def get_latest_session_id() -> str | None:
    """Return the session_id of the most recent log entry."""
    _init()
    conn = get_connection()
    row = conn.execute(
        "SELECT session_id FROM conversation_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    return row["session_id"] if row else None


# ── Helpers ───────────────────────────────────────────────────

def _fmt_ts(ts_str: str) -> str:
    try:
        return datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S").strftime("%H:%M:%S")
    except Exception:
        return ts_str[:8]


def _parse_ts(ts_str: str) -> datetime:
    return datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")


def _shorten_model(model: str) -> str:
    if "opus"   in model: return "opus"
    if "sonnet" in model: return "sonnet"
    if "haiku"  in model: return "haiku"
    return model


def format_stats_block(stats: dict) -> str:
    if not stats:
        return "No stats available."
    lines = [
        "",
        "SESSION STATS",
        "─" * 29,
    ]
    def _row(label, value):
        return f"{label:<24}{value!s:>5}"

    lines.append(_row("Average response time:", f"{stats['average_ms']}ms" if stats['average_ms'] else "N/A"))
    lines.append(_row("Fastest response:",       f"{stats['fastest_ms']}ms" if stats['fastest_ms'] else "N/A"))
    lines.append(_row("Slowest response:",       f"{stats['slowest_ms']}ms" if stats['slowest_ms'] else "N/A"))
    lines.append(_row("Total turns:",            stats['total_turns']))
    lines.append(_row("Session duration:",       stats.get('duration', 'N/A')))
    return "\n".join(lines)
