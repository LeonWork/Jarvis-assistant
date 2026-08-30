"""
JARVIS MACRO RECORDER
Record real clicks, keystrokes, and scrolls (with their natural timing and the
frontmost-app context), store them as named macros in jarvis.db, and replay them.

Capture uses a macOS Quartz CGEventTap running on a CFRunLoop in a background
thread — no third-party input-capture dependency (pyobjc/Quartz ships with the
environment). Replay uses PyAutoGUI.

Event coordinates from CGEventGetLocation are in global logical points, which is
exactly the coordinate space PyAutoGUI clicks in, so no Retina scaling is needed
on replay.

Permissions: recording AND replay need Accessibility access
(System Settings → Privacy & Security → Accessibility → enable Terminal/Python).

Keystroke redaction: macOS shields the tap while Secure Event Input is active
(system password fields), but that does NOT cover custom login forms, API-key
paste targets, or a bank page in a browser. As a conservative backstop, keystroke
CHARACTERS are dropped at capture time whenever the frontmost app or its focused
window title matches mac_control_safety's BLOCKED_CONTEXTS / FINANCIAL terms. The
event itself is kept so replay timing/shape stays intact; the characters never
reach jarvis.db, and redacted steps are skipped (not typed) on replay.
"""

import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection, log_task
from tools.mac_apps import process_name
# The single source of truth for sensitive on-screen contexts. Imported as
# LISTS rather than via safety_block() on purpose: safety_block honours
# APPROVAL_PHRASES, and a window title that happens to contain 'approved'
# must not be able to switch redaction off.
from tools.mac_control_safety import BLOCKED_CONTEXTS, FINANCIAL
# FIDES turn-taint invariant. Imported defensively for the same reason
# gmail_calendar does it: a failure to import must never break macro routing —
# fides_check then fails open exactly as it does when no turn was threaded.
try:
    from core.turn_taint import fides_check
except Exception:  # pragma: no cover - only when core/ is unavailable
    def fides_check(kind, turn, *, approved=False, args_text=""):
        class _Allow:
            allowed = True
            reason = ""
        return _Allow()

try:
    import pyautogui
    _PYAUTOGUI = True
except Exception:
    _PYAUTOGUI = False

try:
    import Quartz
    from AppKit import NSWorkspace
    _QUARTZ = True
except Exception:
    _QUARTZ = False

# Quartz keycode → PyAutoGUI key name, for non-printable / special keys.
_SPECIAL_KEYS = {
    36: "enter", 76: "enter", 48: "tab", 49: "space", 51: "backspace",
    53: "escape", 117: "delete", 123: "left", 124: "right", 125: "down",
    126: "up", 115: "home", 119: "end", 116: "pageup", 121: "pagedown",
    122: "f1", 120: "f2", 99: "f3", 118: "f4", 96: "f5", 97: "f6",
}
_CAP_DELAY = 3.0  # cap any inter-event pause at 3s so replay stays snappy

# Sensitive-context vocabulary for keystroke redaction (§ docstring). Union of the
# two shared lists — over-redacting is safe here, under-redacting is not.
_SENSITIVE_TERMS = tuple(BLOCKED_CONTEXTS) + tuple(FINANCIAL)
# How long a sensitivity verdict may be reused. The window-title read costs
# ~0.4ms (measured), which is fine occasionally but not on every keystroke of a
# fast typist. A verdict is ALSO recomputed immediately whenever the frontmost app
# changes, so this TTL only bounds staleness *within* one app (e.g. a browser tab
# switching to a bank page).
_CTX_TTL = 0.25


# ── AX enrichment (Item 17, Piece D) ────────────────────────────────────────
# Hit-test the click point and record what was under it, so a captured step
# carries WHAT was clicked and not only WHERE. Measured before being built:
# scripts/spike_ax_hittest.py put the hit-test plus the three attribute reads at
# ~4.4 ms p50 / ~5-6 ms p95 inside a real tap callback, and
# kCGEventTapDisabledByTimeout never fired across 120 enriched callbacks — so
# this runs SYNCHRONOUSLY. The deferred-enrichment design was rejected on
# correctness, not cost: re-hit-testing after the UI has moved on can resolve a
# different element than the one the user actually clicked.
#
# Imported defensively. A machine without ApplicationServices (CI, Linux) must
# still be able to import the recorder; enrichment simply becomes a no-op.
try:
    from ApplicationServices import (
        AXUIElementCreateSystemWide,
        AXUIElementCopyElementAtPosition,
        AXUIElementCopyAttributeValue,
        AXValueGetValue,
        AXValueGetType,
        kAXErrorSuccess,
        kAXValueCGPointType,
        kAXValueCGSizeType,
    )
    _AX_SYSTEM_WIDE = AXUIElementCreateSystemWide()
