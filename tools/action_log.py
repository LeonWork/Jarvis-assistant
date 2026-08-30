"""
JARVIS ACTION LOG — Mac action transaction log with rollback

Every significant Mac action (file moves, app opens, typed text, etc.) is
recorded here with enough info to reverse it. Calling rollback() undoes the
last N actions in LIFO order.

Integration:
    from tools.action_log import ActionLog
    log = ActionLog()
    with log.record("move_file", {"src": "/a", "dst": "/b"}):
        shutil.move("/a", "/b")   # if this raises, nothing is logged
    log.rollback(1)               # moves it back

Supports reversals for:
    move_file      → move back
    copy_file      → delete the copy
    open_app       → close the app
    create_file    → delete the file
    write_file     → restore previous content
    shell_command  → run undo_command if provided
    clipboard      → restore previous clipboard content
    typed_text     → best-effort: Cmd+Z × len(text)
    focus_app      → restore previous frontmost app
"""

import json
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
import sys

sys.path.append(str(Path(__file__).parent.parent))
from memory.memory import get_connection

_DDL = """
CREATE TABLE IF NOT EXISTS action_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp    REAL    NOT NULL,
    action_type  TEXT    NOT NULL,
    params       TEXT    NOT NULL,   -- JSON
    undo_params  TEXT,               -- JSON, populated after success
    rolled_back  INTEGER DEFAULT 0
)
"""


def _db():
    conn = get_connection()
    conn.execute(_DDL)
    conn.commit()
    return conn


