"""
JARVIS EDITOR CONTEXT
=====================
Deep, code-aware situational awareness for VS Code / Cursor — a layer *beyond*
ambient_context.py's lightweight app/window tracking. When (and only when) an
editor is frontmost, this keeps a silent, always-current picture of the file
Leon is actually looking at: its contents, the language, recent terminal
output, live error/diagnostic state, and the result of the last test run.

Design principles
-----------------
- Silent and cheap: no Vision API, pure filesystem + AppleScript reads.
- Pause when nobody's looking: the loop no-ops immediately if an editor isn't
  frontmost (checked first, before any I/O).
- Cache by (file, mtime): unchanged files are never re-read.
- Privacy gate: .env / credentials / secret files never have their contents
  read — same posture as ambient_context.py.
- Never duplicate ambient_context: app/window detection is imported from it.

The result lives in an in-memory singleton (ephemeral, never SQLite) and is
injected into the system-prompt volatile suffix by conversation_manager, which
owns the relevance-gating (full file only when the query is code-related or an
error is present; otherwise a one-line "File: x.py (python, 847 lines)").
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

import core.ambient_context as ambient

# ── Configuration ─────────────────────────────────────────────────────────────

EDITOR_APPS_LOWER = {"code", "visual studio code", "cursor"}

# VS Code / Cursor per-app workspaceStorage roots (state.vscdb lives under each
# <hash>/ subdir). We pick the subdir with the freshest state.vscdb — that's the
# window that was most recently focused.
_APP_SUPPORT = Path.home() / "Library" / "Application Support"
WORKSPACE_STORAGE_ROOTS = {
    "code": _APP_SUPPORT / "Code" / "User" / "workspaceStorage",
    "visual studio code": _APP_SUPPORT / "Code" / "User" / "workspaceStorage",
    "cursor": _APP_SUPPORT / "Cursor" / "User" / "workspaceStorage",
}

# Privacy gate: paths matching these never have their contents read.
PRIVACY_PATH_MARKERS = ("credentials", ".env", "secret", "password", "/.ssh/",
                        "id_rsa", ".pem", ".key", "token")

# Size caps.
FULL_CONTENT_MAX_LINES = 200      # below this, inject the whole file
SKIP_FILE_MAX_LINES = 5000        # above this, don't read content at all
VIEWPORT_HALF = 50                # head/tail lines when truncating

POLL_INTERVAL = 10                # seconds between ticks while an editor is frontmost
ERROR_ANNOUNCE_COOLDOWN = 300     # per-file seconds between spoken error nudges
RECENT_ASK_GRACE = 30             # don't announce if Leon asked about it within this

EXT_LANG = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".rb": "ruby", ".go": "go",
    ".rs": "rust", ".java": "java", ".c": "c", ".h": "c", ".cpp": "cpp",
    ".cc": "cpp", ".cs": "csharp", ".swift": "swift", ".kt": "kotlin",
    ".php": "php", ".sh": "bash", ".bash": "bash", ".zsh": "bash",
    ".html": "html", ".css": "css", ".scss": "scss", ".json": "json",
    ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".md": "markdown",
    ".sql": "sql", ".lua": "lua", ".r": "r", ".m": "objective-c",
    ".txt": "text", ".env": "env",
}

# Terminal output patterns.
_ERROR_PATTERNS = ("Error:", "Exception", "Traceback", "FAILED", "SyntaxError",
                   "ImportError", "ModuleNotFoundError", "NameError",
                   "TypeError", "AttributeError", "IndentationError")
_TEST_FAIL_PATTERNS = ("FAIL", "AssertionError", "✗", " failed")

# ── In-memory singleton ───────────────────────────────────────────────────────

_state: dict = {}
_lock = threading.Lock()


def get_snapshot() -> dict:
    """Cheap, non-blocking copy of the current editor context (dict lookup only)."""
    with _lock:
        return dict(_state)


# ── Active-file resolution ────────────────────────────────────────────────────

def _fresh_workspace_db(app_lower: str) -> Path | None:
    """The state.vscdb for the most recently focused window of this editor."""
    root = WORKSPACE_STORAGE_ROOTS.get(app_lower)
    if not root or not root.is_dir():
        return None
    newest: Path | None = None
    newest_mtime = -1.0
    try:
        for sub in root.iterdir():
            db = sub / "state.vscdb"
            try:
                mt = db.stat().st_mtime
            except OSError:
                continue
            if mt > newest_mtime:
                newest_mtime, newest = mt, db
    except OSError:
        return None
    return newest


def _active_file_from_db(db: Path) -> str | None:
    """Most recently focused file path from VS Code's history.entries (read-only)."""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            row = conn.execute(
                "SELECT value FROM ItemTable WHERE key='history.entries'"
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    try:
        entries = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    for entry in entries:  # first entry = most recently focused
        res = (entry.get("editor") or {}).get("resource", "")
        if isinstance(res, str) and res.startswith("file://"):
            return unquote(res[len("file://"):])
    return None


