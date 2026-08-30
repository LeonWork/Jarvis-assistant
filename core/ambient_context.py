"""
JARVIS AMBIENT CONTEXT
======================
Always-on situational awareness. A lightweight background loop keeps a cheap,
always-current picture of what Leon is doing — frontmost app, window title,
browser URL, terminal directory, and whether he's in a meeting — refreshed every
~15 seconds via AppleScript (no Vision API). A heavier Claude Vision summary is
captured only on meaningful app changes, hard-rate-limited to at most once per
60 seconds.

The result lives in an in-memory singleton (never SQLite — this is ephemeral) and
is injected silently into the system-prompt suffix on every Claude call, so
Jarvis knows what Leon is working on without being told.

Layered behaviors:
- Privacy gate: sensitive apps are never Vision-captured and only ever reported
  as "[private]".
- Meeting guard: while in a meeting, proactive alerts and ambient speech are
  suppressed; when it ends, Jarvis delivers a one-line debrief.
- Significant-change speech: a sparse spoken observation on joining a meeting,
  returning to code after a long break, or late-night work.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import threading
import time
from datetime import datetime

# Reuse the proven cheap collectors instead of re-writing the AppleScript.
from tools.screen_watcher import (
    get_active_app,
    get_window_title,
    get_browser_url,
    BROWSER_APPS,
)

# ── Configuration ─────────────────────────────────────────────────────────────

# Apps worth a Vision summary when they become frontmost.
VISION_ELIGIBLE_APPS = [
    "Xcode", "Code", "Visual Studio Code", "Cursor", "Figma", "Safari",
    "Google Chrome", "Arc", "Notes", "Notion", "Terminal", "iTerm2",
    "Microsoft Excel", "Numbers", "Keynote", "Microsoft Word", "Pages",
]
VISION_ELIGIBLE_LOWER = {a.lower() for a in VISION_ELIGIBLE_APPS}

# Apps that must NEVER be Vision-captured or have their window title exposed.
# Hardcoded on purpose — not preference-driven — so a reset setting can't leak.
PRIVACY_APPS = [
    "1Password", "Keychain Access", "System Preferences", "System Settings",
    "Signal", "FaceTime", "Banking",
]
PRIVACY_LOWER = {a.lower() for a in PRIVACY_APPS}

VISION_PROMPT = (
    "Describe what the user is working on in one sentence. Be specific: mention "
    "file names, document titles, website URLs, or code topics if visible. Do not "
    "describe the UI chrome, only the content."
)

VISION_MIN_GAP = 60       # hard global floor between Vision calls (seconds)
VISION_PERIOD = 300       # re-capture the same app at most this often (seconds)
VISION_MAX_AGE = 300      # omit the Vision summary from the prompt once older
FRESHNESS_WINDOW = 60     # omit the whole ambient block if the snapshot is staler

# ── In-memory singleton ───────────────────────────────────────────────────────

_state: dict = {}
_lock = threading.Lock()


def _is_private(app: str) -> bool:
    al = (app or "").lower()
    return any(p in al for p in PRIVACY_LOWER)


def _terminal_cwd(title: str) -> str | None:
    """Best-effort working directory from a terminal window title (cheap, no lsof)."""
    if not title:
        return None
    m = re.search(r"(~?/[^\s]+)", title)
    return m.group(1) if m else None


def _detect_meeting() -> bool:
    """Best-effort: True if a real call appears to be in progress.
    Zoom shows a 'Zoom Meeting' window only in-call; Google Meet / Teams are
    detected from an active meeting-room URL in a browser tab."""
    # Zoom in-call window
    try:
        z = subprocess.run(
            ["osascript", "-e",
             'tell application "System Events" to (name of windows of '
             '(processes whose name contains "zoom")) as string'],
            capture_output=True, text=True, timeout=2,
        )
        if "Zoom Meeting" in (z.stdout or ""):
            return True
    except Exception:
        pass
    # Google Meet / Teams meeting-room URLs in a browser tab
    for script in (
        'tell application "Google Chrome" to get URL of tabs of windows',
        'tell application "Safari" to get URL of every tab of every window',
    ):
        try:
            r = subprocess.run(["osascript", "-e", script],
                               capture_output=True, text=True, timeout=2)
            out = r.stdout or ""
        except Exception:
            continue
        if re.search(r"meet\.google\.com/[a-z]{3,}-[a-z]{3,}-[a-z]{3,}", out):
            return True
        if "teams.microsoft.com" in out and ("meetup-join" in out or "/call" in out):
            return True
    return False


def _collect() -> dict:
    """Gather the cheap signals once (blocking — call via a thread)."""
    app = get_active_app()
    private = _is_private(app)
    now = datetime.now()
    snap = {
        "app": "[private]" if private else (app or ""),
        "window": None,
        "url": None,
        "cwd": None,
        "in_meeting": _detect_meeting(),
        "private": private,
        "last_updated": now.isoformat(),
        "_t": time.time(),
    }
    if not private and app:
        title = get_window_title(app)
        snap["window"] = title or None
        al = app.lower()
        if al in BROWSER_APPS:
            snap["url"] = get_browser_url() or None
        if al in ("terminal", "iterm2", "iterm"):
            snap["cwd"] = _terminal_cwd(title)
    return snap


def get_snapshot() -> dict:
    """Cheap, non-blocking copy of the current ambient context (dict lookup only)."""
    with _lock:
        s = dict(_state)
    vt = s.get("vision_updated_at")
    s["vision_age_seconds"] = int(time.time() - vt) if vt else None
    return s


async def get() -> dict:
    """Async accessor. Returns the current snapshot, refreshing the cheap signals
    first if the singleton is empty or stale (so a standalone call still works)."""
    s = get_snapshot()
    if not s.get("app") or (time.time() - s.get("_t", 0)) > FRESHNESS_WINDOW:
        snap = await asyncio.to_thread(_collect)
        with _lock:
            _state.update(snap)
        s = get_snapshot()
    return s


def is_in_meeting() -> bool:
    with _lock:
        return bool(_state.get("in_meeting", False))


def get_frontmost_app() -> str:
    """Clean getter for the current frontmost app name (cheap dict lookup).
    Other modules (e.g. editor_context) reuse this instead of re-running the
    AppleScript, so app detection lives in exactly one place."""
    with _lock:
        return _state.get("app", "") or ""


# ── Background engine ─────────────────────────────────────────────────────────

class AmbientContextEngine:
    def __init__(self, get_va=None, interval: int = 15):
        self.get_va = get_va or (lambda: None)
        self.interval = interval
        self._last_vision_t = 0.0
        self._last_vision_app: str | None = None
        self._last_coding_t = 0.0
        self._was_in_meeting = False
        self._meeting_started_t: float | None = None
        self._last_latenight_t = 0.0

    async def run(self) -> None:
        print(f"🛰️  Ambient context engine running (poll every {self.interval}s)")
        try:
            while True:
                try:
                    await self._tick()
                except Exception as e:
                    print(f"[Ambient] tick error: {e}")
                await asyncio.sleep(self.interval)
        except asyncio.CancelledError:
            print("🛰️  Ambient context engine stopped")
            raise

    async def _tick(self) -> None:
        va = self.get_va()
        quiet = False
        if va is not None:
            lst = getattr(va, "listener", None)
            quiet = bool(getattr(lst, "quiet_mode", False)) if lst else False

        snap = await asyncio.to_thread(_collect)
        with _lock:
            _state.update(snap)
            _state["quiet"] = quiet

        in_meeting = snap["in_meeting"]
        await self._handle_meeting_transition(va, in_meeting, quiet)

        if snap["private"]:
            return  # privacy gate: no Vision, no ambient speech

        await self._maybe_vision(va, snap["app"], in_meeting)
        await self._maybe_speak_observation(va, snap["app"], in_meeting, quiet)

    # ── Vision (debounced + hard rate-limited) ────────────────────────────────

    async def _maybe_vision(self, va, app: str, in_meeting: bool) -> None:
        if in_meeting or not app:
            return
        if app.lower() not in VISION_ELIGIBLE_LOWER:
            return
        now = time.time()
        # Hard global floor — never more than one Vision call per 60s, no matter
        # how fast apps are switching.
        if now - self._last_vision_t < VISION_MIN_GAP:
            return
        app_changed = app != self._last_vision_app
        due = now - self._last_vision_t >= VISION_PERIOD
        if not (app_changed or due):
            return

        # Throttle regardless of outcome so a failing capture can't spin.
        self._last_vision_t = now
        self._last_vision_app = app

        vc = getattr(va, "vision_control", None) if va else None
        mc = getattr(va, "mac_controller", None) if va else None
        summary = ""
        try:
            if vc is not None and hasattr(vc, "capture_and_describe"):
                summary = await asyncio.to_thread(vc.capture_and_describe, VISION_PROMPT)
            elif mc is not None:
                summary = await asyncio.to_thread(mc.see_screen, VISION_PROMPT)
        except Exception as e:
            print(f"[Ambient] vision error: {e}")
            return
        if summary:
            with _lock:
                _state["vision_summary"] = summary
                _state["vision_updated_at"] = time.time()
            print(f"[Ambient] vision: {summary[:80]!r}")

    # ── Meeting guard ─────────────────────────────────────────────────────────

    async def _handle_meeting_transition(self, va, in_meeting: bool, quiet: bool) -> None:
        if in_meeting and not self._was_in_meeting:
            self._was_in_meeting = True
            self._meeting_started_t = time.time()
            if not quiet:
                await self._speak(
                    va, "You've joined a meeting. I'll keep quiet unless you need me."
                )
        elif not in_meeting and self._was_in_meeting:
            self._was_in_meeting = False
            await self._post_meeting_debrief(va, quiet)

    async def _post_meeting_debrief(self, va, quiet: bool) -> None:
        started = self._meeting_started_t or 0.0
        self._meeting_started_t = None
        if va is None or quiet:
            return
        n = 0
        gm = getattr(va, "gmail", None)
        if gm and getattr(gm, "service", None) and started:
            mins = max(1, int((time.time() - started) / 60))
            try:
                res = await asyncio.to_thread(
                    lambda: gm.service.users().messages().list(
                        userId="me", labelIds=["INBOX", "UNREAD"],
                        q=f"newer_than:{mins}m", maxResults=20,
                    ).execute()
                )
                n = len(res.get("messages", []))
            except Exception:
                n = 0
        if n > 0:
            msg = (f"Meeting's over. You have {n} item{'s' if n != 1 else ''} "
                   "that came in while you were in there.")
        else:
            msg = "Meeting's over. Nothing urgent came in."
        await self._speak(va, msg)

    # ── Significant-change observations ───────────────────────────────────────

    async def _maybe_speak_observation(self, va, app: str, in_meeting: bool,
                                       quiet: bool) -> None:
        if va is None or in_meeting or quiet:
            return
        now = time.time()
        al = (app or "").lower()

        # Returning to code after a long break (> 2 hours).
        if any(c in al for c in ("code", "cursor", "xcode")):
            if self._last_coding_t and (now - self._last_coding_t) > 2 * 3600:
                await self._speak(va, "Welcome back to the code, sir.")
            self._last_coding_t = now

        # Late-night nudge — once per night (6h cooldown), and only for an
        # established user so it never fires on day one.
        hour = datetime.now().hour
        if (hour >= 23 or hour < 4) and (now - self._last_latenight_t) > 6 * 3600:
            try:
                from memory.memory import get_interaction_count
                ic = get_interaction_count()
            except Exception:
                ic = 0
            if ic > 50:
                self._last_latenight_t = now
                await self._speak(va, "Still at it, sir.")

    # ── Speech (shares the proactive barge-in flag) ───────────────────────────

    async def _speak(self, va, text: str) -> None:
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
            return  # don't talk over a proactive alert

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


async def start_background_loop(get_va=None, interval: int = 15) -> None:
    """Entrypoint: build the engine and run its loop (await this in a task)."""
    engine = AmbientContextEngine(get_va=get_va, interval=interval)
    await engine.run()
