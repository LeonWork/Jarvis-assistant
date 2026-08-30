"""
JARVIS ACCESSIBILITY CONTROL
Full Mac app control via the macOS Accessibility API (AXUIElement), driven from
Jarvis's synchronous voice/web handlers.

Why this exists
---------------
AppleScript only works for apps that ship a scripting dictionary. Electron apps
(Cursor, VS Code, Notion, Arc, Discord, Slack) and many native apps expose
nothing — but they DO expose an Accessibility tree, the same one VoiceOver reads.
This module walks that tree to read and click anything on screen, app by app,
without AppleScript and without guessing pixel coordinates.

Design notes
------------
- PyObjC's ApplicationServices gives us the raw AXUIElement C API. Every call
  returns an (error, value) tuple — we always check error == kAXErrorSuccess and
  return None on anything else, so a sandboxed/uncooperative app degrades to
  "nothing found" instead of crashing Jarvis.
- All AX calls go through a single threading.Lock(): the AX API is not guaranteed
  thread-safe and Jarvis calls these methods from the voice thread AND the
  FastAPI websocket executor. The public methods are therefore plain blocking
  calls, safe from any thread.
- Vision fallback: when the AX tree is empty (fully sandboxed app) or doesn't
  contain the target, perform_action() hands off to the unified screen driver
  (the GPT-first Computer Use loop, tools/computer_use_control.py, falling back
  to the legacy tools/vision_control.py) — the SAME instance the ui_action
  router falls back to when injected — which screenshots and clicks step by step.
- Keyboard injection (typing into editors, command palettes) uses System Events
  `keystroke`, the same mechanism the rest of Jarvis uses — reliable even where
  AXValue is read-only (most code editors won't let you set the whole buffer).

Requires: macOS Accessibility permission for the host process (granted) and
`pyobjc-framework-ApplicationServices`. If the framework isn't importable the
module still loads; every command returns a friendly hint instead of crashing.
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from core.api_client import call_model
from config.config import MODEL_SIMPLE
from memory.memory import log_task
# Same destructive/blocked-context predicates the vision loops enforce — the AX
# click path must gate identically (single source of truth, never forked).
from tools.mac_control_safety import is_destructive, safety_block
# Two-layer trust check: framework-importable is NOT the same as AX-actually-works
# (macOS can report AXIsProcessTrusted()==True with a stale cache after an update).
from tools.ax_trust import AXTrust

# ── AX framework import (graceful if missing) ────────────────────
try:
    from ApplicationServices import (
        AXUIElementCreateApplication,
        AXUIElementCreateSystemWide,
        AXUIElementCopyAttributeValue,
        AXUIElementCopyAttributeNames,
        AXUIElementSetAttributeValue,
        AXUIElementPerformAction,
        AXUIElementCopyActionNames,
        AXValueGetValue,
        AXValueGetType,
        kAXErrorSuccess,
        kAXValueCGPointType,
        kAXValueCGSizeType,
    )
    from AppKit import NSWorkspace, NSApplicationActivateIgnoringOtherApps
    _AX = True
except Exception:
    _AX = False

# Attribute / action name constants (string literals — no import surprises).
_ROLE = "AXRole"
_TITLE = "AXTitle"
_VALUE = "AXValue"
_DESC = "AXDescription"
_CHILDREN = "AXChildren"
_WINDOWS = "AXWindows"
_POSITION = "AXPosition"
_SIZE = "AXSize"
_SELECTED_TEXT = "AXSelectedText"
_MENU_BAR = "AXMenuBar"
_FOCUSED = "AXFocusedUIElement"
_MAIN_WINDOW = "AXMainWindow"
_FOCUSED_WINDOW = "AXFocusedWindow"
_PLACEHOLDER = "AXPlaceholderValue"
_ENABLED = "AXEnabled"
_IDENTIFIER = "AXIdentifier"

# Roles whose displayed text lives in AXValue rather than AXTitle.
_TEXT_VALUE_ROLES = {"AXStaticText", "AXTextField", "AXTextArea", "AXTextView"}

# Interactivity is decided by the AX ACTIONS an element actually exposes, not by a
# fixed role whitelist (which silently missed actionable controls outside it). An
# element is interactive if it exposes one of these actions AND is enabled…
_INTERACTIVE_ACTIONS = {"AXPress", "AXShowMenu", "AXConfirm", "AXPick",
                        "AXOpen", "AXIncrement", "AXDecrement"}
# …or is a text-entry field (typing is not modelled as an AX action, so these are
# interactive by role — but still subject to the AXEnabled check).
_TEXT_ENTRY_ROLES = {"AXTextField", "AXTextArea", "AXComboBox"}

# How far to walk the tree by default, and a hard node cap so a huge Electron
# tree can never hang the voice thread.
_MAX_NODES = 4000


class AccessibilityControl:
    def __init__(self, vision=None):
        self._lock = threading.Lock()
        # Optional UI hook — set by the voice assistant/server to mirror activity.
        self.progress_callback = None
        # The screen driver perform_action's deep-fallback hands off to when the AX
        # tree is empty or the target isn't in it. Injected so this is the SAME
        # unified driver instance the ui_action router falls back to (consistent
        # resume/cancel state), instead of a second, legacy VisionControl. Falls
        # back to lazy construction (still the unified driver) when none is passed.
        self._vision = vision
        # Set when a destructive AX action is gated pending confirmation; resume()
        # runs it, cancel() drops it. Mirrors VisionControl's _pending mechanism.
        self._pending: dict | None = None
        # Trust/resilience layer. Its message_sink reads self._emit lazily so it
        # picks up progress_callback whenever it is later attached.
        self._trust = AXTrust(message_sink=lambda m: self._emit(m)) if _AX else None

    @property
    def available(self) -> bool:
        """True only when the framework is present AND AX actually works.

        Backed by the two-layer trust check, so a stale post-update TCC cache
        degrades to False and every targeting call transparently routes to the
        vision fallback (which already keys off `available`) — no per-call-site
        change needed.
        """
        if not _AX or self._trust is None:
            return False
        return self._trust.is_usable()

    @property
    def is_stale(self) -> bool:
        """True only for the stale-TCC-cache failure mode: the trust flag reads
        True but the real AX probe is refused (kAXErrorAPIDisabled/CannotComplete),
        so the in-process path degraded stickily. This is DISTINCT from genuinely
        untrusted (permission never granted) — `available` is False for both, but
        only the stale case warrants trying the independently-signed Mac Bridge
        (its own TCC grant can survive the stale in-process cache). `AXTrust`
        sets `degraded` sticky ONLY on the stale ladder; untrusted leaves it False.
        """
        if not _AX or self._trust is None:
            return False
        return bool(getattr(self._trust, "degraded", False))

    # ── infra ────────────────────────────────────────────────────

    @property
    def _hint(self) -> str:
        return (
            "Accessibility control needs the pyobjc ApplicationServices framework "
            "and macOS Accessibility permission. Run: pip install "
            "pyobjc-framework-ApplicationServices, then grant me Accessibility in "
            "System Settings → Privacy & Security."
        )

    def _emit(self, msg: str):
        if self.progress_callback:
            try:
                self.progress_callback(msg)
            except Exception:
                pass

    # ── raw AX helpers (all under the lock) ──────────────────────

    def _attr(self, element, name: str):
        """Read a single AX attribute. Returns the value or None."""
        if element is None:
            return None
        try:
            err, value = AXUIElementCopyAttributeValue(element, name, None)
            if err == kAXErrorSuccess:
                return value
        except Exception:
            pass
        return None

    def _attr_names(self, element) -> list:
        try:
            err, names = AXUIElementCopyAttributeNames(element, None)
            if err == kAXErrorSuccess and names:
                return list(names)
        except Exception:
            pass
        return []

    def _set_attr(self, element, name: str, value) -> bool:
        try:
            err = AXUIElementSetAttributeValue(element, name, value)
            return err == kAXErrorSuccess
        except Exception:
            return False

    def _action_names(self, element) -> list:
        try:
            err, names = AXUIElementCopyActionNames(element, None)
            if err == kAXErrorSuccess and names:
                return list(names)
        except Exception:
            pass
        return []

    def _perform(self, element, action: str) -> bool:
        try:
            err = AXUIElementPerformAction(element, action)
            return err == kAXErrorSuccess
        except Exception:
            return False

    @staticmethod
    def _unwrap_point(axvalue):
        """Turn an AXValue position/size into a plain (a, b) tuple, else None."""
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

    def _role(self, element) -> str:
        return self._attr(element, _ROLE) or ""

    def _children(self, element) -> list:
        kids = self._attr(element, _CHILDREN)
        return list(kids) if kids else []

    # ── 1. app introspection ─────────────────────────────────────

    @staticmethod
    def _match_running_app(name: str):
        """Name → NSRunningApplication from the workspace's CACHED list.

        Case-insensitive, substring either way so 'cursor'→'Cursor', 'vs code'→
        'Code' near-misses still resolve. May be stale — see _running_app."""
        if not _AX:
            return None
        target = (name or "").lower().strip()
        # Common aliases people say out loud.
        aliases = {
            "vs code": "code", "vscode": "code", "visual studio code": "code",
            "chrome": "google chrome", "messages": "messages",
        }
        target = aliases.get(target, target)
        apps = NSWorkspace.sharedWorkspace().runningApplications()
        # Exact match first, then substring.
        for app in apps:
            ln = (app.localizedName() or "").lower()
            if ln == target:
                return app
        for app in apps:
            ln = (app.localizedName() or "").lower()
            if target and (target in ln or ln in target):
                return app
        return None

    @staticmethod
    def _spin_runloop(seconds: float = 0.05):
        """Let the workspace process its pending app-launch notifications.

        NSWorkspace.runningApplications() is a snapshot that only refreshes when
        the runloop turns. Jarvis's server and voice threads never turn one, so
        without this an app launched after the process started is invisible
        indefinitely (measured: absent before the spin, present after)."""
        try:
            from CoreFoundation import CFRunLoopRunInMode, kCFRunLoopDefaultMode
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, seconds, False)
        except Exception as e:
            print(f"[DBG AX] runloop spin failed: {e}")

    @classmethod
    def _running_app(cls, name: str):
        """Find a LIVE NSRunningApplication whose name matches `name`.

        NSWorkspace.runningApplications() is cached and goes stale in a
        long-lived process, in two distinct ways that need two distinct fixes
        (both reproduced live — see docs/ax-replay-resolver-findings.md §1c):

        1. **Quit + relaunch**: the list keeps serving the DEAD pid. Every
           AXUIElementCreateApplication built from it silently resolves nothing,
           so find_by_label / find_all_elements / list_windows return None/0 with
           no error. `isTerminated()` does NOT catch this — the stale entry
           cheerfully reports False — so the entry is re-resolved through
           NSRunningApplication.runningApplicationsWithBundleIdentifier_, a
           separate API surface that answers live. Costs nothing measurable.
        2. **Launched after we started**: the app is missing from the list
           ENTIRELY, so there is no bundle id to re-resolve with. Only a runloop
           spin surfaces it, so that is paid lazily — on the miss path only.
        """
        if not _AX:
            return None
        app = cls._match_running_app(name)
        if app is None:
            # Case 2: never seen. Pay the spin, then look again.
            cls._spin_runloop()
            app = cls._match_running_app(name)
            if app is None:
                return None
        app = cls._live_instance(app)
        if app is not None and cls._pid_alive(app.processIdentifier()):
            return app
        # Still pointing at a dead process. Both caches above can answer stale if
        # they are first queried in the moment between the old instance dying and
        # the new one registering — and that answer then sticks. The kernel is the
        # only authority here, so on a dead pid we spin and resolve once more.
        cls._spin_runloop()
        fresh = cls._match_running_app(name)
        return cls._live_instance(fresh) if fresh is not None else app

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """Is this pid a live process? Signal 0 checks existence without sending.

        Ground truth, deliberately: NSRunningApplication.isTerminated() was
        measured returning False for an entry whose process was long gone, so it
        cannot be used for this."""
        try:
            os.kill(int(pid), 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # exists, just not ours to signal
        except Exception:
            return True  # unknown → assume alive; callers degrade safely

    @staticmethod
    def _live_instance(app):
        """Re-resolve a possibly-stale NSRunningApplication to the live one.

        runningApplicationsWithBundleIdentifier_ is a different API surface from
        the workspace's cached list and answers live where that one does not.
        Returns `app` unchanged when it cannot be improved on (no bundle id, or
        an empty lookup) — a stale handle still beats none, and the caller
        re-checks liveness anyway."""
        try:
            bid = app.bundleIdentifier()
            if not bid:
                return app
            from AppKit import NSRunningApplication
            found = list(
                NSRunningApplication.runningApplicationsWithBundleIdentifier_(bid) or [])
            # isTerminated() is unreliable (see _pid_alive) — filter on the pid.
            live = [a for a in found
                    if AccessibilityControl._pid_alive(a.processIdentifier())]
            if not live:
                return app
            # Pin to the same process when it is genuinely still running, so
            # repeat lookups of a multi-instance app stay consistent.
            pid = app.processIdentifier()
            for a in live:
                if a.processIdentifier() == pid:
                    return a
            return live[0]
        except Exception as e:
            print(f"[DBG AX] live re-resolve failed for {app}: {e}")
            return app

    def get_app(self, name: str):
        """Return the AXUIElement for a running app by name, or None."""
        if not self.available:
            return None
        with self._lock:
            app = self._running_app(name)
            if app is None:
                return None
            try:
                return AXUIElementCreateApplication(app.processIdentifier())
            except Exception:
                return None

    def get_focused_app(self):
        """Return the AXUIElement for the frontmost app, or None."""
        if not self.available:
            return None
        with self._lock:
            try:
                front = NSWorkspace.sharedWorkspace().frontmostApplication()
                if front is None:
                    return None
                return AXUIElementCreateApplication(front.processIdentifier())
            except Exception:
                return None

    def _activate_app(self, name: str) -> bool:
        """Bring an app to the front (needed before keystroke injection)."""
        with self._lock:
            app = self._running_app(name)
            if app is None:
                return False
            try:
                app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
                return True
            except Exception:
                return False

    def list_windows(self, app) -> list[dict]:
        """All windows of an app element as [{title, position, size}]."""
        if isinstance(app, str):
            app = self.get_app(app)
        if app is None:
            return []
        with self._lock:
            wins = self._attr(app, _WINDOWS) or []
            out = []
            for w in wins:
                out.append({
                    "title": self._attr(w, _TITLE) or "",
                    "position": self._unwrap_point(self._attr(w, _POSITION)),
                    "size": self._unwrap_point(self._attr(w, _SIZE)),
                    "_element": w,
                })
            return out

    def get_window(self, app, title: str | None = None):
        """A specific window by (substring) title, else the main/front window."""
        if isinstance(app, str):
            app = self.get_app(app)
        if app is None:
            return None
        with self._lock:
            if title:
                wins = self._attr(app, _WINDOWS) or []
                tl = title.lower()
                for w in wins:
                    if tl in (self._attr(w, _TITLE) or "").lower():
                        return w
            main = self._attr(app, _MAIN_WINDOW) or self._attr(app, _FOCUSED_WINDOW)
            if main is not None:
                return main
            wins = self._attr(app, _WINDOWS) or []
            return wins[0] if wins else None

    def get_ui_tree(self, element, depth: int = 3) -> dict:
        """Dump the AX hierarchy from `element` as a nested dict
        (role, title, value, position, size, children)."""
        if isinstance(element, str):
            element = self.get_app(element)
        if element is None:
            return {}
        counter = [0]
        with self._lock:
            return self._tree(element, depth, counter)

    def _tree(self, element, depth: int, counter: list) -> dict:
        counter[0] += 1
        node = {
            "role": self._role(element),
            "title": self._attr(element, _TITLE) or "",
            "value": self._short(self._attr(element, _VALUE)),
            "desc": self._attr(element, _DESC) or "",
            "position": self._unwrap_point(self._attr(element, _POSITION)),
            "size": self._unwrap_point(self._attr(element, _SIZE)),
            "children": [],
        }
        if depth > 0 and counter[0] < _MAX_NODES:
            for child in self._children(element):
                if counter[0] >= _MAX_NODES:
                    break
                node["children"].append(self._tree(child, depth - 1, counter))
        return node

    @staticmethod
    def _short(value, limit: int = 200) -> str:
        if value is None:
            return ""
        s = str(value)
        return s[:limit]

    # ── 2. element finding ───────────────────────────────────────

    def _walk(self, element, predicate, results: list, counter: list,
              first_only: bool):
        """Depth-first walk collecting elements that satisfy predicate(el)."""
        if element is None or counter[0] >= _MAX_NODES:
            return
        counter[0] += 1
        try:
            if predicate(element):
                results.append(element)
                if first_only:
                    return
        except Exception:
            pass
        for child in self._children(element):
            if first_only and results:
                return
            self._walk(child, predicate, results, counter, first_only)

    def find_element(self, app, role: str | None = None,
                     title: str | None = None, value: str | None = None):
        """First element matching the given role/title/value (substring, ci)."""
        matches = self.find_all_elements(app, role=role, title=title,
                                         value=value, first_only=True)
        return matches[0] if matches else None

    def find_all_elements(self, app, role: str | None = None,
                          title: str | None = None, value: str | None = None,
                          first_only: bool = False) -> list:
        """All elements matching the given criteria."""
        if isinstance(app, str):
            app = self.get_app(app)
        if app is None:
            return []
        rl = role.lower() if role else None
        tl = title.lower() if title else None
        vl = value.lower() if value else None

        def pred(el):
            if rl and self._role(el).lower() != rl:
                return False
            if tl:
                t = (self._attr(el, _TITLE) or "")
                d = (self._attr(el, _DESC) or "")
                if tl not in t.lower() and tl not in d.lower():
                    return False
            if vl:
                v = str(self._attr(el, _VALUE) or "")
                if vl not in v.lower():
                    return False
            return True

        with self._lock:
            results, counter = [], [0]
            self._walk(app, pred, results, counter, first_only)
            return results

    def find_by_label(self, app, label: str):
        """Find an element by its displayed text OR its exact AXIdentifier.

        Displayed text (AXTitle / AXDescription / AXValue) matches on SUBSTRING,
        as it always has. AXIdentifier matches only on EXACT equality — that
        asymmetry is deliberate. Identifiers are frequently AppKit's
        auto-generated `_NS:<digits>` nib artifacts, so substring-matching them
        would let a short label like "41" collide with `_NS:41`, silently
        widening every existing caller's match set. Callers that have a real
        identifier in hand (the replay resolver) know it exactly; callers that
        have on-screen text keep the old behaviour untouched.
        """
        if isinstance(app, str):
            app = self.get_app(app)
        if app is None:
            return None
        ll = label.lower().strip()

        def pred(el):
            ident = (self._attr(el, _IDENTIFIER) or "")
            if ident and str(ident).lower().strip() == ll:
                return True
            role = self._role(el)
            title = (self._attr(el, _TITLE) or "")
            desc = (self._attr(el, _DESC) or "")
            val = str(self._attr(el, _VALUE) or "") if role in _TEXT_VALUE_ROLES else ""
            blob = " ".join([title, desc, val]).lower()
            return ll in blob and blob.strip() != ""

        with self._lock:
            results, counter = [], [0]
            self._walk(app, pred, results, counter, first_only=True)
            return results[0] if results else None

    # ── 2b. action-based interactivity ───────────────────────────

    @staticmethod
    def _interactive_from(actions, enabled, role: str) -> bool:
        """Pure interactivity rule (testable without a live AX element).

        Interactive iff it exposes a real interactive AX action OR is a text-entry
        role — and is not explicitly disabled. `enabled` is the raw AXEnabled read:
        None (attribute absent) is treated as enabled; only an explicit False/0
        excludes the control, so a present-but-disabled button is never offered."""
        if enabled is not None and not enabled:
            return False
        if set(actions or ()) & _INTERACTIVE_ACTIONS:
            return True
        return role in _TEXT_ENTRY_ROLES

    def _is_interactive(self, element) -> bool:
        """AX-backed wrapper around _interactive_from (must run under self._lock)."""
        return self._interactive_from(
            self._action_names(element),
            self._attr(element, _ENABLED),
            self._role(element),
        )

    def _interactive_elements(self, app_name: str, max_items: int = 40):
        """Walk the app and return (window_title, records) where each record is a
        stable {index, role, label, element} for an interactive control. The live
        element ref is captured here so callers can resolve the model's chosen
        INDEX straight back to it — no re-search by ambiguous label substring."""
        app = self.get_app(app_name)
        if app is None:
            return "", []
        win = self.get_window(app_name)
        records = []
        with self._lock:
            title = (self._attr(win, _TITLE) or "") if win is not None else ""
            results, counter = [], [0]
            self._walk(app, self._is_interactive, results, counter, first_only=False)
            seen = set()
            for el in results:
                role = self._role(el)
                label = (self._attr(el, _TITLE) or self._attr(el, _DESC)
                         or (str(self._attr(el, _VALUE) or "")
                             if role in _TEXT_VALUE_ROLES else "")
                         or (self._attr(el, _PLACEHOLDER) or ""
                             if role in _TEXT_ENTRY_ROLES else ""))
                label = (label or "").strip()[:60]
                if not label:
                    continue
                key = (role, label)
                if key in seen:
                    continue
                seen.add(key)
                records.append({"index": len(records), "role": role,
                                "label": label, "element": el})
                if len(records) >= max_items:
                    break
        return title, records

    # ── 3. actions ───────────────────────────────────────────────

    def click(self, element) -> bool:
        """AXPress (falls back to AXPick for list/menu rows)."""
        if element is None:
            return False
        with self._lock:
            actions = self._action_names(element)
            for act in ("AXPress", "AXPick", "AXConfirm", "AXOpen"):
                if act in actions and self._perform(element, act):
                    return True
            # No declared action — try AXPress blind.
            return self._perform(element, "AXPress")

    def double_click(self, element) -> bool:
        ok1 = self.click(element)
        time.sleep(0.08)
        ok2 = self.click(element)
        return ok1 or ok2

    def set_value(self, element, text: str) -> bool:
        if element is None:
            return False
        with self._lock:
            return self._set_attr(element, _VALUE, text)

    def get_value(self, element):
        if element is None:
            return None
        with self._lock:
            return self._attr(element, _VALUE)

    def element_frame(self, element) -> list | None:
        """An element's live [x, y, w, h] in global points, or None.

        The read-back primitive the replay resolver clicks against: re-finding an
        element is only half the job when the recorded gesture landed at an
        offset INSIDE it (a caret position in a text area), which no AX action
        can express."""
        if element is None:
            return None
        with self._lock:
            p = self._unwrap_point(self._attr(element, _POSITION))
            s = self._unwrap_point(self._attr(element, _SIZE))
        if not p or not s:
            return None
        return [p[0], p[1], s[0], s[1]]

    def element_identity(self, element) -> dict:
        """{role, title, identifier} for an element, for logging and role checks."""
        if element is None:
            return {}
        with self._lock:
            return {
                "role": self._role(element),
                "title": str(self._attr(element, _TITLE) or ""),
                "identifier": str(self._attr(element, _IDENTIFIER) or ""),
            }

    def get_text(self, element) -> str:
        """Best-effort displayed text: AXValue for text roles, else AXTitle/desc."""
        if element is None:
            return ""
        with self._lock:
            role = self._role(element)
            if role in _TEXT_VALUE_ROLES:
                v = self._attr(element, _VALUE)
                if v:
                    return str(v)
            return (self._attr(element, _TITLE)
                    or self._attr(element, _DESC)
                    or str(self._attr(element, _VALUE) or ""))

    def focus(self, element) -> bool:
        """Raise the element's window to the front."""
        if element is None:
            return False
        with self._lock:
            return self._perform(element, "AXRaise")

    def scroll(self, element, direction: str = "down", amount: int = 3) -> bool:
        """Scroll an element into view (AXScrollToVisible). `direction`/`amount`
        are accepted for API symmetry; AX has no fine wheel control, so we nudge
        the element into view which covers the common 'reveal this' case."""
        if element is None:
            return False
        with self._lock:
            return self._perform(element, "AXScrollToVisible")

    def select_menu(self, app, menu_name: str, item_name: str) -> bool:
        """Navigate AXMenuBar → menu → item and press it (e.g. File → Open)."""
        if isinstance(app, str):
            app = self.get_app(app)
        if app is None:
            return False
        with self._lock:
            bar = self._attr(app, _MENU_BAR)
            if bar is None:
                return False
            mn, it = menu_name.lower(), item_name.lower()
            # Top-level menu (File, Edit, …) → its AXMenu child → the item.
            for top in self._children(bar):
                if mn not in (self._attr(top, _TITLE) or "").lower():
                    continue
                # Opening the menu populates its children.
                self._perform(top, "AXPress")
                time.sleep(0.15)
                menus = self._children(top)
                stack = list(menus)
                while stack:
                    node = stack.pop()
                    if self._role(node) == "AXMenuItem":
                        if it in (self._attr(node, _TITLE) or "").lower():
                            ok = self._perform(node, "AXPress")
                            return ok
                    stack.extend(self._children(node))
            return False

    # ── 4. Cursor / VS Code specific ─────────────────────────────

    def get_open_file(self, app_name: str) -> str:
        """The focused editor's file from the front window title."""
        win = self.get_window(app_name)
        if win is None:
            return ""
        with self._lock:
            title = self._attr(win, _TITLE) or ""
        # Cursor/VS Code titles look like "file.py — folder — Cursor".
        import re
        m = re.match(r'\s*([^—\-–]+\.\w+)', title)
        if m:
            return m.group(1).strip()
        return title

    def _main_text_area(self, app):
        """The largest AXTextArea — in code editors that's the editor buffer."""
        areas = self.find_all_elements(app, role="AXTextArea")
        if not areas:
            return None
        best, best_area = None, -1.0
        with self._lock:
            for el in areas:
                size = self._unwrap_point(self._attr(el, _SIZE))
                area = (size[0] * size[1]) if size else 0.0
                if area > best_area:
                    best_area, best = area, el
        return best

    def get_editor_content(self, app_name: str) -> str:
        el = self._main_text_area(app_name)
        if el is None:
            return ""
        return str(self.get_value(el) or "")

    def get_selected_text(self, app_name: str) -> str:
        el = self._main_text_area(app_name)
        if el is None:
            el = self.get_focused_element(app_name)
        if el is None:
            return ""
        with self._lock:
            return str(self._attr(el, _SELECTED_TEXT) or "")

    def get_focused_element(self, app_name: str):
        app = self.get_app(app_name) if isinstance(app_name, str) else app_name
        if app is None:
            return None
        with self._lock:
            return self._attr(app, _FOCUSED)

    def get_terminal_output(self, app_name: str) -> str:
        """Read the integrated terminal: the AXTextArea that isn't the editor."""
        areas = self.find_all_elements(app_name, role="AXTextArea")
        if not areas:
            return ""
        main = self._main_text_area(app_name)
        # Prefer a text area that isn't the main editor and has content.
        for el in areas:
            if el is main:
                continue
            v = str(self.get_value(el) or "")
            if v.strip():
                return v
        # Fallback: any content we can get.
        return str(self.get_value(areas[0]) or "")

    def type_in_editor(self, app_name: str, text: str) -> bool:
        """Focus the editor and inject text. Tries AXValue first (rare on real
        editors), then falls back to System Events keystroke."""
        el = self._main_text_area(app_name)
        if el is not None and self.set_value(el, text):
            return True
        self._activate_app(app_name)
        time.sleep(0.25)
        return self._keystroke(text)

    def open_file_in_cursor(self, path: str, app_name: str = "Cursor") -> bool:
        """Use Cmd+O (File → Open) and type the path."""
        if not self._activate_app(app_name):
            return False
        time.sleep(0.3)
        self._key_combo("o", ["command"])
        time.sleep(0.6)
        # The open dialog supports "Go to Folder"-style path typing via Cmd+Shift+G.
        self._key_combo("g", ["command", "shift"])
        time.sleep(0.4)
        self._keystroke(path)
        time.sleep(0.3)
        self._key_combo("return", [])
        time.sleep(0.4)
        self._key_combo("return", [])
        return True

    def run_command_palette(self, app_name: str, command: str) -> bool:
        """Cmd+Shift+P → type the command → Enter."""
        if not self._activate_app(app_name):
            return False
        time.sleep(0.3)
        self._key_combo("p", ["command", "shift"])
        time.sleep(0.4)
        self._keystroke(command)
        time.sleep(0.5)
        self._key_combo("return", [])
        return True

    # ── keyboard injection via System Events ─────────────────────

    @staticmethod
    def _keystroke(text: str) -> bool:
        if not text:
            return True
        safe = text.replace("\\", "\\\\").replace('"', '\\"')
        script = f'tell application "System Events" to keystroke "{safe}"'
        try:
            r = subprocess.run(["osascript", "-e", script],
                               capture_output=True, text=True, timeout=20)
            return r.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _key_combo(key: str, modifiers: list[str]) -> bool:
        """key like 'p' or a special name ('return'/'tab'/'escape'/'space'/'delete');
        modifiers like ['command','shift']."""
        # Special keys are sent by their virtual key code (reliable in System Events).
        key_codes = {"return": 36, "enter": 36, "tab": 48, "space": 49,
                     "escape": 53, "esc": 53, "delete": 51}
        mod_map = {"command": "command down", "cmd": "command down",
                   "shift": "shift down", "option": "option down",
                   "alt": "option down", "control": "control down",
                   "ctrl": "control down"}
        mods = ", ".join(mod_map[m] for m in modifiers if m in mod_map)
        using = f" using {{{mods}}}" if mods else ""
        k = key.lower()
        if k in key_codes:
            cmd = f"key code {key_codes[k]}"
        else:
            safe = key.replace("\\", "\\\\").replace('"', '\\"')
            cmd = f'keystroke "{safe}"'
        script = f'tell application "System Events" to {cmd}{using}'
        try:
            r = subprocess.run(["osascript", "-e", script],
                               capture_output=True, text=True, timeout=20)
            return r.returncode == 0
        except Exception:
            return False

    # ── 5. high-level helpers ────────────────────────────────────

    def describe_ui(self, app_name: str, max_items: int = 40) -> str:
        """Human-readable summary of the named app's on-screen elements, suitable
        for injecting into Claude's context. Empty string if AX gave us nothing.
        Interactivity is now action-based (see _interactive_elements)."""
        title, records = self._interactive_elements(app_name, max_items)
        if not records and not title:
            return ""
        header = f"{app_name} — {title}".strip(" —")
        lines = [f"- {r['role'].replace('AX', '').lower()}: {r['label']}"
                 for r in records]
        body = "\n".join(lines) if lines else "(no labelled controls found)"
        return f"{header}\n{body}"

    def wait_for_element(self, app, role: str | None = None,
                         title: str | None = None, timeout: float = 10.0):
        """Poll until an element appears, or return None after `timeout`."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            el = self.find_element(app, role=role, title=title)
            if el is not None:
                return el
            time.sleep(0.4)
        return None

    def _ensure_vision(self):
        # Mirror the control agent's / voice assistant's driver selection so the
        # perform_action fallback and the ui_action router's fallback use the SAME
        # unified driver: prefer the GPT-first Computer Use loop, fall back to the
        # legacy coordinate-guessing VisionControl. Same do_task()/available
        # interface either way. (When a shared instance was injected, this is a
        # no-op — we keep that instance so resume/cancel state stays consistent.)
        if self._vision is None:
            try:
                from tools.computer_use_control import ComputerUseControl
                self._vision = ComputerUseControl()
            except Exception:
                try:
                    from tools.vision_control import VisionControl
                    self._vision = VisionControl()
                except Exception:
                    self._vision = None
        return self._vision

    def perform_action(self, app_name: str, instruction: str,
                       approved: bool = False) -> str:
        """Let Claude pick an AX action for a natural-language instruction against
        the named app. Falls back to vision_control when the AX tree is empty or
        Claude can't find a target.

        `approved=True` skips the destructive-action confirmation gate (the operator
        already confirmed this exact goal); otherwise a destructive resolved target
        or a blocked context pauses for confirmation, identically to the vision loops."""
        if not self.available:
            return self._hint
        self._emit(f"🪟 Reading {app_name}'s accessibility tree…")
        title, records = self._interactive_elements(app_name)

        if not records:
            # Sandboxed / opaque app (no interactive AX controls) → vision fallback.
            self._emit("AX tree empty — falling back to vision control.")
            vision = self._ensure_vision()
            if vision and vision.available:
                return vision.do_task(
                    f"In {app_name}: {instruction}",
                    progress_callback=self.progress_callback,
                )
            return (
                f"I can't read {app_name}'s accessibility tree and vision control "
                f"isn't available, so I can't act on it."
            )

        # Present the controls as a stable NUMBERED list so the model chooses a
        # target by index — resolved deterministically back to that exact element,
        # instead of a label substring that collides ("Reply" ⊂ "Reply All").
        import json
        header = f"{app_name} — {title}".strip(" —")
        listing = "\n".join(f"[{r['index']}] {r['role'].replace('AX', '').lower()}: "
                            f"{r['label']}" for r in records)
        prompt = f"""You are Jarvis controlling the macOS app "{app_name}" via the
