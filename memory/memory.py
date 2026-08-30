"""
JARVIS MEMORY SYSTEM
Persistent memory that survives restarts and device migrations.
jarvis.db is your portable brain — copy it anywhere.
"""

import sqlite3
import json
from datetime import datetime
from pathlib import Path
import sys
sys.path.append(str(Path(__file__).parent.parent))
from config.config import DB_PATH


def get_connection():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def initialize_database():
    """Create all tables on first run."""
    conn = get_connection()
    c = conn.cursor()

    # Conversation history
    c.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            session_id TEXT,
            tokens_used INTEGER DEFAULT 0
        )
    """)

    # Long-term memory — things Jarvis should always remember
    c.execute("""
        CREATE TABLE IF NOT EXISTS long_term_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            confidence REAL DEFAULT 1.0,
            source TEXT DEFAULT 'user',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(category, key)
        )
    """)

    # Contact rules — per-person tone and behavior rules
    c.execute("""
        CREATE TABLE IF NOT EXISTS contact_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            contact_name TEXT NOT NULL,
            platform TEXT DEFAULT 'all',
            tone_rule TEXT,
            response_style TEXT,
            avoid_topics TEXT,
            special_instructions TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(contact_name, platform)
        )
    """)

    # Style profiles — how user writes on each platform
    c.execute("""
        CREATE TABLE IF NOT EXISTS style_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL UNIQUE,
            tone TEXT,
            avg_length TEXT,
            emoji_usage TEXT,
            common_phrases TEXT,
            example_messages TEXT,
            last_updated DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Task log — everything Jarvis has done
    c.execute("""
        CREATE TABLE IF NOT EXISTS task_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_type TEXT NOT NULL,
            description TEXT,
            status TEXT DEFAULT 'completed',
            result TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # User preferences — learned over time
    c.execute("""
        CREATE TABLE IF NOT EXISTS preferences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            preference TEXT NOT NULL,
            value TEXT NOT NULL,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(category, preference)
        )
    """)

    # Workflow engine
    c.execute("""
        CREATE TABLE IF NOT EXISTS workflows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            description TEXT,
            trigger TEXT,
            schedule TEXT,
            steps TEXT NOT NULL,
            last_run TEXT,
            run_count INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)

    # Mission system — durable goals, experiments, and operating plans.
    c.execute("""
        CREATE TABLE IF NOT EXISTS missions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            objective TEXT,
            category TEXT DEFAULT 'general',
            status TEXT DEFAULT 'active',
            priority INTEGER DEFAULT 3,
            next_action TEXT,
            notes TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS mission_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mission_id INTEGER,
            title TEXT NOT NULL,
            status TEXT DEFAULT 'open',
            due_at TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT,
            FOREIGN KEY(mission_id) REFERENCES missions(id)
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS business_opportunities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            domain TEXT DEFAULT 'general',
            score INTEGER DEFAULT 0,
            status TEXT DEFAULT 'watching',
            next_action TEXT,
            notes TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS domain_packs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT UNIQUE NOT NULL,
            status TEXT DEFAULT 'learning',
            summary TEXT,
            glossary TEXT,
            playbook TEXT,
            next_actions TEXT,
            source_notes TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS action_proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            rationale TEXT,
            command TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT (datetime('now')),
            decided_at TEXT
        )
    """)

    # Commitments — things Leon says he'll do, extracted passively from speech
    c.execute("""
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
    print("✅ Jarvis memory database initialized")


# ── Conversation History ─────────────────────────────────────

def save_message(role: str, content: str, session_id: str = None):
    conn = get_connection()
    conn.execute(
        "INSERT INTO conversations (role, content, session_id) VALUES (?, ?, ?)",
        (role, content, session_id)
    )
    conn.commit()
    conn.close()


def get_recent_history(limit: int = 20) -> list:
    conn = get_connection()
    rows = conn.execute(
        "SELECT role, content FROM conversations ORDER BY timestamp DESC LIMIT ?",
        (limit,)
    ).fetchall()
    conn.close()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


# ── Long Term Memory ─────────────────────────────────────────

def remember(category: str, key: str, value: str, source: str = "user"):
    """Store something Jarvis should always remember."""
    conn = get_connection()
    conn.execute("""
        INSERT INTO long_term_memory (category, key, value, source, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(category, key) DO UPDATE SET
            value = excluded.value,
            updated_at = CURRENT_TIMESTAMP
    """, (category, key, value, source))
    conn.commit()
    conn.close()


def recall(category: str = None) -> list:
    """Retrieve long-term memories, optionally filtered by category."""
    conn = get_connection()
    if category:
        rows = conn.execute(
            "SELECT category, key, value FROM long_term_memory WHERE category = ?",
            (category,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT category, key, value FROM long_term_memory"
        ).fetchall()
    conn.close()
    return [{"category": r["category"], "key": r["key"], "value": r["value"]} for r in rows]


def forget(category: str, key: str):
    """Remove a specific memory."""
    conn = get_connection()
    conn.execute(
        "DELETE FROM long_term_memory WHERE category = ? AND key = ?",
        (category, key)
    )
    conn.commit()
    conn.close()


# ── Contact Rules ────────────────────────────────────────────

def set_contact_rule(contact: str, platform: str = "all", tone: str = None,
                     style: str = None, avoid: str = None, instructions: str = None):
    conn = get_connection()
    conn.execute("""
        INSERT INTO contact_rules 
            (contact_name, platform, tone_rule, response_style, avoid_topics, special_instructions)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(contact_name, platform) DO UPDATE SET
            tone_rule = COALESCE(excluded.tone_rule, tone_rule),
            response_style = COALESCE(excluded.response_style, response_style),
            avoid_topics = COALESCE(excluded.avoid_topics, avoid_topics),
            special_instructions = COALESCE(excluded.special_instructions, special_instructions)
    """, (contact, platform, tone, style, avoid, instructions))
    conn.commit()
    conn.close()


def get_contact_rule(contact: str, platform: str = "all") -> dict:
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM contact_rules WHERE contact_name = ? AND platform = ?",
        (contact, platform)
    ).fetchone()
    conn.close()
    return dict(row) if row else {}


# ── Preferences ──────────────────────────────────────────────

def set_preference(category: str, preference: str, value: str):
    conn = get_connection()
    conn.execute("""
        INSERT INTO preferences (category, preference, value)
        VALUES (?, ?, ?)
        ON CONFLICT(category, preference) DO UPDATE SET
            value = excluded.value,
            updated_at = CURRENT_TIMESTAMP
    """, (category, preference, value))
    conn.commit()
    conn.close()


def get_preferences(category: str = None) -> list:
    conn = get_connection()
    if category:
        rows = conn.execute(
            "SELECT preference, value FROM preferences WHERE category = ?",
            (category,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT category, preference, value FROM preferences").fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Personality calibration ──────────────────────────────────
# Wit calibration persists in the preferences table (category 'personality')
# so it survives restarts. 0 = pure function, 1 = minimal, 2 = default JARVIS,
# 3 = maximum sass.
WIT_LEVEL_DEFAULT = 2
WIT_LEVEL_MIN = 0
WIT_LEVEL_MAX = 3


def get_wit_level() -> int:
    """Current wit calibration (0-3). Defaults to 2 if unset/invalid."""
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT value FROM preferences WHERE category = 'personality' AND preference = 'wit_level'"
        ).fetchone()
        conn.close()
        if not row:
            return WIT_LEVEL_DEFAULT
        level = int(row["value"])
        return max(WIT_LEVEL_MIN, min(WIT_LEVEL_MAX, level))
    except Exception:
        return WIT_LEVEL_DEFAULT


def set_wit_level(level: int) -> int:
    """Clamp to 0-3, persist, and return the stored value."""
    level = max(WIT_LEVEL_MIN, min(WIT_LEVEL_MAX, int(level)))
    set_preference("personality", "wit_level", str(level))
    return level


def adjust_wit_level(delta: int) -> int:
    """Bump wit level by delta (clamped) and return the new value."""
    return set_wit_level(get_wit_level() + delta)


def get_interaction_count() -> int:
    """Total conversations logged — distinct sessions in the conversations table."""
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT COUNT(DISTINCT session_id) AS n FROM conversations"
        ).fetchone()
        conn.close()
        return int(row["n"]) if row and row["n"] is not None else 0
    except Exception:
        return 0


# ── Task Log ─────────────────────────────────────────────────

def log_task(task_type: str, description: str, result: str = None, status: str = "completed"):
    conn = get_connection()
    conn.execute(
        "INSERT INTO task_log (task_type, description, result, status) VALUES (?, ?, ?, ?)",
        (task_type, description, result, status)
    )
    conn.commit()
    conn.close()


def build_memory_context() -> str:
    """
    Builds a memory string injected into every Claude API call.
    This is how Jarvis 'remembers' across conversations.
    """
    memories = recall()
    preferences = get_preferences()

    lines = ["[JARVIS MEMORY — what you know about the user]"]
    has_content = False

    if memories:
        has_content = True
        by_category = {}
        for m in memories:
            by_category.setdefault(m["category"], []).append(f"{m['key']}: {m['value']}")
        for cat, items in by_category.items():
            lines.append(f"\n{cat.upper()}:")
            lines.extend(f"  - {item}" for item in items)

    if preferences:
        has_content = True
        lines.append("\nPREFERENCES:")
        for p in preferences:
            lines.append(f"  - {p.get('category', '')}/{p.get('preference', '')}: {p['value']}")

    # Saved workspaces
    try:
        conn = get_connection()
        rows = conn.execute("SELECT name, config FROM workspaces ORDER BY name").fetchall()
        conn.close()
        if rows:
            import json as _json
            has_content = True
            lines.append("\nSAVED WORKSPACES:")
            for r in rows:
                cfg = _json.loads(r["config"])
                apps = ", ".join(cfg.get("apps", [])) or "no apps"
                lines.append(f"  - {r['name']}: {apps}")
    except Exception:
        pass

    # Learned phrase patterns (from phrase_learner)
    try:
        conn = get_connection()
        rows = conn.execute("""
            SELECT phrase, intent, success_count FROM phrase_patterns
            ORDER BY success_count DESC LIMIT 10
        """).fetchall()
        aliases = conn.execute("""
            SELECT phrase, target, target_type, use_count FROM learned_phrase_aliases
            ORDER BY COALESCE(last_used, created_at) DESC LIMIT 10
        """).fetchall()
        conn.close()
        if rows or aliases:
            has_content = True
            lines.append("\nLEARNED PHRASES:")
            for r in aliases:
                mode = "say" if r["target_type"] == "response" else "means"
                lines.append(f"  - '{r['phrase']}' {mode} '{r['target']}' ({r['use_count']}x)")
            for r in rows:
                lines.append(f"  - '{r['phrase']}' → {r['intent']} ({r['success_count']}x)")
    except Exception:
        pass

    return "\n".join(lines) if has_content else ""


if __name__ == "__main__":
    initialize_database()