def _active_file_from_title(window: str | None) -> str | None:
    """Fallback: the filename portion of a VS Code window title
    ('filename — folder' or 'filename — folder (Workspace)')."""
    if not window:
        return None
    head = re.split(r"\s[–—-]\s", window, maxsplit=1)[0].strip()
    head = head.lstrip("● ").strip()  # leading dirty-buffer dot
    if head and "." in head and "/" not in head:
        return head  # bare filename — best we can do without a path
    return None


def _resolve_active_file(app_lower: str, window: str | None) -> tuple[str | None, bool]:
    """Resolve (path_or_name, is_full_path). Falls back title → unknown."""
    db = _fresh_workspace_db(app_lower)
    if db is not None:
        path = _active_file_from_db(db)
        if path:
            return path, True
    name = _active_file_from_title(window)
    if name:
        return name, False
    return None, False


# ── Content extraction ────────────────────────────────────────────────────────

def _is_private_path(path: str) -> bool:
    pl = path.lower()
    return any(m in pl for m in PRIVACY_PATH_MARKERS)


def _language_for(path: str) -> str:
    return EXT_LANG.get(Path(path).suffix.lower(), "text")


def _extract_content(lines: list[str], window: str | None) -> str:
    """Full file if short, else a viewport estimate (head + tail with a marker)."""
    n = len(lines)
    if n < FULL_CONTENT_MAX_LINES:
        return "\n".join(lines)
    head = "\n".join(lines[:VIEWPORT_HALF])
    tail = "\n".join(lines[-VIEWPORT_HALF:])
    return f"{head}\n...[truncated {n - 2 * VIEWPORT_HALF} lines]...\n{tail}"


# ── Terminal / error / test reading ───────────────────────────────────────────

def _read_terminal_tail(max_lines: int = 30) -> str:
    """Last N lines of the active Terminal/iTerm2 session (best-effort, cheap).
    Reuses the same AppleScript surface ambient_context relies on for cwd."""
    for script in (
        'tell application "Terminal" to return contents of last tab of front window',
        'tell application "iTerm2" to tell current session of current window '
        'to return contents',
    ):
        try:
            r = subprocess.run(["osascript", "-e", script],
                               capture_output=True, text=True, timeout=3)
        except Exception:
            continue
        if r.returncode == 0 and r.stdout.strip():
            lines = r.stdout.strip().splitlines()
            return "\n".join(lines[-max_lines:])
    return ""


def _analyze_terminal(output: str) -> tuple[bool, str | None, str | None]:
    """Return (has_errors, error_summary, test_status) from terminal tail text."""
    if not output:
        return False, None, None

    has_errors = False
    error_summary = None
    last_line_no = None  # most recent "line N" seen (tracebacks put it above the msg)
    for line in output.splitlines():
        m = re.search(r"\bline (\d+)", line)
        if m:
            last_line_no = m.group(1)
        if any(p in line for p in _ERROR_PATTERNS):
            has_errors = True
            error_summary = line.strip()[:160]
            # SyntaxError-style lines are the most useful — keep scanning so the
            # *last* (most recent) match wins. Fold in the nearest line number if
            # the error line itself doesn't carry one.
            if "line " not in error_summary and last_line_no:
                error_summary = f"{error_summary} (line {last_line_no})"
    # pytest-style summary: "3 passed, 1 failed", "2 failed", "1 passed"
    test_status = None
    passed = re.search(r"(\d+)\s+passed", output)
    failed = re.search(r"(\d+)\s+failed", output)
    errored = re.search(r"(\d+)\s+error", output)
    if passed or failed:
        parts = []
        if passed:
            parts.append(f"{passed.group(1)} passed")
        if failed:
            parts.append(f"{failed.group(1)} failed")
        if errored:
            parts.append(f"{errored.group(1)} errors")
        test_status = ", ".join(parts)
        if (failed and int(failed.group(1)) > 0) or errored:
            has_errors = True
    elif "0 passed" in output or any(p in output for p in _TEST_FAIL_PATTERNS):
        if any(p in output for p in _TEST_FAIL_PATTERNS):
            test_status = "tests failed"

    return has_errors, error_summary, test_status


