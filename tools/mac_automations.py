"""
JARVIS MAC AUTOMATION ENGINE
Stores and executes learned automation rules, window layouts,
and file organization patterns. Leon teaches Jarvis new Mac workflows
by voice; they persist across restarts.
"""

import os
import re
import json
import shutil
import subprocess
import difflib
import time
from datetime import datetime
from pathlib import Path
import sys

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection, log_task
from tools.mac_apps import process_name, app_for_process

try:
    import Quartz
    _QUARTZ_OK = True
except Exception:
    _QUARTZ_OK = False


def _display_count() -> int:
    """Number of active displays (>=1). Falls back to 1 if detection is
    unavailable, so single-display behaviour is unchanged."""
    if not _QUARTZ_OK:
        return 1
    try:
        err, _ids, cnt = Quartz.CGGetActiveDisplayList(16, None, None)
        if not err and cnt:
            return int(cnt)
    except Exception:
        pass
    return 1


# Apps that may never be closed by automations
PROTECTED_APPS = {
    "finder", "dock", "systemuiserver", "loginwindow",
    "controlstrip", "notificationcenter", "spotlight",
    "python3", "python", "uvicorn",
}

# File-type → subfolder mapping for organize_by_type
TYPE_FOLDERS = {
    "Images":    [".jpg", ".jpeg", ".png", ".gif", ".webp",
                  ".heic", ".svg", ".bmp", ".tiff"],
    "Videos":    [".mp4", ".mov", ".avi", ".mkv", ".m4v", ".wmv"],
    "Documents": [".pdf", ".doc", ".docx", ".txt", ".md",
                  ".xls", ".xlsx", ".ppt", ".pptx", ".pages",
                  ".numbers", ".key"],
    "Archives":  [".zip", ".tar", ".gz", ".rar", ".7z", ".dmg"],
    "Code":      [".py", ".js", ".ts", ".html", ".css", ".json",
                  ".swift", ".sh", ".yaml", ".toml", ".rb", ".go"],
    "Audio":     [".mp3", ".wav", ".aac", ".flac", ".m4a", ".ogg"],
}


def _run_apple(script: str, timeout: int = 5) -> str:
    """Run AppleScript; return stdout stripped, or '' on error."""
    try:
        r = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=timeout,
        )
        return r.stdout.strip()
    except Exception:
        return ""


def _get_screen_bounds() -> tuple[int, int, int, int]:
    """Return (x, y, w, h) of the main display in logical points."""
    raw = _run_apple('tell application "Finder" to get bounds of window of desktop')
    if raw:
        try:
            parts = [int(p.strip()) for p in raw.split(",")]
            if len(parts) == 4:
                return parts[0], parts[1], parts[2], parts[3]
        except ValueError:
            pass
    return 0, 0, 1440, 900   # safe fallback


def _safe_move(src: str, dst_dir: str) -> None:
    """Move src file into dst_dir, appending _N suffix on conflict."""
    os.makedirs(dst_dir, exist_ok=True)
    name = os.path.basename(src)
    dst = os.path.join(dst_dir, name)
    if os.path.exists(dst):
        base, ext = os.path.splitext(name)
        n = 1
        while os.path.exists(dst):
            dst = os.path.join(dst_dir, f"{base}_{n}{ext}")
            n += 1
    shutil.move(src, dst)


