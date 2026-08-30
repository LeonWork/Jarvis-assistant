"""
JARVIS SCREEN WATCHER
Ambient screen awareness: polls active app, window title, browser URL,
clipboard, and periodically runs vision analysis. Injects context into
every Claude call so Jarvis knows what Leon is working on without being told.
"""

import re
import subprocess
import threading
import time
from pathlib import Path


CODING_APPS       = {"cursor", "visual studio code", "xcode", "terminal", "iterm2"}
BROWSER_APPS      = {"safari", "google chrome", "firefox", "arc"}
COMMUNICATION_APPS = {"messages", "slack", "discord", "mail"}
MEDIA_APPS        = {"spotify", "youtube", "vlc", "quicktime player"}


def get_active_app() -> str:
    script = 'tell application "System Events" to name of first application process whose frontmost is true'
    try:
        r = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=2,
        )
        return r.stdout.strip()
    except Exception:
        return ""


def get_window_title(app_name: str) -> str:
    script = f'''
tell application "System Events"
    tell process "{app_name}"
        name of front window
    end tell
end tell
'''
    try:
        r = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=2,
        )
        return r.stdout.strip()
    except Exception:
        return ""


def get_browser_url() -> str:
    for script in [
        'tell application "Google Chrome" to URL of active tab of front window',
        'tell application "Safari" to URL of front document',
    ]:
        try:
            r = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=2,
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except Exception:
            pass
    return ""