def _error_type(summary: str | None) -> str:
    if not summary:
        return "error"
    for kw in ("SyntaxError", "IndentationError", "ImportError", "ModuleNotFoundError",
               "NameError", "TypeError", "AttributeError", "AssertionError",
               "Traceback", "Exception"):
        if kw in summary:
            return kw
    return "error"


def _error_line_no(summary: str | None) -> str | None:
    if not summary:
        return None
    m = re.search(r"line (\d+)", summary)
    return m.group(1) if m else None


# ── Collection (one tick) ─────────────────────────────────────────────────────

def _collect(app_lower: str, window: str | None) -> dict:
    """Build a fresh editor-context dict. Honors the (file, mtime) cache."""
    now_iso = datetime.now().isoformat()
    path, is_full = _resolve_active_file(app_lower, window)

    if not path:
        return {"active_file": "unknown", "last_updated": now_iso, "_t": time.time()}

    active_file = Path(path).name
    ctx: dict = {
        "active_file": active_file,
        "file_path": path if is_full else None,
        "language": _language_for(path),
        "content_snippet": None,
        "line_count": None,
        "recent_terminal_output": None,
        "has_errors": False,
        "error_summary": None,
        "test_status": None,
        "last_updated": now_iso,
        "_t": time.time(),
    }

    # Privacy gate — never read contents of sensitive files.
    if _is_private_path(path):
        ctx["content_snippet"] = "[private]"
        ctx["language"] = "private"
    elif is_full:
        p = Path(path)
        prev = get_snapshot()
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = None
        ctx["_mtime"] = mtime
        # (file, mtime) cache — reuse the previously read snippet unchanged.
        if (prev.get("file_path") == path and prev.get("_mtime") == mtime
                and prev.get("content_snippet") is not None):
            ctx["content_snippet"] = prev.get("content_snippet")
            ctx["line_count"] = prev.get("line_count")
        else:
            try:
                if p.exists() and p.is_file():
                    lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
                    ctx["line_count"] = len(lines)
                    if len(lines) > SKIP_FILE_MAX_LINES:
                        ctx["content_snippet"] = "[file too large]"
                    else:
                        ctx["content_snippet"] = _extract_content(lines, window)
            except Exception:
                pass

    # Terminal / error / test state.
    term = _read_terminal_tail()
    if term:
        ctx["recent_terminal_output"] = term
        has_err, err_sum, test_status = _analyze_terminal(term)
        ctx["has_errors"] = has_err
        ctx["error_summary"] = err_sum
        ctx["test_status"] = test_status

    return ctx


# ── Background engine ─────────────────────────────────────────────────────────