class ActionLog:
    """Thin wrapper that records actions and can undo them."""

    @contextmanager
    def record(self, action_type: str, params: dict, undo_params: dict | None = None):
        """
        Context manager.  The action inside the `with` block is executed first;
        only if it succeeds (no exception) is the entry written.  This means
        a failed action never pollutes the rollback stack.
        """
        # Capture pre-state for certain reversible actions
        pre_state = self._capture_pre_state(action_type, params)
        yield
        # Success path — persist
        effective_undo = undo_params or self._derive_undo(action_type, params, pre_state)
        conn = _db()
        conn.execute(
            "INSERT INTO action_log (timestamp, action_type, params, undo_params) VALUES (?,?,?,?)",
            (time.time(), action_type, json.dumps(params), json.dumps(effective_undo)),
        )
        conn.commit()
        conn.close()

    def log_action(self, action_type: str, params: dict, undo_params: dict | None = None):
        """Non-context-manager version for fire-and-forget logging."""
        effective_undo = undo_params or self._derive_undo(action_type, params, {})
        conn = _db()
        conn.execute(
            "INSERT INTO action_log (timestamp, action_type, params, undo_params) VALUES (?,?,?,?)",
            (time.time(), action_type, json.dumps(params), json.dumps(effective_undo)),
        )
        conn.commit()
        conn.close()

    def recent(self, n: int = 10) -> list[dict]:
        """Return the last n non-rolled-back actions (most recent first)."""
        conn = _db()
        rows = conn.execute(
            "SELECT id, timestamp, action_type, params, undo_params FROM action_log "
            "WHERE rolled_back=0 ORDER BY id DESC LIMIT ?", (n,)
        ).fetchall()
        conn.close()
        return [
            {"id": r[0], "timestamp": r[1], "type": r[2],
             "params": json.loads(r[3]), "undo": json.loads(r[4] or "{}")}
            for r in rows
        ]

    def rollback(self, n: int = 1) -> str:
        """Undo the last n actions. Returns a human-readable summary."""
        actions = self.recent(n)
        if not actions:
            return "Nothing to undo."
        results = []
        conn = _db()
        for action in actions:
            try:
                msg = self._execute_undo(action["type"], action["undo"])
                conn.execute("UPDATE action_log SET rolled_back=1 WHERE id=?", (action["id"],))
                results.append(f"✅ Undid {action['type']}: {msg}")
            except Exception as e:
                results.append(f"⚠️  Couldn't undo {action['type']}: {e}")
        conn.commit()
        conn.close()
        return "\n".join(results)

    def history(self, n: int = 20) -> str:
        """Human-readable action history."""
        actions = self.recent(n)
        if not actions:
            return "No recorded actions yet."
        lines = []
        for a in actions:
            ts = time.strftime("%H:%M:%S", time.localtime(a["timestamp"]))
            lines.append(f"[{ts}] {a['type']}: {json.dumps(a['params'])[:80]}")
        return "\n".join(lines)

    # ── Internal helpers ─────────────────────────────────────

    def _capture_pre_state(self, action_type: str, params: dict) -> dict:
        pre = {}
        if action_type == "write_file":
            path = params.get("path", "")
            try:
                pre["previous_content"] = Path(path).read_text(errors="replace")
            except Exception:
                pre["previous_content"] = None
        if action_type == "focus_app":
            try:
                r = subprocess.run(
                    ["osascript", "-e",
                     'tell application "System Events" to name of first application process whose frontmost is true'],
                    capture_output=True, text=True, timeout=3,
                )
                pre["previous_app"] = r.stdout.strip()
            except Exception:
                pre["previous_app"] = None
        if action_type == "clipboard":
            try:
                r = subprocess.run(["pbpaste"], capture_output=True, text=True)
                pre["previous_content"] = r.stdout
            except Exception:
                pre["previous_content"] = ""
        return pre

    def _derive_undo(self, action_type: str, params: dict, pre: dict) -> dict:
        if action_type == "move_file":
            return {"action": "move_file", "src": params.get("dst"), "dst": params.get("src")}
        if action_type == "copy_file":
            return {"action": "delete_file", "path": params.get("dst")}
        if action_type == "create_file":
            return {"action": "delete_file", "path": params.get("path")}
        if action_type == "write_file":
            return {"action": "write_file", "path": params.get("path"),
                    "content": pre.get("previous_content")}
        if action_type == "open_app":
            return {"action": "close_app", "name": params.get("name")}
        if action_type == "shell_command":
            return {"action": "shell_command", "command": params.get("undo_command", "")}
        if action_type == "clipboard":
            return {"action": "clipboard", "content": pre.get("previous_content", "")}
        if action_type == "typed_text":
            text = params.get("text", "")
            return {"action": "undo_keystrokes", "count": len(text)}
        if action_type == "focus_app":
            return {"action": "focus_app", "name": pre.get("previous_app", "")}
        return {}

    def _execute_undo(self, action_type: str, undo: dict) -> str:
        act = undo.get("action", action_type)

        if act == "move_file":
            src, dst = undo["src"], undo["dst"]
            shutil.move(src, dst)
            return f"moved {src} → {dst}"

        if act == "delete_file":
            path = undo["path"]
            if path:
                Path(path).unlink(missing_ok=True)
            return f"deleted {path}"

        if act == "write_file":
            path = undo["path"]
            content = undo.get("content")
            if content is not None and path:
                Path(path).write_text(content)
                return f"restored {path}"
            return f"couldn't restore {path} (no saved content)"

        if act == "close_app":
            name = undo.get("name", "")
            subprocess.run(["pkill", "-x", name])
            return f"closed {name}"

        if act == "shell_command":
            cmd = undo.get("command", "")
            if cmd:
                subprocess.run(cmd, shell=True, timeout=15)
                return f"ran undo command: {cmd}"
            return "no undo command provided"

        if act == "clipboard":
            content = undo.get("content", "")
            subprocess.run(["pbcopy"], input=content.encode(), check=True)
            return "restored clipboard"

        if act == "undo_keystrokes":
            count = int(undo.get("count", 0))
            import pyautogui
            for _ in range(min(count, 200)):
                pyautogui.hotkey("command", "z")
                time.sleep(0.01)
            return f"sent {count} Cmd+Z"

        if act == "focus_app":
            name = undo.get("name", "")
            if name:
                subprocess.run(
                    ["osascript", "-e", f'tell application "{name}" to activate'])
            return f"refocused {name}"

        return f"no undo handler for '{act}'"


# Singleton for import convenience
_log = ActionLog()


def route_action_log_command(command: str) -> str | None:
    """Route natural language undo/history commands."""
    lower = command.lower().strip()
    if any(t in lower for t in ["undo last", "undo that", "undo the last",
                                  "rollback", "roll back", "revert last"]):
        import re
        m = re.search(r"(\d+)\s+(?:action|step|thing)", lower)
        n = int(m.group(1)) if m else 1
        return _log.rollback(n)
    if any(t in lower for t in ["action history", "what did you do", "show history",
                                  "what actions", "recent actions"]):
        return _log.history()
    return None