except Exception:  # pragma: no cover - non-mac / no PyObjC
    _AX_SYSTEM_WIDE = None

# (AX attribute, key we store it under). Role is the only field the stability
# probe found never drifted; title is the better-covered but state-dependent one
# ("Reload this page" / "Stop loading this page" is one button); identifier is
# mostly absent and is 0% present on browser click targets. All three are stored
# for whatever a future resolver can make of them — none is relied on here.
_AX_ATTRS = (("AXRole", "role"), ("AXTitle", "title"), ("AXIdentifier", "identifier"))


def _ax_enabled() -> bool:
    return os.getenv("JARVIS_MACRO_AX_ENRICH", "1").strip() != "0"


def _resolver_enabled() -> bool:
    """Kill-switch back to the legacy absolute-coordinate replay path.

    The resolver changes both HOW a step is targeted and what happens when one
    fails (abort, not continue-and-count), so there has to be a way back."""
    return os.getenv("JARVIS_MACRO_RESOLVER", "1").strip() != "0"


def _unwrap_axvalue(axvalue):
    """An AXValue point/size as a plain (a, b) tuple, or None.

    Mirrors AccessibilityControl._unwrap_point rather than importing it: this
    module must stay importable (and this callback must stay cheap) without
    pulling in the whole accessibility_control stack."""
    if axvalue is None:
        return None
    try:
        t = AXValueGetType(axvalue)
        if t == kAXValueCGPointType:
            ok, pt = AXValueGetValue(axvalue, kAXValueCGPointType, None)
            if ok:
                return (float(pt.x), float(pt.y))
        elif t == kAXValueCGSizeType:
            ok, sz = AXValueGetValue(axvalue, kAXValueCGSizeType, None)
            if ok:
                return (float(sz.width), float(sz.height))
    except Exception:
        pass
    return None


def _ax_frame(el) -> list | None:
    """The element's [x, y, w, h] in global points, or None if unreadable.

    Stored so replay can click at the recorded OFFSET WITHIN the element after
    re-finding it, instead of at an absolute screen coordinate. That offset is
    the whole point for controls whose only AX action is something like
    AXShowMenu — a text area's click sets a caret position, which no AX action
    can express. Two extra attribute reads on an element already in hand; no
    second hit-test.
    """
    try:
        e1, pos = AXUIElementCopyAttributeValue(el, "AXPosition", None)
        e2, size = AXUIElementCopyAttributeValue(el, "AXSize", None)
        if e1 != kAXErrorSuccess or e2 != kAXErrorSuccess:
            return None
        p, s = _unwrap_axvalue(pos), _unwrap_axvalue(size)
        if not p or not s:
            return None
        return [round(p[0], 1), round(p[1], 1), round(s[0], 1), round(s[1], 1)]
    except Exception:
        return None


def _ax_enrich(x: float, y: float) -> dict:
    """What is under (x, y), as {role/title/identifier/frame}. {} if unavailable.

    Never raises. Enrichment is additive metadata and must never be a
    precondition for recording a step — a hit-test that resolves nothing (6 of
    605 samples in the spike) degrades to today's coordinate-only capture.
    """
    if _AX_SYSTEM_WIDE is None or not _ax_enabled():
        return {}
    try:
        err, el = AXUIElementCopyElementAtPosition(
            _AX_SYSTEM_WIDE, float(x), float(y), None)
        if err != kAXErrorSuccess or el is None:
            return {}
        out = {}
        for attr, key in _AX_ATTRS:
            e2, val = AXUIElementCopyAttributeValue(el, attr, None)
            if e2 == kAXErrorSuccess and val is not None:
                sval = str(val).strip()
                if sval:
                    out[key] = sval
        frame = _ax_frame(el)
        if frame:
            out["frame"] = frame
            # Offset of the click INSIDE the element. Precomputed at capture time
            # because it is only meaningful against the frame measured in the
            # same instant; deriving it later from a re-read frame would silently
            # use post-click geometry.
            w, h = frame[2], frame[3]
            if w > 0 and h > 0:
                out["frame_offset"] = [round((float(x) - frame[0]) / w, 4),
                                       round((float(y) - frame[1]) / h, 4)]
        return out
    except Exception as e:
        print(f"[DBG MACRO] AX enrichment failed, keeping coordinates only: {e}")
        return {}