class MacAutomationEngine:

    def __init__(self, mac_controller=None, screen_watcher=None):
        self.mac_controller = mac_controller
        self.screen_watcher = screen_watcher
        self._ensure_tables()
        self._load_builtins()

    # ── Schema ────────────────────────────────────────────────

    def _ensure_tables(self):
        conn = get_connection()
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS mac_automations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger TEXT NOT NULL,
                normalized_trigger TEXT UNIQUE,
                actions TEXT NOT NULL,
                description TEXT,
                learned_from TEXT DEFAULT 'user',
                use_count INTEGER DEFAULT 0,
                last_used TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS window_layouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                layout_data TEXT NOT NULL,
                screenshot_desc TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS file_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger TEXT NOT NULL,
                source_pattern TEXT NOT NULL,
                destination TEXT NOT NULL,
                rule_type TEXT DEFAULT 'move',
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.commit()
        conn.close()

    def _load_builtins(self):
        builtins = [
            {
                "trigger": "coding setup",
                "description": "Cursor left half, Terminal bottom right, browser top right",
                "actions": [{"type": "layout", "layout": "coding"}],
            },
            {
                "trigger": "focus setup",
                "description": "Close everything except the frontmost app",
                "actions": [{"type": "close_except_frontmost"}],
            },
            {
                "trigger": "gaming setup",
                "description": "Put the frontmost app fullscreen for gaming",
                "actions": [{"type": "layout", "layout": "gaming"}],
            },
            {
                "trigger": "clean desktop",
                "description": "Move all desktop files to ~/Desktop/Archive",
                "actions": [{
                    "type": "organize_folder",
                    "source": "~/Desktop",
                    "destination": "~/Desktop/Archive",
                    "exclude": [".localized"],
                }],
            },
            {
                "trigger": "organize downloads",
                "description": "Sort downloads by type into subfolders",
                "actions": [{"type": "organize_by_type", "source": "~/Downloads"}],
            },
        ]
        conn = get_connection()
        for b in builtins:
            norm = b["trigger"].lower().strip()
            conn.execute("""
                INSERT OR IGNORE INTO mac_automations
                    (trigger, normalized_trigger, actions, description, learned_from)
                VALUES (?, ?, ?, ?, 'builtin')
            """, (b["trigger"], norm, json.dumps(b["actions"]), b["description"]))
        conn.commit()
        conn.close()

    # ── CRUD ─────────────────────────────────────────────────

    def save_automation(self, trigger: str, actions: list,
                        description: str = "",
                        learned_from: str = "user") -> str:
        norm = trigger.lower().strip()
        conn = get_connection()
        conn.execute("""
            INSERT INTO mac_automations
                (trigger, normalized_trigger, actions, description,
                 learned_from, updated_at)
            VALUES (?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(normalized_trigger) DO UPDATE SET
                actions = excluded.actions,
                description = excluded.description,
                learned_from = excluded.learned_from,
                updated_at = datetime('now')
        """, (trigger, norm, json.dumps(actions), description, learned_from))
        conn.commit()
        conn.close()
        log_task("mac_automation", f"Saved: {trigger}")
        return f"Got it. Say '{trigger}' to {description or 'run this automation'}."

    def get_automation(self, query: str) -> dict | None:
        conn = get_connection()
        rows = conn.execute(
            "SELECT trigger, normalized_trigger, actions, description "
            "FROM mac_automations"
        ).fetchall()
        conn.close()
        if not rows:
            return None
        norm_q = query.lower().strip()
        triggers = [r["normalized_trigger"] for r in rows]
        matches = difflib.get_close_matches(norm_q, triggers, n=1, cutoff=0.6)
        if not matches:
            # Also try substring match
            for r in rows:
                if r["normalized_trigger"] in norm_q or norm_q in r["normalized_trigger"]:
                    return {
                        "trigger": r["trigger"],
                        "actions": json.loads(r["actions"]),
                        "description": r["description"],
                    }
            return None
        match_norm = matches[0]
        for r in rows:
            if r["normalized_trigger"] == match_norm:
                return {
                    "trigger": r["trigger"],
                    "actions": json.loads(r["actions"]),
                    "description": r["description"],
                }
        return None

    def list_automations(self) -> list[dict]:
        conn = get_connection()
        rows = conn.execute(
            "SELECT trigger, description, learned_from, use_count, last_used "
            "FROM mac_automations ORDER BY use_count DESC, trigger"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def list_layouts(self) -> list[dict]:
        conn = get_connection()
        rows = conn.execute(
            "SELECT name, screenshot_desc, created_at "
            "FROM window_layouts ORDER BY name"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def delete_automation(self, trigger: str) -> str:
        norm = trigger.lower().strip()
        conn = get_connection()
        conn.execute(
            "DELETE FROM mac_automations WHERE normalized_trigger = ?", (norm,)
        )
        conn.commit()
        conn.close()
        return f"Deleted automation for '{trigger}'."

    # ── Execution ─────────────────────────────────────────────

    def execute_automation(self, trigger: str,
                           progress_callback=None) -> str:
        auto = self.get_automation(trigger)
        if not auto:
            return f"No automation found for '{trigger}'."

        results = []
        for action in auto["actions"]:
            if progress_callback:
                progress_callback(f"Running: {action.get('type', '?')}…")
            try:
                result = self._exec_action(action)
                results.append(result)
            except Exception as e:
                results.append(f"Error in {action.get('type')}: {e}")

        # Update stats
        conn = get_connection()
        conn.execute("""
            UPDATE mac_automations
            SET use_count = use_count + 1, last_used = datetime('now')
            WHERE normalized_trigger = ?
        """, (trigger.lower().strip(),))
        conn.commit()
        conn.close()
        log_task("mac_automation", f"Executed: {trigger}")
        return " ".join(r for r in results if r)

    def _exec_action(self, action: dict) -> str:
        t = action.get("type", "")
        if t == "layout":
            return self._exec_layout(action)
        if t == "close_except_frontmost":
            return self._exec_close_frontmost()
        if t == "close_except":
            return self._exec_close_except(action)
        if t == "organize_folder":
            return self._exec_organize_folder(action)
        if t == "organize_by_type":
            return self._exec_organize_by_type(action)
        if t == "open_apps":
            return self._exec_open_apps(action)
        if t == "save_layout":
            return self.save_layout(action.get("name", "custom"))
        if t == "apply_layout":
            return self.apply_layout(action.get("name", ""))
        if t == "run_script":
            return _run_apple(action.get("script", ""))
        return f"Unknown action type: {t}"

    # ── Layout helpers ────────────────────────────────────────

    def _get_screen_size(self) -> tuple[int, int]:
        """Return (width, height) of the main display."""
        try:
            # Returns e.g. "0, 0, 1470, 956" — parse all 4 parts, take [2] and [3]
            r = subprocess.run(
                ["osascript", "-e",
                 'tell application "Finder" to get bounds of window of desktop'],
                capture_output=True, text=True, timeout=5,
            )
            parts = [p.strip() for p in r.stdout.strip().split(",")]
            if len(parts) >= 4:
                sw, sh = int(parts[2]), int(parts[3])
                print(f"[MacAuto] Screen size: {sw}x{sh}")
                return sw, sh
        except Exception:
            pass
        print("[MacAuto] Screen size: fallback 1440x900")
        return 1440, 900

    def _apply_window_layout(self, app_name: str,
                              x: int, y: int, w: int, h: int) -> bool:
        """Move app_name's front window to (x,y,w,h). Three-attempt fallback."""
        # App→process name resolution lives in tools/mac_apps.py (shared).
        proc_name = process_name(app_name)

        # Guard: don't activate (and launch) an app that isn't running,
        # and skip if the process has no open windows to position.
        try:
            chk = subprocess.run(
                ["osascript", "-e",
                 f'tell application "System Events"\n'
                 f'    if not (exists (first process whose name is "{proc_name}")) then\n'
                 f'        return "no-proc"\n'
                 f'    end if\n'
                 f'    if (count of windows of process "{proc_name}") < 1 then\n'
                 f'        return "no-win"\n'
                 f'    end if\n'
                 f'    return "ok"\n'
                 f'end tell'],
                capture_output=True, text=True, timeout=3,
            )
            status = chk.stdout.strip()
            if status != "ok":
                print(f"[MacAuto] {app_name} (process: {proc_name}) — {status}, skip")
                return False
        except Exception:
            return False

        print(f"[MacAuto] Attempting to move {app_name} "
              f"(process: {proc_name}) to "
              f"x={x} y={y} w={w} h={h}")

        # Attempt 1: activate → delay → System Events position + size
        script1 = (
            f'tell application "{app_name}" to activate\n'
            f'delay 0.3\n'
            f'tell application "System Events"\n'
            f'    tell process "{proc_name}"\n'
            f'        try\n'
            f'            -- Unminimize if minimized\n'
            f'            if (value of attribute "AXMinimized" of front window) is true then\n'
            f'                set value of attribute "AXMinimized" of front window to false\n'
            f'                delay 0.3\n'
            f'            end if\n'
            f'            set position of front window to {{{x}, {y}}}\n'
            f'            set size of front window to {{{w}, {h}}}\n'
            f'            return "ok1"\n'
            f'        on error e1\n'
            f'            return "fail1: " & e1\n'
            f'        end try\n'
            f'    end tell\n'
            f'end tell\n'
        )
        result1 = subprocess.run(
            ["osascript", "-e", script1],
            capture_output=True, text=True, timeout=10,
        )
        print(f"[MacAuto] Attempt 1 ({app_name}): "
              f"{result1.stdout.strip()!r} "
              f"{result1.stderr.strip()!r}")
        if "ok1" in result1.stdout:
            return True

        # Attempt 2: set bounds (x1,y1,x2,y2) directly on the app object
        x2, y2 = x + w, y + h
        script2 = (
            f'tell application "{app_name}"\n'
            f'    activate\n'
            f'    delay 0.3\n'
            f'    try\n'
            f'        set miniaturized of front window to false\n'
            f'        delay 0.2\n'
            f'    end try\n'
            f'    set bounds of front window to {{{x}, {y}, {x2}, {y2}}}\n'
            f'end tell\n'
        )
        result2 = subprocess.run(
            ["osascript", "-e", script2],
            capture_output=True, text=True, timeout=10,
        )
        print(f"[MacAuto] Attempt 2 ({app_name}): "
              f"{result2.stdout.strip()!r} "
              f"{result2.stderr.strip()!r}")
        if result2.returncode == 0:
            return True

        # Attempt 3: System Events without activating first
        script3 = (
            f'tell application "System Events"\n'
            f'    set theProcs to every process whose name is "{proc_name}"\n'
            f'    if theProcs is not {{}} then\n'
            f'        tell item 1 of theProcs\n'
            f'            try\n'
            f'                set position of front window to {{{x}, {y}}}\n'
            f'                set size of front window to {{{w}, {h}}}\n'
            f'                return "ok3"\n'
            f'            end try\n'
            f'        end tell\n'
            f'    end if\n'
            f'end tell\n'
        )
        result3 = subprocess.run(
            ["osascript", "-e", script3],
            capture_output=True, text=True, timeout=10,
        )
        print(f"[MacAuto] Attempt 3 ({app_name}): "
              f"{result3.stdout.strip()!r} "
              f"{result3.stderr.strip()!r}")
        return "ok3" in result3.stdout

    # ── Layout ────────────────────────────────────────────────

    def _exec_layout(self, action: dict) -> str:
        name = action.get("layout", "")
        # A user-saved layout of the same name is the source of truth and WINS
        # over the hardcoded built-in — no matter which routing path reached here
        # ("coding setup" via the stored-automation lookup, "apply my coding"
        # via the layout dispatcher, or a direct call). Without this, saving your
        # current arrangement as "coding" had no effect on "coding setup", which
        # kept running the built-in. The check is EXACT (case-insensitive), not
        # fuzzy, so an unrelated saved layout can't shadow the built-in.
        if name and self._has_saved_layout(name):
            return self.apply_layout(name)
        if name == "coding":
            return self._layout_coding()
        if name == "focus":
            return self._layout_focus()
        if name == "gaming":
            return self._layout_gaming()
        # Try custom layout from DB
        return self.apply_layout(name)

    def _has_saved_layout(self, name: str) -> bool:
        """True if a window_layouts row exactly matches `name` (case-insensitive)."""
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT 1 FROM window_layouts WHERE name = ? COLLATE NOCASE",
                (name,),
            ).fetchone()
        finally:
            conn.close()
        return row is not None

    def _layout_coding(self) -> str:
        sw, sh = self._get_screen_size()
        menubar = 25
        half_w = sw // 2
        half_h = (sh - menubar) // 2

        # Use application names (not process names) — _apply_window_layout handles mapping
        EDITORS   = ["Cursor", "Visual Studio Code", "Xcode"]
        TERMINALS = ["Terminal", "iTerm2"]
        BROWSERS  = ["Google Chrome", "Safari", "Firefox", "Arc"]

        placed = []

        for app in EDITORS:
            if self._apply_window_layout(app, 0, menubar, half_w, sh - menubar):
                placed.append(f"{app} left")
                break
        time.sleep(0.5)

        for app in TERMINALS:
            if self._apply_window_layout(app, half_w, menubar + half_h, half_w, half_h):
                placed.append(f"{app} bottom-right")
                break
        time.sleep(0.5)

        for app in BROWSERS:
            if self._apply_window_layout(app, half_w, menubar, half_w, half_h):
                placed.append(f"{app} top-right")
                break

        if not placed:
            return "Coding layout applied (no matching apps were open to position)."
        return f"Coding layout: {', '.join(placed)}."

    def _layout_focus(self) -> str:
        frontmost = _run_apple(
            'tell application "System Events" to name of first application process '
            'whose frontmost is true'
        )
        if not frontmost:
            return "Couldn't determine frontmost app."
        s = _run_apple(f'''
tell application "System Events"
    set visible of every process whose name is not "{frontmost}" to false
end tell
''')
        return f"Focus mode — hiding everything except {frontmost}."

    def _layout_gaming(self) -> str:
        frontmost = _run_apple(
            'tell application "System Events" to name of first application process '
            'whose frontmost is true'
        )
        if frontmost:
            _run_apple(f'''
tell application "{frontmost}"
    activate
end tell
tell application "System Events"
    keystroke "f" using {{command down, control down}}
end tell
''')
            return f"Gaming mode — {frontmost} fullscreen."
        return "Gaming mode applied."

    # ── Close apps ────────────────────────────────────────────

    def _exec_close_frontmost(self) -> str:
        frontmost = _run_apple(
            'tell application "System Events" to name of first application process '
            'whose frontmost is true'
        )
        keep = {frontmost.lower()} if frontmost else set()
        return self._close_apps_except(keep)

    def _exec_close_except(self, action: dict) -> str:
        keep_list = action.get("keep", [])
        keep = {a.lower() for a in keep_list} | PROTECTED_APPS
        return self._close_apps_except(keep)

    def list_closeable_apps(self, keep_list=None) -> tuple[list, list]:
        """Preview a bulk close WITHOUT quitting anything: returns
        (to_close, to_keep) for the current visible apps given a keep list,
        applying the same PROTECTED_APPS shield used by the real close. Lets the
        confirmation prompt name exactly what's about to be quit before the user
        confirms."""
        keep_list = keep_list or []
        keep = {a.lower() for a in keep_list} | PROTECTED_APPS
        raw = _run_apple('''
tell application "System Events"
    name of every application process whose visible is true
end tell
''')
        if not raw:
            return ([], [])
        apps = [a.strip() for a in raw.split(",") if a.strip()]
        to_close = [a for a in apps if a.lower() not in keep]
        to_keep = [a for a in apps if a.lower() in keep]
        return (to_close, to_keep)

    def _close_apps_except(self, keep_lower: set) -> str:
        raw = _run_apple('''
tell application "System Events"
    name of every application process whose visible is true
end tell
''')
        if not raw:
            return "Couldn't list running apps."
        apps = [a.strip() for a in raw.split(",") if a.strip()]
        closed, kept = [], []
        full_keep = keep_lower | PROTECTED_APPS
        for app in apps:
            if app.lower() in full_keep:
                kept.append(app)
                continue
            try:
                r = subprocess.run(
                    ["osascript", "-e", f'tell application "{app}" to quit'],
                    capture_output=True, timeout=4,
                )
                # Only claim it closed if quit actually succeeded. A non-zero
                # return (app refused, AppleScript error) previously still got
                # reported as "Closed" — a confabulation. Treat those as kept.
                if r.returncode == 0:
                    closed.append(app)
                else:
                    kept.append(app)
            except Exception:
                # Timed out (e.g. an unsaved-changes dialog blocking quit) or
                # errored — it's still open.
                kept.append(app)
        parts = []
        if closed:
            parts.append(f"Closed: {', '.join(closed)}")
        if kept:
            parts.append(f"Kept: {', '.join(kept)}")
        return ". ".join(parts) + "." if parts else "Nothing to close."

    # ── File operations ───────────────────────────────────────

    def _exec_organize_folder(self, action: dict) -> str:
        src = os.path.expanduser(action["source"])
        dst = os.path.expanduser(action["destination"])
        exclude = set(action.get("exclude", []))
        os.makedirs(dst, exist_ok=True)
        moved = 0
        errors = 0
        try:
            for item in os.listdir(src):
                if item in exclude or item.startswith("."):
                    continue
                full_src = os.path.join(src, item)
                if os.path.isfile(full_src):
                    try:
                        _safe_move(full_src, dst)
                        moved += 1
                    except Exception:
                        errors += 1
        except Exception as e:
            return f"Couldn't read {src}: {e}"
        msg = f"Moved {moved} files to {action['destination']}."
        if errors:
            msg += f" ({errors} errors.)"
        log_task("mac_automation", msg)
        return msg

    def _exec_organize_by_type(self, action: dict) -> str:
        src = os.path.expanduser(action["source"])
        ext_to_folder = {}
        for folder, exts in TYPE_FOLDERS.items():
            for ext in exts:
                ext_to_folder[ext] = folder

        counts: dict[str, int] = {}
        errors = 0
        try:
            for item in os.listdir(src):
                full = os.path.join(src, item)
                if not os.path.isfile(full) or item.startswith("."):
                    continue
                _, ext = os.path.splitext(item.lower())
                folder = ext_to_folder.get(ext)
                if not folder:
                    continue
                dst_dir = os.path.join(src, folder)
                try:
                    _safe_move(full, dst_dir)
                    counts[folder] = counts.get(folder, 0) + 1
                except Exception:
                    errors += 1
        except Exception as e:
            return f"Couldn't read {src}: {e}"
        total = sum(counts.values())
        if not total:
            return f"Nothing to sort in {action['source']}."
        summary = ", ".join(f"{n} {f}" for f, n in sorted(counts.items()))
        msg = f"Sorted {total} files: {summary}."
        if errors:
            msg += f" ({errors} errors.)"
        log_task("mac_automation", msg)
        return msg

    def _exec_open_apps(self, action: dict) -> str:
        apps = action.get("apps", [])
        opened = []
        for app in apps:
            try:
                subprocess.Popen(["open", "-a", app])
                opened.append(app)
            except Exception:
                pass
        return f"Opened: {', '.join(opened)}." if opened else "No apps opened."

    # ── Layout persistence ────────────────────────────────────

    def save_layout(self, name: str, screenshot_desc: str = "") -> str:
        print(f"[MacAuto] Saving layout '{name}' — capturing current window positions...")
        layout_data = self._capture_windows()

        conn = get_connection()
        conn.execute("""
            INSERT INTO window_layouts (name, layout_data, screenshot_desc,
                                        updated_at)
            VALUES (?, ?, ?, datetime('now'))
            ON CONFLICT(name) DO UPDATE SET
                layout_data = excluded.layout_data,
                screenshot_desc = excluded.screenshot_desc,
                updated_at = datetime('now')
        """, (name, json.dumps(layout_data), screenshot_desc))
        conn.commit()
        conn.close()

        n = len(layout_data)
        safari = [e for e in layout_data if e.get("kind") == "safari"]
        extra = ""
        if safari:
            tabs = sum(len(e.get("tabs", [])) for e in safari)
            extra = (f" (including {len(safari)} Safari window"
                     f"{'s' if len(safari) != 1 else ''} with {tabs} tabs)")
        print(f"[MacAuto] Saved {n} windows for layout '{name}'{extra}")
        log_task("mac_automation", f"Saved layout: {name}")
        return (f"Layout '{name}' saved with {n} "
                f"window{'s' if n != 1 else ''}{extra}.{self._multi_display_note()}")

    # ── Capture ───────────────────────────────────────────────

    def _capture_windows(self) -> list[dict]:
        """Snapshot the current arrangement.

        Two passes: (1) a generic System Events pass that captures ALL standard
        windows of every real foreground app (multi-window aware), skipping
        Safari; (2) a Safari-specific pass that records each window's bounds AND
        every tab URL (so applying the layout can reopen the same pages, not just
        a blank browser). Entries are plain dicts so old single-window layouts
        (no 'win'/'kind' keys) still load."""
        return self._capture_generic_windows() + self._capture_safari_windows()

    def _capture_generic_windows(self) -> list[dict]:
        # `background only is false` drops menubar agents; the AXStandardWindow
        # filter drops floating utility panels/dialogs. Safari is captured
        # separately (with its tabs), so it's excluded here to avoid a duplicate,
        # tab-less entry. The window ordinal `i` is the true AX window index so
        # restore can address `window i of process`.
        raw = _run_apple('''
tell application "System Events"
    set output to ""
    repeat with proc in (every application process whose visible is true and background only is false)
        try
            set pname to name of proc
            if pname is not "Safari" then
                set i to 0
                repeat with win in windows of proc
                    set i to i + 1
                    try
                        if (subrole of win is "AXStandardWindow") then
                            set p to position of win
                            set s to size of win
                            set output to output & pname & ";" & (i as string) & ";" & (item 1 of p as string) & ";" & (item 2 of p as string) & ";" & (item 1 of s as string) & ";" & (item 2 of s as string) & "|"
                        end if
                    end try
                end repeat
            end if
        end try
    end repeat
    return output
end tell
''', timeout=10)
        return self._parse_generic_capture(raw or "")

    def _parse_generic_capture(self, raw: str) -> list[dict]:
        entries = []
        for rec in (raw or "").strip("|").split("|"):
            rec = rec.strip()
            if not rec:
                continue
            parts = rec.split(";")
            if len(parts) != 6:
                continue
            try:
                app = parts[0].strip()
                win, x, y, w, h = (int(p) for p in parts[1:])
            except ValueError:
                continue
            entries.append({"app": app, "win": win, "x": x, "y": y, "w": w, "h": h})
        return entries

    def _capture_safari_windows(self) -> list[dict]:
        if self._standard_window_count("Safari") < 1:
            return []
        # Per window: an @WIN header line "@WIN;left;top;right;bottom;currentIdx"
        # followed by one line per tab URL. URLs never contain newlines, so this
        # is unambiguous. The whole per-window chunk is built atomically so a
        # window that errors (e.g. Preferences) is skipped cleanly.
        raw = _run_apple('''
tell application "Safari"
    set output to ""
    repeat with w in windows
        try
            set b to bounds of w
            set ci to 1
            try
                set ci to index of current tab of w
            end try
            set chunk to "@WIN;" & (item 1 of b as string) & ";" & (item 2 of b as string) & ";" & (item 3 of b as string) & ";" & (item 4 of b as string) & ";" & (ci as string) & linefeed
            repeat with t in tabs of w
                set chunk to chunk & (URL of t) & linefeed
            end repeat
            set output to output & chunk
        end try
    end repeat
    return output
end tell
''', timeout=10)
        return self._parse_safari_capture(raw or "")

    def _parse_safari_capture(self, raw: str) -> list[dict]:
        entries = []
        cur = None
        for line in (raw or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("@WIN;"):
                # A Safari window always has >= 1 tab; a zero-tab entry is a
                # stray/transient window, not something worth restoring — drop it.
                if cur is not None and cur["tabs"]:
                    entries.append(cur)
                cur = None
                parts = line[len("@WIN;"):].split(";")
                try:
                    l, t, r, b, ci = (int(p) for p in parts)
                except ValueError:
                    continue
                cur = {"app": "Safari", "kind": "safari",
                       "x": l, "y": t, "w": r - l, "h": b - t,
                       "current_tab": ci, "tabs": []}
            elif cur is not None:
                cur["tabs"].append(line)
        if cur is not None and cur["tabs"]:
            entries.append(cur)
        return entries

    def _multi_display_note(self) -> str:
        """Disclosure appended to layout/tiling results on multi-monitor setups.

        Layouts are captured and restored in GLOBAL screen coordinates (System
        Events position spans all displays), so they're correct as long as the
        display arrangement is unchanged — but a window that lived on a second
        monitor restores to that same global spot only if that monitor is still
        there in the same place. Full per-display re-mapping is deferred; this
        surfaces the limitation rather than silently misplacing windows."""
        if _display_count() > 1:
            return (" (Note: you have multiple displays — layouts restore by "
                    "global screen position and may need adjustment if your "
                    "monitor arrangement changed since saving.)")
        return ""

    def _primary_display_note(self) -> str:
        """Disclosure for half-screen tiling, which uses the PRIMARY display's
        size only. On a multi-monitor setup, make that explicit instead of
        silently tiling against the wrong dimensions."""
        if _display_count() > 1:
            return (" (Tiled on your primary display — half-screen tiling onto a "
                    "second monitor isn't supported yet.)")
        return ""

    def apply_layout(self, name: str) -> str:
        # Stored layout uses process names; map back to app names for activate
        # (shared resolver — tools/mac_apps.py).

        # 1. Case-insensitive exact match
        conn = get_connection()
        row = conn.execute(
            "SELECT name, layout_data FROM window_layouts "
            "WHERE name = ? COLLATE NOCASE",
            (name,),
        ).fetchone()

        if not row:
            # 2. Fuzzy match
            all_rows = conn.execute("SELECT name FROM window_layouts").fetchall()
            conn.close()
            names = [r["name"] for r in all_rows]
            matches = difflib.get_close_matches(name, names, n=1, cutoff=0.5)
            if not matches:
                return (f"No layout named '{name}'. "
                        f"Saved layouts: {', '.join(names) or 'none'}.")
            conn = get_connection()
            row = conn.execute(
                "SELECT name, layout_data FROM window_layouts WHERE name = ?",
                (matches[0],),
            ).fetchone()
            conn.close()
            if not row:
                return f"No layout named '{name}'."
        else:
            conn.close()

        matched_name = row["name"]
        layout_data = json.loads(row["layout_data"])
        safari_entries, generic = self._split_entries(layout_data)
        total = len(layout_data)

        restored_windows = 0
        restored_apps = []
        failures = []

        # Safari first (tab-aware restore reopens the saved pages).
        if safari_entries:
            r, f = self._restore_safari(safari_entries)
            restored_windows += r
            if r > 0:
                restored_apps.append("Safari")
            failures.extend(f)

        # Generic apps: auto-launch if closed, then position each saved window.
        for proc_name, entries in generic.items():
            r, f = self._restore_generic_app(proc_name, entries)
            restored_windows += r
            if r > 0:
                restored_apps.append(app_for_process(proc_name))
            failures.extend(f)

        log_task("mac_automation", f"Applied layout: {matched_name}")
        if restored_windows == 0 and not restored_apps:
            base = f"Layout '{matched_name}' found but no windows could be restored."
            if failures:
                base += " " + "; ".join(failures) + "."
            return base

        # Deterministic AX read-back: confirm the windows actually landed where
        # the layout says, without a screenshot/vision call. A short settle lets
        # WindowServer commit the final frames before we read them.
        verdict = ""
        try:
            time.sleep(0.35)
            verdict = self._format_verify_verdict(
                self.verify_layout(matched_name, tolerance=20))
        except Exception as e:
            print(f"[MacAuto] AX verify skipped: {e}")

        return self._build_apply_report(
            matched_name, restored_apps, failures,
            restored_windows, total, self._multi_display_note(),
        ) + verdict

    # ── Apply: helpers ────────────────────────────────────────

    def _split_entries(self, layout_data: list[dict]):
        """Partition saved entries into (safari_entries, generic_by_proc).

        Safari entries (kind == 'safari') carry tab URLs and get the tab-aware
        restore path. Everything else is grouped by process name and sorted by
        window ordinal so multi-window apps restore in a stable order. Entries
        from older layouts (no 'kind') fall through to the generic path."""
        safari = []
        generic: dict[str, list[dict]] = {}
        for e in layout_data:
            if e.get("kind") == "safari":
                safari.append(e)
            else:
                generic.setdefault(e.get("app", ""), []).append(e)
        generic.pop("", None)
        for app in generic:
            generic[app].sort(key=lambda e: e.get("win", 1))
        return safari, generic

    def _standard_window_count(self, proc_name: str) -> int:
        """Number of AXStandardWindows the process currently has (0 if the
        process isn't running)."""
        raw = _run_apple(
            f'tell application "System Events"\n'
            f'    if not (exists process "{proc_name}") then return -1\n'
            f'    tell process "{proc_name}"\n'
            f'        set n to 0\n'
            f'        repeat with w in windows\n'
            f'            try\n'
            f'                if (subrole of w is "AXStandardWindow") then set n to n + 1\n'
            f'            end try\n'
            f'        end repeat\n'
            f'        return n\n'
            f'    end tell\n'
            f'end tell',
            timeout=5,
        ) or ""
        try:
            return max(int(raw.strip()), 0)
        except ValueError:
            return 0

    def _ensure_app_running(self, app_name: str, min_windows: int = 1,
                            timeout: float = 10.0, poll: float = 0.15) -> int:
        """Make sure `app_name` is running with at least `min_windows` standard
        windows, launching it if needed. Waits on the REAL signal (a window
        actually existing) by polling — not a fixed sleep — so positioning never
        races app launch. Returns the window count achieved (0 = launch failed)."""
        proc = process_name(app_name)
        count = self._standard_window_count(proc)
        if count >= min_windows:
            return count
        print(f"[MacAuto] {app_name} not ready ({count} windows) — launching…")
        try:
            subprocess.Popen(["open", "-a", app_name])
        except Exception as e:
            print(f"[MacAuto] Failed to launch {app_name}: {e}")
            return count
        deadline = time.time() + timeout
        while time.time() < deadline:
            count = self._standard_window_count(proc)
            if count >= min_windows:
                print(f"[MacAuto] {app_name} ready with {count} window(s)")
                return count
            time.sleep(poll)
        return self._standard_window_count(proc)

    def _position_nth_window(self, proc_name: str, win_index: int,
                             x: int, y: int, w: int, h: int) -> bool:
        """Position the win_index-th window of a process (System Events)."""
        raw = _run_apple(
            f'tell application "System Events"\n'
            f'    tell process "{proc_name}"\n'
            f'        try\n'
            f'            set win to window {win_index}\n'
            f'            if (value of attribute "AXMinimized" of win) is true then\n'
            f'                set value of attribute "AXMinimized" of win to false\n'
            f'                delay 0.2\n'
            f'            end if\n'
            f'            set position of win to {{{x}, {y}}}\n'
            f'            set size of win to {{{w}, {h}}}\n'
            f'            return "ok"\n'
            f'        on error e\n'
            f'            return "fail: " & e\n'
            f'        end try\n'
            f'    end tell\n'
            f'end tell',
            timeout=8,
        ) or ""
        return "ok" in raw

    def _restore_generic_app(self, proc_name: str, entries: list[dict]):
        """Launch (if needed) and position each saved window of one app.

        Generic apps can't be forced to open N windows on demand, so we position
        whatever windows exist by ordinal; a saved window with no counterpart is
        reported as a failure rather than silently dropped."""
        app_name = app_for_process(proc_name)
        have = self._ensure_app_running(app_name, min_windows=1)
        if have < 1:
            return 0, [f"{app_name} (failed to launch)"]
        restored = 0
        failures = []
        for e in entries:
            idx = e.get("win", 1)
            if self._position_nth_window(proc_name, idx, e.get("x", 0),
                                         e.get("y", 0), e.get("w", 800),
                                         e.get("h", 600)):
                restored += 1
            else:
                failures.append(f"{app_name} window {idx}")
        return restored, failures

    def _restore_safari(self, entries: list[dict]):
        """Restore Safari windows and their tabs.

        If Safari already has windows, reposition the first N to avoid piling up
        duplicates on repeated applies; any saved windows beyond that are created
        fresh with their tabs. When Safari is closed, we launch it and close the
        default 'favorites' window it auto-opens BEFORE creating the saved ones,
        so the restore doesn't leave a stray blank window behind."""
        existing = self._standard_window_count("Safari")
        if existing < 1:
            # Cold start: launch Safari, wait for its auto-opened window, then
            # clear it so only the restored windows remain.
            if self._ensure_app_running("Safari", min_windows=1, timeout=6.0) >= 1:
                _run_apple('tell application "Safari" to close every window',
                           timeout=6)
                time.sleep(0.3)
            existing = 0
        restored = 0
        failures = []
        for idx, e in enumerate(entries):
            x, y, w, h = e.get("x", 0), e.get("y", 0), e.get("w", 800), e.get("h", 600)
            l, t, r, b = x, y, x + w, y + h
            if idx < existing:
                ok = self._position_safari_window(idx + 1, l, t, r, b)
            else:
                ok = self._create_safari_window(
                    e.get("tabs") or [], e.get("current_tab", 1), l, t, r, b)
            if ok:
                restored += 1
            else:
                failures.append(f"Safari window {idx + 1}")
        return restored, failures

    @staticmethod
    def _esc_applescript(s: str) -> str:
        """Escape a string for embedding in an AppleScript double-quoted literal."""
        return s.replace("\\", "\\\\").replace('"', '\\"')

    def _create_safari_window(self, tabs: list[str], current: int,
                              l: int, t: int, r: int, b: int) -> bool:
        urls = tabs or ["about:blank"]
        first = self._esc_applescript(urls[0])
        lines = [
            'tell application "Safari"',
            '    activate',
            f'    set d to make new document with properties {{URL:"{first}"}}',
            '    delay 0.4',
            '    set w to front window',
        ]
        for u in urls[1:]:
            lines.append(
                f'    tell w to make new tab with properties '
                f'{{URL:"{self._esc_applescript(u)}"}}')
        lines.append(f'    set bounds of w to {{{l}, {t}, {r}, {b}}}')
        try:
            cur_i = int(current)
        except (TypeError, ValueError):
            cur_i = 1
        cur_i = max(1, min(cur_i, len(urls)))
        lines += [
            '    try',
            f'        set current tab of w to tab {cur_i} of w',
            '    end try',
            '    return "ok"',
            'end tell',
        ]
        raw = _run_apple("\n".join(lines), timeout=15) or ""
        return "ok" in raw

    def _position_safari_window(self, index: int, l: int, t: int,
                                r: int, b: int) -> bool:
        raw = _run_apple(
            f'tell application "Safari"\n'
            f'    try\n'
            f'        set bounds of window {index} to {{{l}, {t}, {r}, {b}}}\n'
            f'        return "ok"\n'
            f'    on error e\n'
            f'        return "fail: " & e\n'
            f'    end try\n'
            f'end tell',
            timeout=8,
        ) or ""
        return "ok" in raw

    def _build_apply_report(self, name: str, restored_apps: list[str],
                            failures: list[str], restored_windows: int,
                            total: int, multi_note: str = "") -> str:
        msg = f"Applied layout '{name}'"
        if restored_apps:
            msg += ": " + ", ".join(restored_apps)
        msg += f". Restored {restored_windows} of {total} window"
        msg += "s." if total != 1 else "."
        if failures:
            msg += " Couldn't restore: " + "; ".join(failures) + "."
        return msg + (multi_note or "")

    # ── Apply: AX geometry verification ───────────────────────
    # A layout landing correctly is a pure geometry question ("is each window's
    # frame where it should be?"), which the Accessibility API answers directly
    # and deterministically. This replaces a screenshot → Claude Vision read-back
    # (~3s + API cost) with an AXPosition/AXSize read (~20ms, no model call). If
    # AX can't be queried we say so, so the caller can still fall back to vision.

    def _ax_read_frames(self, app_names: list[str]) -> dict | None:
        """{app_name: [{"position":(x,y),"size":(w,h)}, ...]} read via the macOS
        Accessibility API, or None if AX is unavailable (missing framework or
        permission not granted) — the signal for the caller to fall back to a
        visual read-back rather than trust an empty result."""
        try:
            from tools.accessibility_control import AccessibilityControl
            ac = AccessibilityControl()
        except Exception:
            return None
        if not getattr(ac, "available", False):
            return None
        frames: dict[str, list] = {}
        for app in app_names:
            try:
                wins = ac.list_windows(app) or []
            except Exception:
                wins = []
            frames[app] = [
                {"position": w.get("position"), "size": w.get("size")}
                for w in wins if w.get("position") and w.get("size")
            ]
        return frames

    @staticmethod
    def _frame_matches(target, position, size, tol) -> bool:
        tx, ty, tw, th = target
        (px, py), (sw, sh) = position, size
        return (abs(px - tx) <= tol and abs(py - ty) <= tol
                and abs(sw - tw) <= tol and abs(sh - th) <= tol)

    def _compare_layout_to_frames(self, layout_data: list[dict],
                                  frames_by_app: dict, tolerance: int = 20) -> dict:
        """Pure check: does each saved window have a real counterpart within
        `tolerance` px? Greedy per-app matching consumes each matched frame so a
        single real window can't satisfy two saved entries (multi-window safe)."""
        remaining = {app: list(wins or []) for app, wins in (frames_by_app or {}).items()}
        matched = 0
        mismatches = []
        for e in layout_data:
            app = e.get("app", "")
            target = [int(e.get("x", 0)), int(e.get("y", 0)),
                      int(e.get("w", 0)), int(e.get("h", 0))]
            wins = remaining.get(app, [])
            hit = next(
                (i for i, w in enumerate(wins)
                 if w.get("position") and w.get("size")
                 and self._frame_matches(target, w["position"], w["size"], tolerance)),
                None,
            )
            if hit is not None:
                wins.pop(hit)
                matched += 1
            else:
                actual = None
                if wins and wins[0].get("position") and wins[0].get("size"):
                    (px, py), (sw, sh) = wins[0]["position"], wins[0]["size"]
                    actual = [int(px), int(py), int(sw), int(sh)]
                mismatches.append({"app": app, "expected": target, "actual": actual})
        return {
            "ok": not mismatches,
            "method": "ax",
            "checked": len(layout_data),
            "matched": matched,
            "mismatches": mismatches,
            "tolerance": tolerance,
        }

    def verify_layout(self, name: str, tolerance: int = 20) -> dict:
        """AX-based verification that saved layout `name` actually landed — no
        screenshot, no model call. method='unavailable' means AX couldn't be
        read (fall back to a visual check); 'no_layout' means the name is unknown."""
        conn = get_connection()
        row = conn.execute(
            "SELECT layout_data FROM window_layouts WHERE name = ? COLLATE NOCASE",
            (name,),
        ).fetchone()
        conn.close()
        if not row:
            return {"ok": False, "method": "no_layout", "checked": 0,
                    "matched": 0, "mismatches": [], "tolerance": tolerance}
        layout_data = json.loads(row["layout_data"])
        app_names = sorted({e.get("app", "") for e in layout_data if e.get("app")})
        frames = self._ax_read_frames(app_names)
        if frames is None:
            return {"ok": False, "method": "unavailable", "checked": len(layout_data),
                    "matched": 0, "mismatches": [], "tolerance": tolerance}
        return self._compare_layout_to_frames(layout_data, frames, tolerance)

    def _format_verify_verdict(self, v: dict) -> str:
        """One-line human/agent-readable verdict appended to an apply result."""
        method = v.get("method")
        if method == "unavailable":
            return " (Couldn't AX-verify positions — confirm visually if needed.)"
        if method == "no_layout":
            return ""
        checked, matched = v.get("checked", 0), v.get("matched", 0)
        tol = v.get("tolerance", 20)
        if v.get("ok"):
            return f" ✓ AX-verified: {matched}/{checked} windows at target (±{tol}px, no vision)."
        parts = []
        for m in v.get("mismatches", []):
            exp, act = m.get("expected"), m.get("actual")
            if act is None:
                parts.append(f"{m['app']} not found at {exp[0]},{exp[1]}")
            else:
                parts.append(f"{m['app']} at {act[0]},{act[1]} (expected {exp[0]},{exp[1]})")
        return f" ⚠ AX check: {matched}/{checked} verified — " + "; ".join(parts) + "."

    # ── Disk space ────────────────────────────────────────────

    def check_disk_space(self, path: str = "/", warn_threshold: float = 0.15) -> str:
        """Report free disk space for the volume containing `path`, and warn if
        the free fraction is below `warn_threshold` (default 15%).

        Returns a spoken-friendly sentence. Sizes are reported in GB; the
        warning fires when free/total < warn_threshold."""
        try:
            usage = shutil.disk_usage(os.path.expanduser(path))
        except Exception as e:
            return f"I couldn't read your disk space: {e}"

        total = usage.total
        free = usage.free
        if total <= 0:
            return "I couldn't read your disk space — the volume reported zero total size."

        free_frac = free / total
        free_gb = free / (1024 ** 3)
        total_gb = total / (1024 ** 3)
        free_pct = free_frac * 100

        base = (f"You have {free_gb:.0f} GB free out of {total_gb:.0f} GB "
                f"({free_pct:.0f}% free).")
        if free_frac < warn_threshold:
            return (f"⚠️ Low disk space — {base} That's below "
                    f"{warn_threshold * 100:.0f}%. You may want to free some up.")
        return base

    # ── Natural language learning ─────────────────────────────

    def learn_from_instruction(self, instruction: str,
                               context: dict | None = None) -> str:
        try:
            from core.api_client import call_model
            from config.config import MODEL_SIMPLE
        except Exception as e:
            return f"Learning not available: {e}"

        ctx_str = json.dumps(context or {})
        prompt = f"""Parse this Mac automation instruction into a structured rule.
Instruction: "{instruction}"
Current screen context: {ctx_str}

Return JSON only (no markdown, no explanation):
{{
  "trigger": "short phrase to activate this",
  "description": "what this does in plain English",
  "actions": [
    {{"type": "action_type", "key": "value"}}
  ]
}}

Available action types:
- layout:            {{"type":"layout","layout":"coding|focus|gaming|NAME"}}
- close_except:      {{"type":"close_except","keep":["App1","App2"]}}
- close_except_frontmost: {{"type":"close_except_frontmost"}}
- organize_folder:   {{"type":"organize_folder","source":"~/path","destination":"~/path"}}
- organize_by_type:  {{"type":"organize_by_type","source":"~/path"}}
- open_apps:         {{"type":"open_apps","apps":["App1","App2"]}}
- save_layout:       {{"type":"save_layout","name":"layout_name"}}
- apply_layout:      {{"type":"apply_layout","name":"layout_name"}}
- run_script:        {{"type":"run_script","script":"AppleScript here"}}
"""
        try:
            resp = call_model(
                messages=[{"role": "user", "content": prompt}],
                system="Parse automation instructions into JSON. Return only valid JSON, no markdown.",
                model=MODEL_SIMPLE,
                max_tokens=400,
            )
            raw = resp.content[0].text.strip()
            # Strip markdown fences if present
            if raw.startswith("```"):
                raw = re.sub(r"^```[a-z]*\n?", "", raw)
                raw = re.sub(r"\n?```$", "", raw)
            parsed = json.loads(raw)
        except Exception as e:
            return f"Couldn't parse that instruction: {e}"

        trigger = parsed.get("trigger", "")
        actions = parsed.get("actions", [])
        description = parsed.get("description", "")
        if not trigger or not actions:
            return "Couldn't understand that instruction. Try being more specific."

        return self.save_automation(trigger, actions, description, learned_from="user")