class EditorContextEngine:
    def __init__(self, get_va=None, interval: int = POLL_INTERVAL):
        self.get_va = get_va or (lambda: None)
        self.interval = interval
        self._prev_has_errors = False
        self._announced: dict[str, float] = {}   # file -> last announce time
        self._announced_tests: dict[str, float] = {}

    async def run(self) -> None:
        print(f"🧑‍💻 Editor context engine running (poll every {self.interval}s when editor frontmost)")
        try:
            while True:
                try:
                    await self._tick()
                except Exception as e:
                    print(f"[Editor] tick error: {e}")
                await asyncio.sleep(self.interval)
        except asyncio.CancelledError:
            print("🧑‍💻 Editor context engine stopped")
            raise

    async def _tick(self) -> None:
        # First, cheapest possible check: is an editor frontmost? If not, no-op
        # entirely — never touch the filesystem for a window nobody's looking at.
        app = ambient.get_frontmost_app()
        if (app or "").lower() not in EDITOR_APPS_LOWER:
            if _state:
                with _lock:
                    _state.clear()  # don't inject stale file context from earlier
            self._prev_has_errors = False
            return

        snap = ambient.get_snapshot()
        window = snap.get("window") if not snap.get("private") else None

        ctx = await asyncio.to_thread(_collect, app.lower(), window)
        with _lock:
            _state.clear()
            _state.update(ctx)

        await self._maybe_announce(ctx)

    async def _maybe_announce(self, ctx: dict) -> None:
        """Proactive, JARVIS-style nudge on a *new* error or failed test run.
        Respects quiet mode and meetings; 5-min per-file cooldown."""
        va = self.get_va()
        if va is None:
            self._prev_has_errors = bool(ctx.get("has_errors"))
            return
        if ambient.is_in_meeting() or self._quiet(va):
            self._prev_has_errors = bool(ctx.get("has_errors"))
            return

        active = ctx.get("active_file", "unknown")
        now = time.time()
        has_errors = bool(ctx.get("has_errors"))

        # New-error transition (False → True), and Leon hasn't just asked about it.
        if has_errors and not self._prev_has_errors:
            last = self._announced.get(active, 0.0)
            if now - last > ERROR_ANNOUNCE_COOLDOWN and not self._asked_recently(va):
                self._announced[active] = now
                etype = _error_type(ctx.get("error_summary"))
                line = _error_line_no(ctx.get("error_summary"))
                where = f", line {line}" if line else ""
                await self._speak(va, f"Sir, there's a {etype} in {active}{where}.")

        # Failed test run.
        test_status = ctx.get("test_status")
        if test_status and ("failed" in test_status):
            last = self._announced_tests.get(active, 0.0)
            if now - last > ERROR_ANNOUNCE_COOLDOWN and not self._asked_recently(va):
                m = re.match(r"(\d+)\s+failed", test_status) or \
                    re.search(r"(\d+)\s+failed", test_status)
                n = m.group(1) if m else None
                self._announced_tests[active] = now
                if n:
                    word = "test" if n == "1" else "tests"
                    await self._speak(va, f"Sir, {n} {word} just failed in {active}.")
                else:
                    await self._speak(va, f"Sir, a test just failed in {active}.")

        self._prev_has_errors = has_errors

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _quiet(va) -> bool:
        lst = getattr(va, "listener", None)
        return bool(getattr(lst, "quiet_mode", False)) if lst else False

    @staticmethod
    def _asked_recently(va) -> bool:
        """True if Leon mentioned the error/file in the last RECENT_ASK_GRACE secs
        — so we don't announce something he's already engaging with."""
        try:
            from core.conversation_manager import conversation
            hist = conversation.get_history()
        except Exception:
            return False
        kws = ("error", "bug", "wrong", "fail", "broke", "broken", "fix", "test")
        # Only the most recent user turn matters for "just asked".
        for m in reversed(hist):
            if m.get("role") == "user":
                return any(k in m.get("content", "").lower() for k in kws)
        return False

    async def _speak(self, va, text: str) -> None:
        """Speak via the shared proactive barge-in path (mirrors ambient_context)."""
        if va is None or not text:
            return
        speaker = getattr(va, "speaker", None)
        if speaker is None or getattr(speaker, "is_speaking", False):
            return
        try:
            import core.proactive_alerts as pa
        except Exception:
            pa = None
        if pa is not None and getattr(pa, "jarvis_speaking", False):
            return
        ui = getattr(va, "ui_emit", None)
        if callable(ui):
            try:
                ui("jarvis", text)
            except Exception:
                pass
        if pa is not None:
            pa.jarvis_speaking = True
        try:
            gen_id = speaker.reset()
            await asyncio.to_thread(speaker.speak, text, gen_id)
        finally:
            if pa is not None:
                pa.jarvis_speaking = False


async def start_background_loop(get_va=None, interval: int = POLL_INTERVAL) -> None:
    """Entrypoint: build the engine and run its loop (await this in a task)."""
    engine = EditorContextEngine(get_va=get_va, interval=interval)
    await engine.run()