class ScreenWatcher:
    def __init__(self, mac_controller=None, voice_ui_emit=None):
        self.mac_controller = mac_controller
        self.voice_ui_emit  = voice_ui_emit
        self.speaker = None  # set by VoiceAssistant after init
        self.accessibility = None  # set by VoiceAssistant — AX tree introspection
        self._context: dict = {}
        self._context_lock  = threading.Lock()
        self._running       = False
        self._last_vision_t = 0.0
        self._last_clipboard = ""
        self._app_dwell: dict[str, float] = {}
        self._notified_triggers: set[str] = set()
        self._last_editor_update = 0.0
        self._last_terminal_update = 0.0
        self._last_terminal_frontmost = 0.0
        self.VISION_COOLDOWN   = 120
        self.DWELL_ALERT_SECONDS = 300

    def start(self):
        self._running = True
        t = threading.Thread(target=self._watch_loop, daemon=True)
        t.start()

    def stop(self):
        self._running = False

    def get_context(self) -> dict:
        with self._context_lock:
            return dict(self._context)

    def get_context_string(self) -> str:
        try:
            with self._context_lock:
                ctx = dict(self._context)
            if not ctx:
                return ""
            parts = []

            editor_file = ctx.get("editor_file", "")
            editor_lang = ctx.get("editor_lang", "")
            if editor_file:
                fname = Path(editor_file).name if ("/" in editor_file or "\\" in editor_file) else editor_file
                lang_name = editor_lang.lstrip(".") if editor_lang else "file"
                parts.append(f"Editing: {fname} ({lang_name})")
                sel = ctx.get("editor_selection", "")
                if sel and sel.strip():
                    parts.append(f"Selected: {sel.strip()[:50]}")

            term_cmd = ctx.get("terminal_last_cmd", "")
            term_error = ctx.get("terminal_had_error", False)
            if term_error and term_cmd:
                parts.append("Terminal error in last command")
                parts.append(f"Last cmd: {term_cmd[:60]} (failed)")
            elif term_cmd:
                parts.append(f"Last cmd: {term_cmd[:60]}")

            if ctx.get("app"):
                parts.append(f"Active app: {ctx['app']}")
            if ctx.get("title") and not editor_file:
                parts.append(f"Window: {ctx['title']}")
            if ctx.get("url"):
                parts.append(ctx["url"][:60])
            now = time.time()
            clip = ctx.get("clipboard_preview", "")
            clip_t = ctx.get("clipboard_changed_at", 0)
            if clip and now - clip_t < 120:
                parts.append(f"Clipboard: {clip[:60]!r}")
            result = " | ".join(parts)
            return result[:200]
        except Exception:
            return ""

    def _watch_loop(self):
        while self._running:
            try:
                self._update_fast_context()
                self._check_clipboard()
                self._check_context_drops()
                self._check_dwell_triggers()
                self._proactive_check()

                now = time.time()
                with self._context_lock:
                    app_lower = self._context.get("app", "").lower()

                # Editor context: every 15s, only when an editor is frontmost
                if not hasattr(self, '_last_editor_check'):
                    self._last_editor_check = 0.0
                if now - self._last_editor_check >= 15:
                    self._last_editor_check = now
                    if any(e in app_lower for e in ["cursor", "code"]):
                        self._update_editor_context()

                # Terminal context: every 10s while terminal was frontmost in last 30s
                if app_lower in ("terminal", "iterm2"):
                    self._last_terminal_frontmost = now
                if now - self._last_terminal_frontmost <= 30 and now - self._last_terminal_update >= 10:
                    self._update_terminal_context()
                    self._last_terminal_update = now

                # Vision is now owned by core/ambient_context.py (debounced +
                # globally rate-limited to ≤1 call/60s). Disabled here to avoid a
                # second, uncoordinated Vision pathway. Set vision_enabled=True to
                # restore the legacy behavior.
                if getattr(self, "vision_enabled", False) and now - self._last_vision_t > self.VISION_COOLDOWN:
                    self._update_vision_context()
            except Exception as e:
                print(f"[ScreenWatcher] Error: {e}")
            time.sleep(5)

    def _update_fast_context(self):
        app = get_active_app()
        if not app:
            return

        title = get_window_title(app)

        app_lower = app.lower()
        url = ""
        if app_lower in BROWSER_APPS:
            url = get_browser_url()

        app_type = (
            "coding"        if app_lower in CODING_APPS else
            "browser"       if app_lower in BROWSER_APPS else
            "communication" if app_lower in COMMUNICATION_APPS else
            "media"         if app_lower in MEDIA_APPS else
            "other"
        )

        with self._context_lock:
            self._context["app"]        = app
            self._context["title"]      = title
            self._context["url"]        = url or None
            self._context["app_type"]   = app_type
            self._context["updated_at"] = time.time()

    def _check_clipboard(self):
        try:
            r = subprocess.run(
                ["pbpaste"], capture_output=True, text=True, timeout=2,
            )
            content = r.stdout
            if content != self._last_clipboard and len(content) > 3:
                preview = content[:200]
                with self._context_lock:
                    self._context["clipboard_preview"]    = preview
                    self._context["clipboard_changed_at"] = time.time()
                self._last_clipboard = content
                print(f"[ScreenWatcher] Clipboard updated: {content[:40]!r}")

            # Expire stale clipboard preview
            with self._context_lock:
                changed_at = self._context.get("clipboard_changed_at", 0)
                if changed_at and time.time() - changed_at > 120:
                    self._context.pop("clipboard_preview", None)
        except Exception:
            pass

    def _check_context_drops(self):
        """Drain the Mac Bridge's context-drop queue (Item 21).

        Hosted here rather than in a third polling loop: this loop already owns
        the desktop-input surface (clipboard, AX selection, frontmost app) and at
        5s is the faster of the two existing pollers — AmbientContextEngine runs
        at 15s, too slow for a gesture the user expects to be acknowledged.
        """
        try:
            from core import context_drops
        except Exception:
            return
        # First pass also adopts anything a previous process staged but never
        # consumed (a restart between the drop and the next turn).
        if not getattr(self, "_drops_recovered", False):
            self._drops_recovered = True
            try:
                recovered = context_drops.recover()
                if recovered:
                    print(f"[ScreenWatcher] recovered {recovered} staged context drop(s)")
            except Exception:
                pass
        try:
            staged = context_drops.drain()
        except Exception as e:
            print(f"[ScreenWatcher] context drop drain failed: {e}")
            return
        if not staged:
            return
        # Acknowledge immediately. The drop itself is not consumed until the next
        # conversational turn, so without this the user has no signal the gesture
        # landed at all.
        for drop in context_drops.peek()[-staged:]:
            phrase = context_drops.describe(drop)
            print(f"[ScreenWatcher] Context drop staged: {phrase}")
            if self.voice_ui_emit:
                try:
                    self.voice_ui_emit("jarvis", f"Got it — {phrase}. I'll use it on your next message.")
                except Exception:
                    pass

    def _check_dwell_triggers(self):
        with self._context_lock:
            app   = self._context.get("app", "")
            title = self._context.get("title", "")
            url   = self._context.get("url", "")

        key = f"{app}:{title}"
        if not key.strip(":"):
            return

        if key not in self._app_dwell:
            self._app_dwell[key] = time.time()
            # Clean old keys
            for old in list(self._app_dwell.keys()):
                if old != key:
                    del self._app_dwell[old]
                    self._notified_triggers.discard(f"dwell:{old}")
            return

        dwell_secs = time.time() - self._app_dwell[key]
        trigger_id = f"dwell:{key}"
        if trigger_id in self._notified_triggers:
            return

        if dwell_secs >= self.DWELL_ALERT_SECONDS and self.voice_ui_emit:
            if app.lower() in ["cursor", "visual studio code", "safari", "google chrome"]:
                if url:
                    msg = f"You've been on {url[:60]} for {int(dwell_secs/60)} minutes. Want me to summarize it?"
                else:
                    msg = f"You've been in {title} for {int(dwell_secs/60)} minutes. Want help with anything?"
                self._notified_triggers.add(trigger_id)
                self.voice_ui_emit("jarvis", msg)
                print(f"[ScreenWatcher] Dwell alert: {msg}")
                if self.speaker and not self.speaker.is_speaking:
                    try:
                        gen_id = self.speaker.reset()
                        threading.Thread(
                            target=lambda: self.speaker.speak(msg, gen_id=gen_id),
                            daemon=True,
                        ).start()
                    except Exception as e:
                        print(f"[ScreenWatcher] TTS failed: {e}")

    def _update_editor_context(self):
        with self._context_lock:
            app = self._context.get("app", "")
        print(f"[ScreenWatcher] _update_editor_context() called — frontmost: {app}")

        script = (
            'tell application "System Events"\n'
            '    set frontApp to name of first application process whose frontmost is true\n'
            'end tell\n'
            'if frontApp is "Cursor" then\n'
            '    tell application "Cursor"\n'
            '        set docPath to path of front document\n'
            '        return docPath\n'
            '    end tell\n'
            'else if frontApp is "Code" then\n'
            '    tell application "Code"\n'
            '        set docPath to path of front document\n'
            '        return docPath\n'
            '    end tell\n'
            'end if\n'
            'return ""'
        )
        file_path = ""
        try:
            r = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=3,
            )
            print(f"[ScreenWatcher] AppleScript result: {r.stdout.strip()!r}")
            file_path = r.stdout.strip()
        except Exception:
            pass

        if not file_path:
            with self._context_lock:
                title = self._context.get("title", "")
            m = re.search(r'([^/\\]+\.\w+)\s*[–—-]', title)
            if m:
                file_path = m.group(1)

        # Accessibility fallback: when AppleScript gave us nothing, the AX tree can
        # still surface the open file from the editor's window title (works for
        # Electron editors that AppleScript can't reach).
        ax = self.accessibility
        editor_app = "Cursor" if "cursor" in app.lower() else "Code"
        if not file_path and ax is not None and getattr(ax, "available", False):
            try:
                file_path = ax.get_open_file(editor_app) or ""
            except Exception:
                pass

        if not file_path:
            print(f"[ScreenWatcher] _update_editor_context() — no file found, skipping")
            return

        content = ""
        try:
            p = Path(file_path)
            if p.exists() and p.is_file():
                lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
                content = "\n".join(lines[:150])
        except Exception:
            pass

        # Pull the live editor buffer + a UI summary straight from the AX tree.
        # This catches unsaved edits (file-on-disk is stale) and the editor's own
        # error/diagnostic surface, injected into every Claude call via context.
        editor_ax = ""
        ax_selection = ""
        if ax is not None and getattr(ax, "available", False):
            try:
                if not content:
                    content = (ax.get_editor_content(editor_app) or "")[:6000]
                ax_selection = ax.get_selected_text(editor_app) or ""
                editor_ax = ax.describe_ui(editor_app, max_items=20) or ""
            except Exception as e:
                print(f"[ScreenWatcher] AX editor read failed: {e}")

        ext = Path(file_path).suffix.lower()
        with self._context_lock:
            self._context["editor_file"]      = file_path
            self._context["editor_content"]   = content
            self._context["editor_lang"]      = ext
            self._context["editor_ax"]        = editor_ax
            self._context["editor_selection"] = ax_selection
        print(f"[ScreenWatcher] editor_file set to: {self._context.get('editor_file')!r}")
        print(f"[ScreenWatcher] Editor: {file_path!r} ({ext}) ax_summary={bool(editor_ax)}")

    def _update_terminal_context(self):
        output = ""
        for _app, script in [
            ("Terminal",
             'tell application "Terminal"\n'
             '    set lastLine to contents of last tab of front window\n'
             '    return lastLine\n'
             'end tell'),
            ("iTerm2",
             'tell application "iTerm2"\n'
             '    tell current session of current window\n'
             '        set lastLines to contents\n'
             '        return lastLines\n'
             '    end tell\n'
             'end tell'),
        ]:
            try:
                r = subprocess.run(
                    ["osascript", "-e", script],
                    capture_output=True, text=True, timeout=3,
                )
                if r.returncode == 0 and r.stdout.strip():
                    output = r.stdout.strip()
                    break
            except Exception:
                continue

        if not output:
            return

        lines = output.splitlines()
        last_cmd = ""
        cmd_idx = -1
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("$ ") or stripped.startswith("% "):
                last_cmd = stripped[2:].strip()
                cmd_idx = i

        had_error = False
        output_preview = ""
        if cmd_idx >= 0:
            after_lines = lines[cmd_idx + 1:cmd_idx + 21]
            error_kw = ("error", "Error", "Traceback", "FAILED",
                        "command not found", "No such file")
            had_error = any(any(kw in ln for kw in error_kw) for ln in after_lines)
            output_preview = "\n".join(after_lines)[:500]

        with self._context_lock:
            self._context["terminal_last_cmd"]  = last_cmd
            self._context["terminal_output"]    = output_preview
            self._context["terminal_had_error"] = had_error
        print(f"[ScreenWatcher] Terminal: cmd={last_cmd!r} error={had_error}")

    def _update_vision_context(self):
        if not self.mac_controller:
            return
        try:
            result = self.mac_controller.see_screen(
                "In one sentence: what is the main content or task visible on screen? "
                "Be specific about file names, URLs, or text content if visible."
            )
            with self._context_lock:
                self._context["vision_summary"]    = result
                self._context["vision_updated_at"] = time.time()
            self._last_vision_t = time.time()
            print(f"[ScreenWatcher] Vision: {result[:80]!r}")
        except Exception as e:
            print(f"[ScreenWatcher] Vision error: {e}")

    # ── Proactive background agent ────────────────────────────
    # When enabled, the watcher actively offers to help when it detects:
    #   • Terminal errors not yet acknowledged by the user
    #   • A loading spinner / error dialog visible on screen for >30s
    # The agent does NOT act autonomously — it notifies via the broadcast
    # callback and waits for confirmation.

    def enable_proactive_agent(self, broadcast_fn, va_instance=None):
        """
        Activate the proactive background agent.
        broadcast_fn(msg: str) — called to surface suggestions to the user.
        va_instance — optional VoiceAssistant so the agent can self-heal.
        """
        self._proactive_broadcast = broadcast_fn
        self._proactive_va = va_instance
        self._proactive_error_notified: set = set()  # notified terminal errors
        self._proactive_stuck_since: float | None = None
        self._proactive_enabled = True
        print("[ScreenWatcher] Proactive background agent enabled")

    def _proactive_check(self):
        """Called from the fast polling loop. Detects stuck/error states."""
        if not getattr(self, "_proactive_enabled", False):
            return
        broadcast = getattr(self, "_proactive_broadcast", None)
        if broadcast is None:
            return

        with self._context_lock:
            ctx = dict(self._context)

        # 1. Terminal error not yet acknowledged
        if ctx.get("terminal_had_error") and ctx.get("terminal_last_cmd"):
            cmd_key = ctx["terminal_last_cmd"]
            if cmd_key not in self._proactive_error_notified:
                self._proactive_error_notified.add(cmd_key)
                msg = (
                    f"I noticed a terminal error after running `{cmd_key}`. "
                    f"Want me to diagnose and fix it?"
                )
                try:
                    broadcast(msg)
                except Exception:
                    pass

        # 2. Spinner / error dialog — detect via window title containing "Loading" or error-like text.
        # The fast-context loop stores the front-window title under "title" (see
        # _update_fast_context); this read used the never-set key "window_title",
        # so this whole stuck-window branch silently never fired.
        title = ctx.get("title", "")
        if any(kw in title.lower() for kw in ("loading", "error", "not responding", "wait")):
            now = time.time()
            if self._proactive_stuck_since is None:
                self._proactive_stuck_since = now
            elif now - self._proactive_stuck_since > 30:
                self._proactive_stuck_since = None  # reset after alerting
                try:
                    broadcast(
                        f"It looks like '{title}' has been stuck for a while. "
                        "Want me to investigate or take action?"
                    )
                except Exception:
                    pass
        else:
            self._proactive_stuck_since = None
