"""
JARVIS WORKSPACE LAUNCHER
Save and launch workspace configurations — apps, URLs, Spotify, DND.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))
from memory.memory import get_connection, log_task

DEFAULT_WORKSPACES = {
    "work": {
        "apps": ["Visual Studio Code", "Slack"],
        "urls": ["https://gmail.com", "https://calendar.google.com", "https://github.com"],
        "spotify_query": "focus music playlist",
        "do_not_disturb": True,
        "commands": [],
    },
    "study": {
        "apps": ["Visual Studio Code"],
        "urls": ["https://d2l.ucalgary.ca", "https://google.com"],
        "spotify_query": "lo-fi study music",
        "do_not_disturb": True,
        "commands": [],
    },
    "gaming": {
        "apps": ["Discord"],
        "urls": [],
        "spotify_query": "gaming playlist",
        "do_not_disturb": False,
        "commands": [],
    },
}


def _initialize_workspaces_table():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS workspaces (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE,
            config TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    for name, config in DEFAULT_WORKSPACES.items():
        conn.execute(
            "INSERT OR IGNORE INTO workspaces (name, config) VALUES (?, ?)",
            (name, json.dumps(config))
        )
    conn.commit()
    conn.close()


def _set_dnd(enabled: bool):
    """Best-effort Focus/DND toggle via Shortcuts app (macOS 12+)."""
    shortcut = "Turn On Do Not Disturb" if enabled else "Turn Off Do Not Disturb"
    try:
        subprocess.run(["shortcuts", "run", shortcut], timeout=5, capture_output=True)
    except Exception:
        pass


class WorkspaceLauncher:
    def __init__(self):
        _initialize_workspaces_table()
        self._spotify = None
        print("🗂️  Workspace launcher ready")

    def set_spotify(self, spotify):
        self._spotify = spotify

    # ── Launch ────────────────────────────────────────────────

    def launch(self, name: str) -> str:
        name = name.lower().strip()
        conn = get_connection()
        row = conn.execute(
            "SELECT config FROM workspaces WHERE name = ?", (name,)
        ).fetchone()
        conn.close()

        if not row:
            available = self.list_names()
            return f"No workspace named '{name}'. Available: {', '.join(available)}."

        config = json.loads(row["config"])
        results = []

        for app in config.get("apps", []):
            try:
                subprocess.Popen(["open", "-a", app])
                results.append(f"opened {app}")
            except Exception as e:
                results.append(f"couldn't open {app}")

        for url in config.get("urls", []):
            if not url.startswith("http"):
                url = "https://" + url
            subprocess.Popen(["open", url])

        query = config.get("spotify_query", "")
        if query and self._spotify and self._spotify.connected:
            self._spotify.search_and_play(query)
            results.append(f"Spotify: '{query}'")

        if config.get("do_not_disturb"):
            _set_dnd(True)
            results.append("DND on")
        else:
            _set_dnd(False)

        for cmd in config.get("commands", []):
            try:
                subprocess.run(cmd, shell=True, timeout=10, capture_output=True)
            except Exception:
                pass

        log_task("workspace", f"Launched {name} workspace")
        summary = ", ".join(results) if results else "done"
        return f"{name.capitalize()} workspace launched — {summary}."

    # ── Save current state ────────────────────────────────────

    def save_current(self, name: str) -> str:
        name = name.lower().strip()
        apps = self._get_open_apps()
        urls = self._get_chrome_tabs()
        config = {
            "apps": apps[:8],
            "urls": urls[:6],
            "spotify_query": "",
            "do_not_disturb": False,
            "commands": [],
        }
        conn = get_connection()
        conn.execute("""
            INSERT INTO workspaces (name, config) VALUES (?, ?)
            ON CONFLICT(name) DO UPDATE SET config = excluded.config
        """, (name, json.dumps(config)))
        conn.commit()
        conn.close()
        log_task("workspace", f"Saved workspace: {name}")
        apps_str = ", ".join(apps[:5]) or "no apps detected"
        return f"Saved '{name}' workspace with: {apps_str}."

    def _get_open_apps(self) -> list:
        try:
            result = subprocess.run(
                ["osascript", "-e",
                 'tell application "System Events" to get name of every process '
                 'whose background only is false'],
                capture_output=True, text=True, timeout=10
            )
            skip = {"Jarvis", "Python", "Python3", "Terminal", "iTerm2",
                    "Finder", "SystemUIServer", "Dock", "loginwindow",
                    "Alfred", "Raycast", "CleanMyMac", "Bartender",
                    "ControlStrip", "NotificationCenter"}
            return [a.strip() for a in result.stdout.strip().split(",")
                    if a.strip() and a.strip() not in skip]
        except Exception:
            return []

    def _get_chrome_tabs(self) -> list:
        script = '''
tell application "Google Chrome"
    set tabURLs to {}
    repeat with w in windows
        repeat with t in tabs of w
            set end of tabURLs to URL of t
        end repeat
    end repeat
    return tabURLs
end tell
'''
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0:
                return []
            return [u.strip() for u in result.stdout.strip().split(",") if u.strip()]
        except Exception:
            return []

    # ── List / Delete ─────────────────────────────────────────

    def list_names(self) -> list:
        conn = get_connection()
        rows = conn.execute("SELECT name FROM workspaces ORDER BY name").fetchall()
        conn.close()
        return [r["name"] for r in rows]

    def list_workspaces(self) -> str:
        conn = get_connection()
        rows = conn.execute("SELECT name, config FROM workspaces ORDER BY name").fetchall()
        conn.close()
        if not rows:
            return "No workspaces saved yet."
        lines = ["Your saved workspaces:"]
        for row in rows:
            cfg = json.loads(row["config"])
            apps = ", ".join(cfg.get("apps", [])) or "no apps"
            urls = len(cfg.get("urls", []))
            url_note = f", {urls} URL(s)" if urls else ""
            lines.append(f"  • {row['name']}: {apps}{url_note}")
        return "\n".join(lines)

    def add_app(self, workspace_name: str, app: str) -> str:
        workspace_name = workspace_name.lower().strip()
        conn = get_connection()
        row = conn.execute("SELECT config FROM workspaces WHERE name = ?", (workspace_name,)).fetchone()
        if not row:
            conn.close()
            return f"No workspace named '{workspace_name}'."
        cfg = json.loads(row["config"])
        apps = cfg.get("apps", [])
        if app not in apps:
            apps.append(app)
            cfg["apps"] = apps
            conn.execute("UPDATE workspaces SET config = ? WHERE name = ?",
                         (json.dumps(cfg), workspace_name))
            conn.commit()
        conn.close()
        return f"Added {app} to '{workspace_name}' workspace. Apps: {', '.join(apps)}."

    def remove_app(self, workspace_name: str, app: str) -> str:
        workspace_name = workspace_name.lower().strip()
        conn = get_connection()
        row = conn.execute("SELECT config FROM workspaces WHERE name = ?", (workspace_name,)).fetchone()
        if not row:
            conn.close()
            return f"No workspace named '{workspace_name}'."
        cfg = json.loads(row["config"])
        apps = [a for a in cfg.get("apps", []) if a.lower() != app.lower()]
        cfg["apps"] = apps
        conn.execute("UPDATE workspaces SET config = ? WHERE name = ?",
                     (json.dumps(cfg), workspace_name))
        conn.commit()
        conn.close()
        return f"Removed {app} from '{workspace_name}' workspace."

    def rename(self, old_name: str, new_name: str) -> str:
        old_name = old_name.lower().strip()
        new_name = new_name.lower().strip()
        conn = get_connection()
        row = conn.execute("SELECT config FROM workspaces WHERE name = ?", (old_name,)).fetchone()
        if not row:
            conn.close()
            return f"No workspace named '{old_name}'."
        conn.execute("INSERT INTO workspaces (name, config) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET config = excluded.config",
                     (new_name, row["config"]))
        conn.execute("DELETE FROM workspaces WHERE name = ?", (old_name,))
        conn.commit()
        conn.close()
        return f"Renamed '{old_name}' workspace to '{new_name}'."

    def delete(self, name: str) -> str:
        name = name.lower().strip()
        conn = get_connection()
        conn.execute("DELETE FROM workspaces WHERE name = ?", (name,))
        conn.commit()
        conn.close()
        return f"Deleted '{name}' workspace."


def route_workspace_command(command: str, launcher: WorkspaceLauncher) -> str | None:
    lower = command.lower()

    if "workspace" not in lower:
        return None

    # Edit — "add X to my study workspace" / "change my study workspace to also have X"
    # / "remove X from my study workspace"
    add_match = re.search(
        r'(?:add|include|also\s+have|also\s+open)\s+([a-z0-9 ]+?)\s+(?:to|in)\s+(?:my\s+)?(\w+)\s+workspace',
        lower
    )
    change_match = re.search(
        r'(?:change|update|edit)\s+(?:my\s+)?(\w+)\s+workspace\s+to\s+(?:also\s+)?(?:have|include|open)\s+([a-z0-9 ]+)',
        lower
    )
    remove_match = re.search(
        r'(?:remove|take out|delete)\s+([a-z0-9 ]+?)\s+from\s+(?:my\s+)?(\w+)\s+workspace',
        lower
    )
    def _clean_app(name: str) -> str:
        # Stop at noise words that aren't part of an app name
        for stop in [" open", " running", " in the", " in background", " as well", " too"]:
            if stop in name:
                name = name[:name.index(stop)]
        return name.strip().title()

    if add_match:
        app = _clean_app(add_match.group(1))
        ws  = add_match.group(2).strip()
        return launcher.add_app(ws, app)
    if change_match:
        ws  = change_match.group(1).strip()
        app = _clean_app(change_match.group(2))
        return launcher.add_app(ws, app)
    if remove_match:
        app = remove_match.group(1).strip().title()
        ws  = remove_match.group(2).strip()
        return launcher.remove_app(ws, app)

    # List
    if any(p in lower for p in ["what workspaces", "list workspaces", "show workspaces",
                                  "my workspaces", "do i have"]):
        return launcher.list_workspaces()

    # Rename — "name that workspace X" / "call it X" / "rename workspace to X"
    if any(p in lower for p in ["name that workspace", "rename", "call it", "call that workspace",
                                  "name it", "name the workspace"]):
        # Strip commas so "name that workspace, Jarvis workspace" works
        clean = re.sub(r'[,;]+', ' ', lower).strip()
        m = re.search(
            r'(?:name\s+(?:that|the|it|this)\s+workspace|call\s+(?:it|that)\s+(?:workspace)?'
            r'|rename\s+(?:to)?)\s+["\']?([a-z0-9][a-z0-9 _-]+?)["\']?\s*(?:workspace)?$',
            clean
        )
        if m and m.group(1).strip() not in ("my", "this", "the", "a", "it"):
            new_name = m.group(1).strip().replace(" ", "_")
            return launcher.rename("default", new_name)

    # Delete
    if "delete" in lower or "remove" in lower:
        m = re.search(r'(?:delete|remove)\s+(?:my\s+)?(\w+)\s+workspace', lower)
        if m:
            return launcher.delete(m.group(1))

    # Save current state
    if any(p in lower for p in ["save this", "save current", "save as", "make it so",
                                  "remember this", "save what i have"]):
        # "save this as my [name] workspace" or "save as my [name] workspace"
        m = re.search(r'(?:save.*?as\s+(?:my\s+)?|save\s+(?:this\s+as\s+)?(?:my\s+)?)(\w+)\s+workspace', lower)
        if m and m.group(1) not in ("my", "this", "the", "a"):
            return launcher.save_current(m.group(1))
        # "save this as my workspace" / "make it so ... open my workspace" → save as default
        return launcher.save_current("default")

    # Open / launch
    if any(p in lower for p in ["open", "launch", "start", "switch to", "load", "go to"]):
        m = re.search(r'(?:open|launch|start|load|switch to|go to)\s+(?:my\s+)?(\w+)\s+workspace', lower)
        if m and m.group(1) not in ("my", "the", "a"):
            return launcher.launch(m.group(1))
        # "open my workspace" with no name → default
        if re.search(r'(?:open|launch|load)\s+my\s+workspace', lower):
            return launcher.launch("default")

    return None