def _init_macro_table():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS macros (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            app_context TEXT,
            events TEXT NOT NULL,
            event_count INTEGER DEFAULT 0,
            duration REAL DEFAULT 0,
            run_count INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            last_run TEXT
        )
    """)
    # Migration: window bounds of the recorded app at record time, used to warn
    # (at the gate) if the window has moved/resized before replay. Older DBs
    # won't have the column — add it idempotently.
    try:
        conn.execute("ALTER TABLE macros ADD COLUMN window_bounds TEXT")
    except Exception:
        pass  # already present
    conn.commit()
    conn.close()


_init_macro_table()


def _window_bounds(app_name: str) -> dict | None:
    """Front-window (x, y, w, h) of `app_name` via System Events, or None if it
    can't be read (no window, AX timeout, etc.). Short timeout so a stuck app
    can't stall the macro gate; failure just means no drift warning."""
    if not app_name:
        return None
    proc = process_name(app_name)
    script = (
        'tell application "System Events"\n'
        '  try\n'
        f'    tell process "{proc}"\n'
        '      set p to position of front window\n'
        '      set s to size of front window\n'
        '      return (item 1 of p as string) & "," & (item 2 of p as string) '
        '& "," & (item 1 of s as string) & "," & (item 2 of s as string)\n'
        '    end tell\n'
        '  end try\n'
        'end tell'
    )
    try:
        import subprocess
        r = subprocess.run(["osascript", "-e", script],
                           capture_output=True, text=True, timeout=3)
        out = r.stdout.strip()
        if out:
            x, y, w, h = [int(float(v.strip())) for v in out.split(",")]
            return {"x": x, "y": y, "w": w, "h": h}
    except Exception:
        pass
    return None


def _frontmost_app() -> str:
    if not _QUARTZ:
        return ""
    try:
        return NSWorkspace.sharedWorkspace().frontmostApplication().localizedName() or ""
    except Exception:
        return ""


def _focused_window_title() -> str:
    """Title of the frontmost app's foreground window, or "" if unreadable.

    Uses CGWindowList rather than System Events/AX: measured p50 0.39ms vs the
    ~50ms+ an osascript round-trip costs, which matters because this feeds a
    check made during event capture. Reading kCGWindowName needs Screen
    Recording; without it the title comes back empty and the caller falls back
    to matching on the app name alone (fail-open on the TITLE, never on the app).
    """
    if not _QUARTZ:
        return ""
    try:
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return ""
        pid = app.processIdentifier()
        windows = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly
            | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        ) or []
        for w in windows:
            # Layer 0 is the normal window layer — skip menu bars, overlays, etc.
            if w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowLayer", 1) == 0:
                return w.get("kCGWindowName") or ""
    except Exception:
        pass
    return ""


def is_blocked_app(app: str) -> bool:
    """True if recording must not even START with `app` frontmost.

    Deliberately NARROWER than is_sensitive_context: only BLOCKED_CONTEXTS
    (Keychain, System Settings, the Privacy panes), and only the app name — not
    the window title. Recording a macro in a browser that merely has a bank tab
    open is a legitimate thing to want; per-keystroke redaction already covers
    that case. Recording inside Keychain never is.
    """
    low = (app or "").lower()
    return any(term in low for term in BLOCKED_CONTEXTS)


def is_sensitive_context(app: str, window_title: str = "") -> bool:
    """True if this on-screen context is one whose keystrokes must not be stored.

    Pure over (app, title) so it is testable without a live screen. Matches the
    SHARED BLOCKED_CONTEXTS/FINANCIAL vocabulary — this deliberately does not try
    to detect "secure fields" generically, which is a much harder problem; it is
    a conservative blocklist backstop behind macOS's own Secure Event Input.
    """
    blob = f"{app or ''} {window_title or ''}".lower()
    return any(term in blob for term in _SENSITIVE_TERMS)


