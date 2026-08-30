"""Browser action instrumentation — a pure data-collection log, not a gate.

Findings established that every browser-use action, `evaluate` included, funnels
through ``Tools.act``, and that Jarvis already constructs the ``Tools`` object
itself — so an override there observes the whole action stream without patching
library internals. This module is the sink for that stream.

It exists to answer two questions a gate design needs and nothing in the repo can
currently answer, because the browser has never actually run here:

  1. How often does the agent reach for ``evaluate`` (arbitrary page JavaScript,
     which defeats any DOM-level gate on ``click``), and what for?
  2. On real pages, how often would a structural signal — type="submit", an
     enclosing form's action URL, a transactional page URL, the accessible name
     of the control — actually fire?

Deliberately NOT security_events: nothing here is a verdict. These are raw
observations, and mixing them into the security audit trail would put unreviewed
telemetry next to real findings.

Runs in BOTH virtualenvs: the daemon lives in .venv-browseruse, which does not
have Jarvis's dependencies, so this module is stdlib-only (no memory.memory, no
pydantic) and resolves the database path from __file__.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path

_DB = Path(__file__).resolve().parent.parent / "memory" / "jarvis.db"

# Kill-switch, mirroring every other observational layer in the codebase.
def enabled() -> bool:
    return os.getenv("JARVIS_BROWSER_ACTION_LOG", "1").strip() != "0"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS browser_action_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id       TEXT    NOT NULL,   -- one browser-use task run
    task_label    TEXT,               -- human label for the run, for aggregation
    action_index  INTEGER NOT NULL,   -- 0-based position within the task
    created_at    TEXT    DEFAULT (datetime('now')),
    ts            REAL    NOT NULL,
    action        TEXT    NOT NULL,   -- click / evaluate / input / navigate / ...
    params        TEXT    NOT NULL,   -- full params JSON, incl. raw JS for evaluate
    page_url      TEXT,
    -- structural signals, populated for element-targeted actions only
    tag_name      TEXT,
    attr_type     TEXT,               -- the type= attribute (submit, text, ...)
    ax_name       TEXT,               -- accessible name = the control's real label
    element_text  TEXT,               -- value/aria-label/title/placeholder/alt/text
    form_action   TEXT,               -- enclosing <form action=...>, via parent walk
    node_attrs    TEXT                -- all attributes JSON (a gate sees more than
                                      -- the agent: 'class' is excluded from the
                                      -- agent's DEFAULT_INCLUDE_ATTRIBUTES)
)
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_DB), timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init() -> None:
    conn = _connect()
    try:
        conn.execute(_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def new_task_id() -> str:
    return uuid.uuid4().hex[:16]


def record(task_id: str, task_label: str, action_index: int, action: str,
           params: dict, page_url: str = "", signals: dict | None = None) -> None:
    """Append one observed action. Never raises: instrumentation that can break
    the thing it observes is worse than no instrumentation."""
    if not enabled():
        return
    s = signals or {}
    try:
        conn = _connect()
        try:
            conn.execute(
                """INSERT INTO browser_action_log
                   (task_id, task_label, action_index, ts, action, params, page_url,
                    tag_name, attr_type, ax_name, element_text, form_action, node_attrs)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task_id, task_label, action_index, time.time(), action,
                 json.dumps(params, default=str)[:8000], page_url[:500],
                 s.get("tag_name"), s.get("attr_type"), s.get("ax_name"),
                 (s.get("element_text") or "")[:300] or None,
                 s.get("form_action"),
                 json.dumps(s.get("node_attrs"), default=str)[:2000]
                 if s.get("node_attrs") else None),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


# ── structural-signal extraction ────────────────────────────────────────────
# Kept here rather than in the daemon so the same logic can be replayed against
# stored rows, and so a future gate reads the same signals this pass measured.

_ELEMENT_TARGETED = ("click", "input", "select_dropdown", "dropdown_options")


def extract_signals(node) -> dict:
    """Pull the structural signals findings identified from a resolved DOM node.

    Everything is defensive: this runs inside a live agent loop against pages we
    do not control, and a malformed node must degrade to fewer signals, never to
    an exception."""
    out: dict = {}
    if node is None:
        return out
    try:
        out["tag_name"] = (getattr(node, "node_name", "") or "").lower() or None
    except Exception:
        pass
    try:
        attrs = dict(getattr(node, "attributes", {}) or {})
        out["node_attrs"] = attrs
        out["attr_type"] = attrs.get("type")
    except Exception:
        attrs = {}
    try:
        ax = getattr(node, "ax_node", None)
        out["ax_name"] = getattr(ax, "name", None) if ax else None
    except Exception:
        pass
    try:
        out["element_text"] = node.get_meaningful_text_for_llm()
    except Exception:
        pass
    # Walk up for an enclosing <form> and its action URL. parent_node is
    # populated in a second pass by the DOM builder, so this is a pure in-memory
    # walk with no CDP round trip. Bounded, because a hostile page can nest
    # arbitrarily deep.
    try:
        cur, depth = getattr(node, "parent_node", None), 0
        while cur is not None and depth < 25:
            if (getattr(cur, "node_name", "") or "").lower() == "form":
                out["form_action"] = (dict(getattr(cur, "attributes", {}) or {})
                                      .get("action"))
                break
            cur = getattr(cur, "parent_node", None)
            depth += 1
    except Exception:
        pass
    return out


def is_element_targeted(action_name: str) -> bool:
    return action_name in _ELEMENT_TARGETED