Accessibility API. Here are its on-screen controls, each with an index:

{header}
{listing}

INSTRUCTION: {instruction}

Decide ONE action. Reply ONLY with JSON in this exact shape:
{{"action": "click|set_value|select_menu|none",
  "index": <the [number] of the target control from the list above, or -1>,
  "text": "<text to type, for set_value>",
  "menu": "<top menu name, for select_menu>",
  "item": "<menu item name, for select_menu>",
  "reason": "<short>"}}

Pick the index whose label best matches the instruction. Use "none" (index -1) if
nothing here matches. For select_menu, give menu/item names and index -1."""
        try:
            resp = call_model(
                messages=[{"role": "user", "content": prompt}],
                system="You output only valid JSON for macOS accessibility actions.",
                model=MODEL_SIMPLE,
                max_tokens=250,
            )
            text_out = next((b.text for b in resp.content if hasattr(b, "text")), "").strip()
            if "```" in text_out:
                text_out = text_out.split("```")[1].replace("json", "").strip()
            plan = json.loads(text_out)
        except Exception as e:
            print(f"[DBG AX] perform_action plan failed: {e}")
            return f"I couldn't work out how to do that in {app_name}."

        action = (plan.get("action") or "none").lower()
        text = plan.get("text", "")
        menu = plan.get("menu", "")
        item = plan.get("item", "")
        try:
            idx = int(plan.get("index", -1))
        except (TypeError, ValueError):
            idx = -1

        # Resolve the chosen index straight to its element + on-screen label.
        element, target = None, ""
        if action in ("click", "set_value") and 0 <= idx < len(records):
            element = records[idx]["element"]
            target = records[idx]["label"]

        if action == "none" or (action in ("click", "set_value") and element is None):
            # No usable AX target (no match, or an out-of-range index) → vision.
            vision = self._ensure_vision()
            if vision and vision.available:
                self._emit("No AX match — trying vision control.")
                return vision.do_task(
                    f"In {app_name}: {instruction}",
                    progress_callback=self.progress_callback,
                )
            return f"I couldn't find anything in {app_name} for: {instruction}."

        # Safety parity with the vision loops: gate off the RESOLVED label (the
        # actual on-screen text of the exact element, not the model's free text) or
        # a blocked context. A destructive match arms self._pending for resume().
        gate_label = f"{menu} {item}".strip() if action == "select_menu" else target
        gate = self._safety_gate(
            gate_label, instruction, approved,
            {"app": app_name, "action": action, "target": target,
             "text": text, "menu": menu, "item": item, "element": element},
        )
        if gate is not None:
            return gate

        return self._execute_plan(app_name, action, target, text, menu, item,
                                  element=element)

    def _safety_gate(self, label: str, instruction: str, approved: bool,
                     pending: dict, resolution_strategy: str | None = None
                     ) -> str | None:
        """None if this AX action may run; otherwise a refusal/confirmation string.
        Reuses tools/mac_control_safety (never forks it) so the AX path gates
        identically to the vision loops. A destructive match arms self._pending.

        `resolution_strategy` says HOW the target was identified, for callers
        that resolve a target rather than being handed one (the macro replay
        resolver). It defaults to None, which is the historical behaviour, so
        every existing caller is unaffected.

        The one strategy that changes the verdict is ``"coordinate"``: a target
        identified only as "whatever is currently at this point" is a materially
        different risk from a verified element, and — measured — the string
        predicates below cannot see that difference at all. A recorded step
        carries no instruction, and outside native apps no title either, so
        is_destructive() and safety_block() both receive "" and pass everything.
        Coordinate-resolved actions therefore require explicit approval instead
        of a label match, because there is no label to match on.
        """
        if approved:
            return None
        block = safety_block(instruction) or safety_block(label or "")
        if block:
            return block
        if resolution_strategy == "coordinate":
            self._pending = pending
            where = pending.get("app") or "that app"
            self._emit("⏸ Coordinate-only target — needs explicit approval")
            return (
                f"That step in {where} could only be located by screen position — "
                f"I couldn't verify what I'd actually be clicking. Approve it "
                f"explicitly if you want me to click there anyway."
            )
        if is_destructive(label or "") or is_destructive(instruction):
            self._pending = pending
            what = (label or instruction).strip()
            self._emit(f"⏸ Needs confirmation: {what}")
            return (f"That would '{what}' in {pending['app']}, which changes something. "
                    f"Say 'confirm' to let me do it, or 'cancel'.")
        return None

    def resume(self) -> str:
        """Run the action a prior perform_action gated for confirmation."""
        if not self._pending:
            return "Nothing is waiting for confirmation."
        p, self._pending = self._pending, None
        return self._execute_plan(p["app"], p["action"], p["target"],
                                  p["text"], p["menu"], p["item"],
                                  element=p.get("element"))

    def cancel(self) -> str:
        """Drop a gated pending AX action without running it."""
        self._pending = None
        return "Okay, I won't do that."

    def _execute_plan(self, app_name: str, action: str, target: str,
                      text: str, menu: str, item: str, element=None) -> str:
        if action == "select_menu":
            ok = self.select_menu(app_name, menu, item)
            log_task("accessibility", f"{app_name}: menu {menu}>{item}",
                     result="ok" if ok else "fail")
            return (f"Selected {menu} → {item} in {app_name}."
                    if ok else f"Couldn't open that menu item in {app_name}.")

        # Prefer the element resolved by index (perform_action / resume); only the
        # direct "click X" router shortcut still resolves by label here.
        el = element if element is not None else (
            self.find_by_label(app_name, target) if target else None)
        if el is None:
            vision = self._ensure_vision()
            if vision and vision.available:
                self._emit(f"'{target}' not in AX tree — trying vision.")
                return vision.do_task(
                    f"In {app_name}: click {target}",
                    progress_callback=self.progress_callback,
                )
            return f"I couldn't find '{target}' in {app_name}."

        if action == "set_value":
            ok = self.set_value(el, text)
            if not ok:
                # Read-only AXValue → focus + keystroke.
                self.focus(el)
                self.click(el)
                ok = self._keystroke(text)
            log_task("accessibility", f"{app_name}: set '{target}'", result="ok" if ok else "fail")
            self._emit(f"⌨ Set {target} in {app_name}")
            return f"Typed into {target} in {app_name}." if ok else f"Couldn't type into {target}."

        # default: click
        ok = self.click(el)
        log_task("accessibility", f"{app_name}: click '{target}'", result="ok" if ok else "fail")
        self._emit(f"🖱 Clicked {target} in {app_name}")
        return f"Clicked {target} in {app_name}." if ok else f"Couldn't click {target} in {app_name}."


# ── Voice/web command router ─────────────────────────────────────

def route_accessibility_command(command: str, ac: "AccessibilityControl",
                                progress_callback=None) -> str | None:
    """Map a natural-language accessibility command to an AccessibilityControl
    action. Returns None when the command isn't ours to handle."""
    if ac is None:
        return None
    if progress_callback:
        ac.progress_callback = progress_callback
    import re
    lower = command.lower().strip()

    if not ac.available:
        # Claim AX-shaped commands so the user gets the hint, not a confusing miss.
        if any(p in lower for p in ["in cursor", "in vs code", "in vscode",
                                    "the editor", "command palette", "terminal output"]):
            return ac._hint
        return None

    def _editor_app() -> str:
        """Pick the IDE to act on: an explicit 'in cursor/vs code', else Cursor.
        Deliberately only matches real editor names so phrases like 'in the
        terminal' / 'in the editor' don't get treated as an app name."""
        m = re.search(r"\bin (?:the )?(cursor|vs ?code|vscode|code)\b", lower)
        if m and "cursor" not in m.group(1):
            return "Code"
        return "Cursor"

    # ── what file is open / read the editor ──────────────────────
    if any(p in lower for p in ["what file is open", "what file am i editing",
                                "which file is open", "what file's open"]):
        app = _editor_app()
        f = ac.get_open_file(app)
        return f"You have {f} open in {app}." if f else f"I couldn't read the open file in {app}."

    if any(p in lower for p in ["read the editor", "get the editor content",
                                "what's in the editor", "whats in the editor",
                                "read the code"]):
        app = _editor_app()
        content = ac.get_editor_content(app)
        if not content:
            return f"I couldn't read the editor in {app}."
        return content[:2500]

    # ── selected text ────────────────────────────────────────────
    if any(p in lower for p in ["get selected text", "what's selected",
                                "whats selected", "read the selection",
                                "what did i select"]):
        app = _editor_app()
        sel = ac.get_selected_text(app)
        return f"Selected text: {sel}" if sel else "Nothing seems to be selected."

    # ── terminal output ──────────────────────────────────────────
    if any(p in lower for p in ["what's in the terminal", "whats in the terminal",
                                "read terminal output", "read the terminal",
                                "terminal output"]):
        app = _editor_app()
        out = ac.get_terminal_output(app)
        if not out:
            return f"I couldn't read the terminal in {app}."
        return out[-2000:]

    # ── run command palette in cursor ────────────────────────────
    m = re.search(r"\brun command (.+?) in (cursor|vs ?code|code)\b", lower)
    if m:
        cmd, app = m.group(1).strip(), m.group(2).strip()
        ok = ac.run_command_palette("Cursor" if "cursor" in app else "Code", cmd)
        return f"Ran '{cmd}' in {app}." if ok else f"Couldn't run the command palette in {app}."

    # ── open file in cursor ──────────────────────────────────────
    m = re.search(r"\bopen (.+?) in (cursor|vs ?code|code)\b", lower)
    if m:
        path = m.group(1).strip()
        app = "Cursor" if "cursor" in m.group(2) else "Code"
        # Use the original (case-preserving) command for the real path.
        om = re.search(r"\bopen (.+?) in (?:cursor|vs ?code|code)\b", command, re.IGNORECASE)
        real_path = om.group(1).strip() if om else path
        ok = ac.open_file_in_cursor(real_path, app)
        return f"Opening {real_path} in {app}." if ok else f"Couldn't open that file in {app}."

    # ── what's in [app] / read [app] ─────────────────────────────
    m = re.search(r"\b(?:what's in|whats in|what is in|read|describe)\s+(.+)$", lower)
    if m and any(p in lower for p in ["what's in", "whats in", "what is in",
                                      "read ", "describe "]):
        app = m.group(1).strip()
        app = re.sub(r"^(the )?", "", app).strip()
        desc = ac.describe_ui(app)
        if desc:
            log_task("accessibility", f"describe {app}", result="ok")
            return desc
        return f"I couldn't read {app}'s accessibility tree."

    # ── type [text] in [app] ─────────────────────────────────────
    m = re.search(r"\btype (.+?) in (?:the )?(.+)$", command, re.IGNORECASE)
    if m and lower.startswith("type "):
        text, app = m.group(1).strip().strip("'\""), m.group(2).strip()
        if app.lower() in ("editor", "the editor"):
            app = "Cursor"
        ok = ac.type_in_editor(app, text)
        return f"Typed that in {app}." if ok else f"Couldn't type in {app}."

    # ── open [menu] in [app] ─────────────────────────────────────
    m = re.search(r"\bopen (?:the )?(\w+) menu in (.+)$", lower)
    if m:
        menu, app = m.group(1).strip(), m.group(2).strip()
        # We don't know the item — let perform_action / vision figure it out.
        return ac.perform_action(app, f"open the {menu} menu")

    # ── click [thing] in [app] ───────────────────────────────────
    m = re.search(r"\bclick (?:on |the )?(.+?) in (?:the )?(.+)$", lower)
    if m:
        thing, app = m.group(1).strip(), m.group(2).strip()
        # Same destructive/blocked-context gate as perform_action — this direct
        # find_by_label→click shortcut must not bypass it.
        gate = ac._safety_gate(
            thing, command, False,
            {"app": app, "action": "click", "target": thing,
             "text": "", "menu": "", "item": ""},
        )
        if gate is not None:
            return gate
        el = ac.find_by_label(app, thing)
        if el is not None and ac.click(el):
            log_task("accessibility", f"{app}: click {thing}", result="ok")
            return f"Clicked {thing} in {app}."
        # Fall back to Claude-planned / vision action.
        return ac.perform_action(app, f"click {thing}")

    # ── generic: "do X in [app]" / "[instruction] in [app]" ──────
    m = re.search(r"\b(.+?) in (?:the )?([\w ]+?)(?: app)?$", lower)
    if m and any(p in lower for p in ["in cursor", "in vs code", "in vscode",
                                      "in notion", "in slack", "in discord",
                                      "in arc", "in the app"]):
        instruction, app = m.group(1).strip(), m.group(2).strip()
        return ac.perform_action(app, instruction)

    return None