class MacroRecorder:
    def __init__(self):
        self.available = _QUARTZ and _PYAUTOGUI
        self.recording = False
        self._events: list[dict] = []
        self._tap = None
        self._runloop = None
        self._thread: threading.Thread | None = None
        self._last_t = 0.0
        self._start_app = ""
        self.progress_callback = None
        # Cached sensitive-context verdict (see _sensitive_now).
        self._ctx_app: str | None = None
        self._ctx_at = 0.0
        self._ctx_sensitive = False
        self._redacted_count = 0
        self._enriched_count = 0

    def _emit(self, msg: str):
        if self.progress_callback:
            try:
                self.progress_callback(msg)
            except Exception:
                pass

    # ── recording ────────────────────────────────────────────────

    def start_recording(self) -> str:
        if not self.available:
            return ("Macro recording needs macOS Quartz + PyAutoGUI with Accessibility "
                    "access. It's not available right now.")
        if self.recording:
            return "Already recording. Say 'stop recording' when you're done."
        front = _frontmost_app()
        if is_blocked_app(front):
            # Refuse before the tap exists — not after, and not by filtering
            # events. Nothing is created, so there is nothing to leak or stop.
            return (f"I won't record with {front} in front — that's a credentials "
                    f"or system-settings surface. Switch to the app you actually "
                    f"want to record and ask me again.")
        self._events = []
        self._last_t = time.time()
        self._start_app = front
        self._redacted_count = 0
        self._ctx_app = None      # force a fresh verdict for this recording
        self._ctx_at = 0.0
        self.recording = True

        mask = (
            Quartz.CGEventMaskBit(Quartz.kCGEventLeftMouseDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventRightMouseDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventScrollWheel)
        )
        self._tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionListenOnly,
            mask,
            self._on_event,
            None,
        )
        if not self._tap:
            self.recording = False
            return ("I couldn't start the event tap — enable Accessibility for "
                    "Terminal/Python in System Settings → Privacy & Security → Accessibility.")

        self._thread = threading.Thread(target=self._run_tap, daemon=True, name="macro_tap")
        self._thread.start()
        self._emit("⏺  Recording macro — every click and keystroke is being captured.")
        return "Recording. Do your thing, then say 'stop recording, call it [name]'."

    def _run_tap(self):
        source = Quartz.CFMachPortCreateRunLoopSource(None, self._tap, 0)
        self._runloop = Quartz.CFRunLoopGetCurrent()
        Quartz.CFRunLoopAddSource(self._runloop, source, Quartz.kCFRunLoopCommonModes)
        Quartz.CGEventTapEnable(self._tap, True)
        Quartz.CFRunLoopRun()

    def _sensitive_now(self, app: str) -> bool:
        """Cached "are we in a context whose keystrokes must not be stored?".

        Recomputed immediately when the frontmost app changes, and otherwise at
        most every _CTX_TTL seconds — so a browser switching to a bank tab is
        caught within a quarter second without paying the window-title read on
        every keystroke. Fails CLOSED on an unexpected error: if we cannot tell
        where we are, we redact.
        """
        try:
            now = time.time()
            if app != self._ctx_app or (now - self._ctx_at) >= _CTX_TTL:
                self._ctx_app = app
                self._ctx_at = now
                self._ctx_sensitive = is_sensitive_context(app, _focused_window_title())
            return self._ctx_sensitive
        except Exception as e:
            print(f"[DBG MACRO] sensitivity check failed, redacting: {e}")
            return True

    def _on_event(self, proxy, etype, event, refcon):
        try:
            now = time.time()
            delay = min(now - self._last_t, _CAP_DELAY)
            self._last_t = now
            rec = {"delay": round(delay, 3), "app": _frontmost_app()}

            if etype in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventRightMouseDown):
                loc = Quartz.CGEventGetLocation(event)
                rec["type"] = "click"
                rec["button"] = "right" if etype == Quartz.kCGEventRightMouseDown else "left"
                rec["x"] = round(loc.x)
                rec["y"] = round(loc.y)
                # Append BEFORE enriching, deliberately: the raw step is
                # committed first so that a hit-test which throws, hangs or
                # resolves nothing leaves a coordinate-only step behind rather
                # than losing the click. rec is in the list by reference, so the
                # update below attaches to the step already recorded.
                self._events.append(rec)
                # Skip enrichment wherever keystrokes would be redacted. A click
                # target's AXTitle in a banking window can itself be the secret
                # (an account number rendered as a button label), so the same
                # fail-closed rule that governs characters governs labels.
                if not self._sensitive_now(rec["app"]):
                    ax = _ax_enrich(loc.x, loc.y)
                    if ax:
                        rec.update(ax)
                        self._enriched_count += 1
            elif etype == Quartz.kCGEventScrollWheel:
                dy = Quartz.CGEventGetIntegerValueField(
                    event, Quartz.kCGScrollWheelEventDeltaAxis1)
                rec["type"] = "scroll"
                rec["dy"] = int(dy)
                self._events.append(rec)
            elif etype == Quartz.kCGEventKeyDown:
                keycode = Quartz.CGEventGetIntegerValueField(
                    event, Quartz.kCGKeyboardEventKeycode)
                flags = Quartz.CGEventGetFlags(event)
                mods = []
                if flags & Quartz.kCGEventFlagMaskCommand:
                    mods.append("command")
                if flags & Quartz.kCGEventFlagMaskControl:
                    mods.append("ctrl")
                if flags & Quartz.kCGEventFlagMaskAlternate:
                    mods.append("option")
                if flags & Quartz.kCGEventFlagMaskShift:
                    mods.append("shift")
                # Unicode char for this keypress (handles layout/shift correctly).
                _l, chars = Quartz.CGEventKeyboardGetUnicodeString(event, 4, None, None)
                rec["type"] = "key"
                rec["mods"] = mods
                if self._sensitive_now(rec["app"]):
                    # Sensitive context: keep the event so replay timing/shape is
                    # preserved, but never let the characters reach the DB. Note
                    # the modifiers are dropped too — a redacted step is skipped
                    # wholesale on replay, so keeping them would only leak shape.
                    rec["mods"] = []
                    rec["key"] = ""
                    rec["redacted"] = True
                    self._redacted_count += 1
                    self._events.append(rec)
                    return event
                if keycode in _SPECIAL_KEYS:
                    rec["key"] = _SPECIAL_KEYS[keycode]
                elif mods and chars and chars.strip():
                    # Hotkey like cmd+t — store the base letter.
                    rec["key"] = chars.lower()
                elif chars:
                    rec["key"] = chars  # printable character(s)
                else:
                    rec["key"] = f"keycode_{keycode}"
                self._events.append(rec)
        except Exception as e:
            print(f"[DBG MACRO] event capture error: {e}")
        return event

    def stop_recording(self, name: str | None = None) -> str:
        if not self.recording:
            return "I'm not recording anything right now."
        self.recording = False
        try:
            if self._tap:
                Quartz.CGEventTapEnable(self._tap, False)
            if self._runloop:
                Quartz.CFRunLoopStop(self._runloop)
        except Exception:
            pass
        self._tap = None
        self._runloop = None

        events = list(self._events)
        if not events:
            return "I didn't capture any actions — nothing to save."
        duration = round(sum(e.get("delay", 0) for e in events), 1)

        # Snapshot the recorded app's window geometry now, so replay can warn if
        # it has drifted. Best-effort — None if the app has no readable window.
        wb = _window_bounds(self._start_app)
        wb_json = json.dumps(wb) if wb else None

        if not name:
            # Stash unsaved so "call it X" can name it right after.
            self._unsaved = events
            self._unsaved_app = self._start_app
            self._unsaved_bounds = wb_json
            return (f"Stopped — captured {len(events)} actions over {duration}s. "
                    f"What should I call this macro?")
        return self._save(name, events, self._start_app, duration, wb_json)

    def _save(self, name: str, events: list[dict], app: str, duration: float,
              window_bounds: str | None = None) -> str:
        name = name.strip().lower()
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO macros "
            "(name, app_context, events, event_count, duration, window_bounds) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (name, app, json.dumps(events), len(events), duration, window_bounds),
        )
        conn.commit()
        conn.close()
        log_task("macro", f"Recorded macro '{name}' ({len(events)} events)")
        redacted = sum(1 for e in events if e.get("redacted"))
        note = ""
        if redacted:
            note = (f" {redacted} keystroke{'s' if redacted != 1 else ''} were in a "
                    f"sensitive app or window, so I kept their timing but not their "
                    f"characters — those steps won't type anything on replay.")
        return (f"Saved macro '{name}' — {len(events)} actions, {duration}s.{note} "
                f"Say 'run my {name} macro'.")

    def name_last_recording(self, name: str) -> str | None:
        events = getattr(self, "_unsaved", None)
        if not events:
            return None
        app = getattr(self, "_unsaved_app", "")
        wb_json = getattr(self, "_unsaved_bounds", None)
        duration = round(sum(e.get("delay", 0) for e in events), 1)
        self._unsaved = None
        self._unsaved_bounds = None
        return self._save(name, events, app, duration, wb_json)

    # ── replay ───────────────────────────────────────────────────

    def list_macros(self) -> list[dict]:
        conn = get_connection()
        rows = conn.execute(
            "SELECT name, app_context, event_count, duration, run_count "
            "FROM macros ORDER BY COALESCE(last_run, created_at) DESC"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def _load(self, name: str) -> dict | None:
        name = name.strip().lower()
        conn = get_connection()
        row = conn.execute(
            "SELECT * FROM macros WHERE name = ? COLLATE NOCASE", (name,)
        ).fetchone()
        if not row:
            # Space/underscore tolerant fuzzy match.
            alt = name.replace(" ", "_")
            row = conn.execute(
                "SELECT * FROM macros WHERE REPLACE(name,' ','_') = ? COLLATE NOCASE", (alt,)
            ).fetchone()
        conn.close()
        return dict(row) if row else None

    def replay(self, name: str, smart: bool = True, progress_callback=None,
               coordinate_approved: bool = False) -> str:
        if not self.available:
            return "Macro replay needs PyAutoGUI with Accessibility access."
        if progress_callback:
            self.progress_callback = progress_callback
        macro = self._load(name)
        if not macro:
            available = ", ".join(m["name"] for m in self.list_macros()[:8]) or "none yet"
            return f"I don't have a macro called '{name}'. Saved macros: {available}."

        events = json.loads(macro["events"])
        recorded_app = macro.get("app_context") or ""

        if _resolver_enabled():
            return self._replay_resolved(name, macro, events, recorded_app,
                                         coordinate_approved)

        # Smart replay: make sure the app the macro was recorded in is frontmost,
        # so coordinates land where they were captured. This is the "adapt if the
        # UI state doesn't match" guard.
        if smart and recorded_app and _frontmost_app() != recorded_app:
            self._emit(f"⚙️  Bringing {recorded_app} to the front before replay…")
            try:
                import subprocess
                subprocess.run(["open", "-a", recorded_app], timeout=10)
                time.sleep(1.2)
            except Exception:
                pass

        self._emit(f"▶️  Running macro '{name}' — {len(events)} actions.")
        failed = []
        for i, e in enumerate(events):
            time.sleep(min(e.get("delay", 0.1), _CAP_DELAY))
            err = self._play_one(e)
            if err:
                # Fail loud, don't silently swallow: record the misfire and tell
                # the user. We keep going (the remaining steps may still be useful
                # and the user already confirmed the run) but surface the count.
                label = f"#{i + 1} {e.get('type', '?')}"
                failed.append(label)
                self._emit(f"⚠️  Step {label} failed: {err}")
        self._bump_run_count(name)
        log_task("macro", f"Replayed macro '{name}' ({len(failed)} failed)")
        total = len(events)
        redacted = sum(1 for e in events if e.get("redacted"))
        if redacted:
            self._emit(f"🔒 Skipped {redacted} redacted keystroke(s) — captured in "
                       f"a sensitive context, so the characters were never stored.")
        if failed:
            shown = ", ".join(failed[:5]) + ("…" if len(failed) > 5 else "")
            return (f"Replayed {total - len(failed)} of {total} actions for "
                    f"'{name}' — {len(failed)} failed ({shown}). The recording's "
                    f"window may have moved, or a target was off-screen.")
        return f"Ran macro '{name}' — {total} actions replayed."

    def _replay_resolved(self, name: str, macro: dict, events: list[dict],
                         recorded_app: str, coordinate_approved: bool) -> str:
        """Replay through the three-tier resolver, aborting on the first step
        whose target cannot be identified.

        Deliberately different from the legacy path below, which replays absolute
        coordinates and continues past failures. Once a step's TARGET could not
        be found, every later step is acting on a UI that is not in the state the
        recording assumed, so counting failures and carrying on is not safe."""
        from tools.macro_resolver import replay_resolved

        rec_win = None
        raw = macro.get("window_bounds")
        if raw:
            try:
                rec_win = json.loads(raw)
            except Exception:
                rec_win = None

        self._emit(f"▶️  Running macro '{name}' — {len(events)} actions "
                   f"(resolved replay).")
        outcome = replay_resolved(
            events, recorded_app, rec_win,
            coordinate_approved=coordinate_approved,
            emit=self._emit, play_input=self._play_one,
        )
        self._bump_run_count(name)
        # Structured result for callers that need to act on WHY a run stopped —
        # the voice gate re-stages a coordinate-approved run off this.
        self.last_replay_outcome = outcome
        log_task("macro", f"Replayed macro '{name}' "
                          f"({outcome.completed}/{outcome.total}, "
                          f"{'ok' if outcome.ok else 'aborted'})")

        redacted = sum(1 for e in events if e.get("redacted"))
        if redacted and outcome.ok:
            self._emit(f"🔒 Skipped {redacted} redacted keystroke(s) — captured in "
                       f"a sensitive context, so the characters were never stored.")
        if outcome.ok:
            return f"Ran macro '{name}' — {outcome.message}"
        msg = (f"{outcome.message} I stopped there rather than run the "
               f"remaining {outcome.total - outcome.completed} action(s) against "
               f"a screen that isn't in the state the recording expected.")
        return msg

    def _play_one(self, e: dict) -> str | None:
        """Replay one event. Returns None on success (or an intentional skip),
        or a short error string on failure — the caller surfaces it rather than
        swallowing it silently."""
        etype = e.get("type")
        try:
            if etype == "click":
                button = e.get("button", "left")
                pyautogui.click(e["x"], e["y"], button=button)
            elif etype == "scroll":
                pyautogui.scroll(e.get("dy", 0) * 10)
            elif etype == "key":
                if e.get("redacted"):
                    # Captured in a sensitive context, so the characters were
                    # never stored. Nothing to type — an intentional skip, not a
                    # failure. replay() counts these separately and says so.
                    return None
                key = e.get("key", "")
                mods = e.get("mods", [])
                if mods:
                    pyautogui.hotkey(*[self._mod_name(m) for m in mods] + [key])
                elif key in (
                    "enter", "tab", "space", "backspace", "escape", "delete",
                    "left", "right", "up", "down", "home", "end", "pageup", "pagedown",
                ) or key.startswith("f"):
                    pyautogui.press(key)
                elif key.startswith("keycode_"):
                    pass  # unmappable — intentional skip, not a failure
                else:
                    pyautogui.typewrite(key, interval=0.01)
            return None
        except Exception as ex:
            print(f"[DBG MACRO] replay step error ({etype}): {ex}")
            return str(ex)

    @staticmethod
    def _mod_name(m: str) -> str:
        return {"command": "command", "ctrl": "ctrl", "option": "option", "shift": "shift"}.get(m, m)

    def _bump_run_count(self, name: str):
        try:
            conn = get_connection()
            conn.execute(
                "UPDATE macros SET run_count = run_count + 1, last_run = datetime('now') "
                "WHERE name = ? COLLATE NOCASE", (name.strip().lower(),))
            conn.commit()
            conn.close()
        except Exception:
            pass

    def delete_macro(self, name: str) -> str:
        conn = get_connection()
        cur = conn.execute("DELETE FROM macros WHERE name = ? COLLATE NOCASE",
                           (name.strip().lower(),))
        conn.commit()
        conn.close()
        return f"Deleted macro '{name}'." if cur.rowcount else f"No macro named '{name}'."


# ── Voice/web command router ─────────────────────────────────────

def route_macro_command(command: str, recorder: "MacroRecorder",
                        progress_callback=None, assistant=None,
                        turn=None) -> str | None:
    """Route a macro voice/chat command.

    ``turn``: the caller's per-turn TurnTaint, threaded so a replay staged in a
    turn that consumed untrusted content is held (FIDES). None means "no turn
    context was threaded", which fails OPEN — the documented behaviour for
    wiring gaps, not a silent bypass.
    """
    import re
    if recorder is None:
        return None
    if progress_callback:
        recorder.progress_callback = progress_callback
    lower = command.lower().strip()

    # Stop + name in one phrase: "stop recording, call it morning setup"
    m = re.search(r"stop recording(?:[,]?\s+(?:and\s+)?(?:call|name) it\s+(.+))?$", lower)
    if m:
        name = (m.group(1) or "").strip(" .'\"") or None
        return recorder.stop_recording(name)

    if any(p in lower for p in ["start recording", "record a macro", "record my actions",
                                "start a recording", "begin recording"]):
        return recorder.start_recording()

    # "call it X" / "name it X" right after an unnamed stop.
    m = re.search(r"\b(?:call|name) it\s+(.+)$", lower)
    if m and getattr(recorder, "_unsaved", None):
        return recorder.name_last_recording(m.group(1).strip(" .'\""))

    # "run my X macro" / "play the X macro" / "run macro X"
    m = re.search(r"\b(?:run|play|execute|replay)\s+(?:my\s+|the\s+)?(.+?)\s+macro\b", lower)
    if not m:
        m = re.search(r"\b(?:run|play|execute|replay)\s+macro\s+(.+)$", lower)
    if m:
        name = m.group(1).strip()
        macro = recorder._load(name)
        if not macro:
            avail = ", ".join(x["name"] for x in recorder.list_macros()[:8]) or "none yet"
            return f"I don't have a macro called '{name}'. Saved macros: {avail}."
        # Replay fires arbitrary recorded mouse/keyboard input, so it goes through
        # the same unified pending-action gate as every other destructive action
        # (strict confirm phrase + 120s/4-turn TTL). Nothing replays here — the
        # actual replay runs only on confirmation, via _exec_macro_replay.
        n = macro.get("event_count") or 0
        app = (macro.get("app_context") or "").strip()
        app_ctx = f", recorded in {app}" if app else ""
        # Concrete drift check: compare the recorded app's window geometry now vs
        # at record time. If it moved/resized meaningfully, say so specifically
        # (on top of the general absolute-coordinate caveat below).
        drift_note = ""
        rec_wb_raw = macro.get("window_bounds")
        if rec_wb_raw and app:
            try:
                rb = json.loads(rec_wb_raw)
                cur = _window_bounds(app)
                if rb and cur:
                    moved = max(abs(cur["x"] - rb["x"]), abs(cur["y"] - rb["y"]))
                    resized = max(abs(cur["w"] - rb["w"]), abs(cur["h"] - rb["h"]))
                    if moved > 20 or resized > 20:
                        drift_note = (
                            f" ⚠️ Note: {app}'s window has moved/resized since "
                            f"recording (was {rb['w']}×{rb['h']} at "
                            f"{rb['x']},{rb['y']}; now {cur['w']}×{cur['h']} at "
                            f"{cur['x']},{cur['y']}), so the recorded coordinates "
                            f"will likely be off.")
            except Exception:
                pass
        # FIDES precondition: a macro's payload is opaque at this call site (the
        # args are just its NAME), so a turn that consumed untrusted content must
        # not be able to stage one. Checked BEFORE staging — a held replay must
        # not occupy the single-slot macro_replay approval kind, or an injection
        # could block the operator's own legitimate replay.
        gate = fides_check("macro_replay", turn, approved=False,
                           args_text=name)
        if not gate.allowed:
            return f"I'm holding that macro — {gate.reason}"
        if assistant is not None and hasattr(assistant, "_stage_pending_action"):
            armed = assistant._stage_pending_action({"kind": "macro_replay", "name": name})
            if not armed:
                return ("You've already got a macro waiting to run — say 'go ahead' "
                        "to confirm it or 'cancel' first.")
            return (
                f"Ready to replay '{name}' — {n} recorded action{'s' if n != 1 else ''}"
                f"{app_ctx}. Heads up: it replays absolute screen coordinates, so it "
                f"can misfire if windows have moved or the resolution changed since "
                f"recording.{drift_note} Say 'go ahead' to run it, or 'cancel'."
            )
        # No assistant/gate available (e.g. the __main__ self-test): do NOT
        # auto-replay — there is no confirmation path without the gate.
        return (f"I found '{name}' ({n} actions) but the confirm gate isn't "
                f"available here, so I didn't replay it.")

    if any(p in lower for p in ["what macros", "list macros", "list my macros",
                                "show my macros", "which macros", "do i have any macros"]):
        macros = recorder.list_macros()
        if not macros:
            return "You don't have any macros saved yet. Say 'start recording' to make one."
        lines = [f"You have {len(macros)} macro(s):"]
        for mac in macros[:10]:
            lines.append(f"'{mac['name']}' — {mac['event_count']} actions, "
                         f"{mac['duration']}s, run {mac['run_count']}x")
        return "\n".join(lines)

    m = re.search(r"\bdelete\s+(?:my\s+|the\s+)?(.+?)\s+macro\b", lower)
    if m:
        return recorder.delete_macro(m.group(1).strip())

    return None
