"""
JARVIS MAC CONTROL — Phase 4
Full Mac control with screen vision.
Jarvis can see your screen, click, type, and automate anything.
"""

import os
import sys
import subprocess
import base64
import tempfile
import json
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from core.api_client import call_model
from config.config import MODEL_SIMPLE
from memory.memory import log_task

try:
    import pyautogui
    import PIL.Image
    PYAUTOGUI_AVAILABLE = True
    # Safety settings
    pyautogui.FAILSAFE = True   # Move mouse to corner to abort
    pyautogui.PAUSE = 0.5       # Pause between actions
except ImportError:
    PYAUTOGUI_AVAILABLE = False
    print("⚠️  pyautogui not installed. Run: pip3 install pyautogui pillow")


class MacController:
    """Full Mac control — mouse, keyboard, screen vision."""

    def __init__(self):
        if not PYAUTOGUI_AVAILABLE:
            print("⚠️  Mac controller running in limited mode")
        else:
            print("🖥️  Mac controller online — full control enabled")

    # ── Screen Vision ─────────────────────────────────────────

    def take_screenshot(self, save_path: str = None) -> str:
        """Take a screenshot and return the file path."""
        if save_path is None:
            save_path = tempfile.mktemp(suffix=".png")
        subprocess.run(["/usr/sbin/screencapture", "-x", save_path], check=True)
        return save_path

    def see_screen(self, question: str = "What's on the screen?") -> str:
        """
        Take a screenshot and ask Claude Vision what's on it.
        This is how Jarvis 'sees' your screen.
        """
        try:
            screenshot_path = self.take_screenshot()

            with open(screenshot_path, "rb") as f:
                image_data = base64.standard_b64encode(f.read()).decode("utf-8")

            os.unlink(screenshot_path)

            response = call_model(
                messages=[{
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": image_data,
                            }
                        },
                        {
                            "type": "text",
                            "text": f"You are Jarvis analyzing the user's screen. {question} Be concise and direct."
                        }
                    ]
                }],
                system="",
                model=MODEL_SIMPLE,
                max_tokens=1024,
            )

            log_task("screen_vision", question[:100])
            return response.content[0].text

        except subprocess.CalledProcessError:
            return (
                "Screen Recording permission required.\n"
                "Go to: System Settings → Privacy & Security → Screen Recording → add Terminal (or your Python)."
            )
        except Exception as e:
            return f"Couldn't analyze screen: {str(e)}"

    def find_on_screen(self, description: str) -> dict | None:
        """Find something on screen and return approximate coordinates."""
        try:
            screenshot_path = self.take_screenshot()

            with open(screenshot_path, "rb") as f:
                image_data = base64.standard_b64encode(f.read()).decode("utf-8")

            if PYAUTOGUI_AVAILABLE:
                screen_w, screen_h = pyautogui.size()
            else:
                screen_w, screen_h = 1920, 1080

            os.unlink(screenshot_path)

            response = call_model(
                messages=[{
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": image_data,
                            }
                        },
                        {
                            "type": "text",
                            "text": f"""Screen is {screen_w}x{screen_h} pixels.
Find: "{description}"
Reply ONLY with JSON: {{"found": true, "x": 500, "y": 300, "description": "what you found"}}
Or if not found: {{"found": false, "description": "why not found"}}"""
                        }
                    ]
                }],
                system="",
                model=MODEL_SIMPLE,
                max_tokens=256,
            )

            result = response.content[0].text.strip()
            if "```" in result:
                result = result.split("```")[1].replace("json", "").strip()

            return json.loads(result)

        except Exception as e:
            return {"found": False, "description": str(e)}

    # ── Mouse Control ─────────────────────────────────────────

    def click(self, x: int, y: int, button: str = "left", confirm: bool = False) -> str:
        if not PYAUTOGUI_AVAILABLE:
            return "pyautogui not installed."
        if confirm:
            return f"CONFIRM_REQUIRED: Click at ({x}, {y})?"
        try:
            pyautogui.click(x, y, button=button)
            log_task("mac_control", f"Clicked at ({x}, {y})")
            return f"Clicked at ({x}, {y})."
        except Exception as e:
            return f"Click failed: {str(e)}"

    def click_on(self, description: str, confirm: bool = True) -> str:
        if confirm:
            return f"CONFIRM_REQUIRED: Find and click '{description}' on screen?"
        result = self.find_on_screen(description)
        if result and result.get("found"):
            x, y = result["x"], result["y"]
            return self.click(x, y, confirm=False)
        return f"Couldn't find '{description}' on screen. {result.get('description', '')}"

    def double_click(self, x: int, y: int) -> str:
        if not PYAUTOGUI_AVAILABLE:
            return "pyautogui not installed."
        pyautogui.doubleClick(x, y)
        return f"Double clicked at ({x}, {y})."

    def right_click(self, x: int, y: int) -> str:
        if not PYAUTOGUI_AVAILABLE:
            return "pyautogui not installed."
        pyautogui.rightClick(x, y)
        return f"Right clicked at ({x}, {y})."

    def scroll(self, direction: str, amount: int = 3) -> str:
        if not PYAUTOGUI_AVAILABLE:
            return "pyautogui not installed."
        clicks = amount if direction == "down" else -amount
        pyautogui.scroll(clicks)
        return f"Scrolled {direction}."

    def move_mouse(self, x: int, y: int) -> str:
        if not PYAUTOGUI_AVAILABLE:
            return "pyautogui not installed."
        pyautogui.moveTo(x, y, duration=0.3)
        return f"Mouse moved to ({x}, {y})."

    # ── Keyboard Control ──────────────────────────────────────

    def type_text(self, text: str, confirm: bool = True) -> str:
        if confirm:
            preview = text[:50] + "..." if len(text) > 50 else text
            return f"CONFIRM_REQUIRED: Type: '{preview}'?"
        if not PYAUTOGUI_AVAILABLE:
            return "pyautogui not installed."
        try:
            pyautogui.write(text, interval=0.05)
            log_task("mac_control", f"Typed {len(text)} characters")
            return "Typed text."
        except Exception as e:
            return f"Type failed: {str(e)}"

    def type_text_in_app(self, text: str, app_name: str) -> str:
        """Type text into a specific app using AppleScript — browser cannot steal focus."""
        if app_name.lower() == "notes":
            return self.notes_append(text)
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        script = f'''
tell application "{app_name}" to activate
delay 1.0
tell application "System Events"
    tell process "{app_name}"
        set frontmost to true
        keystroke "{escaped}"
    end tell
end tell
'''
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode != 0:
                return f"Couldn't type in {app_name}: {result.stderr.strip()}"
            log_task("mac_control", f"Typed in {app_name}: {text[:50]}")
            return f"Done. Typed in {app_name}."
        except Exception as e:
            return f"Type failed: {str(e)}"

    def notes_new(self, text: str, title: str = "") -> str:
        """Create a new note. First line of body becomes the note name in Notes."""
        from datetime import datetime

        def _esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "<br>")

        if not title:
            first_line = text.split("\n")[0].strip()
            title = first_line[:40] if first_line else datetime.now().strftime("Note %Y-%m-%d %H:%M")

        # Notes derives the note name from the first line of the body.
        # Separate title from content with <br> (the HTML newline Notes uses).
        # Do NOT pass a "name" property — it is ignored or causes duplication.
        full_body = f"{_esc(title)}<br>{_esc(text)}" if text else _esc(title)

        script = f'''
tell application "Notes"
    activate
    tell account "iCloud"
        make new note with properties {{body:"{full_body}"}}
    end tell
end tell
'''
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode == 0:
            print(f"[DBG NOTES] Created: {title!r}")
            log_task("mac_control", f"Created new note: {title}")
            return f"Note created: \"{title}\""

        print(f"[DBG NOTES] iCloud failed (rc={result.returncode}): {result.stderr.strip()}")

        # Fallback: without account qualifier
        script2 = f'''
tell application "Notes"
    activate
    make new note with properties {{body:"{full_body}"}}
end tell
'''
        result2 = subprocess.run(
            ["osascript", "-e", script2],
            capture_output=True, text=True, timeout=15
        )
        if result2.returncode != 0:
            print(f"[DBG NOTES] Fallback failed (rc={result2.returncode}): {result2.stderr.strip()}")
            return f"Note failed: {result2.stderr.strip()}"

        print(f"[DBG NOTES] Created via fallback: {title!r}")
        log_task("mac_control", f"Created new note (fallback): {title}")
        return f"Note created: \"{title}\""

    def notes_append(self, text: str) -> str:
        """Append text to the most recently modified note via direct Notes AppleScript."""
        escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "<br>")
        script = f'''
tell application "Notes"
    activate
    set theNote to note 1
    set body of theNote to (body of theNote) & "<br>{escaped}"
end tell
'''
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode != 0:
                return f"Couldn't write to Notes: {result.stderr.strip()}"
            log_task("mac_control", f"Appended to Notes: {text[:50]}")
            return "Done. Added to your note."
        except Exception as e:
            return f"Notes append failed: {str(e)}"

    def press_key(self, key: str) -> str:
        if not PYAUTOGUI_AVAILABLE:
            return "pyautogui not installed."
        try:
            if "+" in key:
                keys = key.split("+")
                key_map = {"cmd": "command", "ctrl": "ctrl", "alt": "option", "shift": "shift"}
                mapped = [key_map.get(k, k) for k in keys]
                pyautogui.hotkey(*mapped)
            else:
                pyautogui.press(key)
            return f"Pressed {key}."
        except Exception as e:
            return f"Key press failed: {str(e)}"

    def hotkey(self, *keys) -> str:
        if not PYAUTOGUI_AVAILABLE:
            return "pyautogui not installed."
        pyautogui.hotkey(*keys)
        return f"Hotkey: {'+'.join(keys)}"

    # ── Clipboard ─────────────────────────────────────────────

    def copy_to_clipboard(self, text: str) -> str:
        subprocess.run(["pbcopy"], input=text.encode(), check=True)
        return "Copied to clipboard."

    def get_clipboard(self) -> str:
        result = subprocess.run(["pbpaste"], capture_output=True, text=True)
        return result.stdout.strip() or "Clipboard is empty."

    def paste(self) -> str:
        if not PYAUTOGUI_AVAILABLE:
            subprocess.run(["osascript", "-e",
                'tell application "System Events" to keystroke "v" using command down'])
            return "Pasted."
        pyautogui.hotkey("command", "v")
        return "Pasted."

    # ── Window Management ─────────────────────────────────────

    def get_active_window(self) -> str:
        script = '''
        tell application "System Events"
            set frontApp to name of first application process whose frontmost is true
            return frontApp
        end tell
        '''
        result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        return result.stdout.strip()

    def focus_window(self, app_name: str) -> str:
        script = f'tell application "{app_name}" to activate'
        subprocess.run(["osascript", "-e", script])
        return f"Focused {app_name}."

    def minimize_window(self) -> str:
        subprocess.run(["osascript", "-e",
            'tell application "System Events" to keystroke "m" using command down'])
        return "Window minimized."

    def fullscreen_window(self) -> str:
        subprocess.run(["osascript", "-e",
            'tell application "System Events" to keystroke "f" using {command down, control down}'])
        return "Toggled fullscreen."

    def resize_window(self, app_name: str, x: int, y: int, width: int, height: int) -> str:
        script = f'''
        tell application "{app_name}"
            set bounds of front window to {{{x}, {y}, {x + width}, {y + height}}}
        end tell
        '''
        subprocess.run(["osascript", "-e", script])
        return f"Resized {app_name} window."

    # ── Smart Automation ──────────────────────────────────────

    def automate_task(self, task_description: str, confirm: bool = True) -> str:
        if confirm:
            return f"CONFIRM_REQUIRED: Automate task: '{task_description}'?"
        screen_state = self.see_screen(
            f"I need to: {task_description}. What do I see and what should I click first?"
        )
        log_task("automation", task_description[:100], screen_state[:200])
        return f"Screen analysis: {screen_state}\n\nTell me to proceed with specific steps."

    def read_screen_text(self) -> str:
        return self.see_screen("Read and return all visible text on this screen. Format it clearly.")

    def describe_screen(self) -> str:
        return self.see_screen("Describe what's on this screen — what app is open, what content is visible.")


# ── Natural Language Router ───────────────────────────────────

def route_mac_control_command(command: str, controller: MacController) -> str | None:
    """Route natural language to Mac control actions."""
    lower = command.lower()

    # Screen vision
    if any(phrase in lower for phrase in [
        "what's on my screen", "whats on my screen",
        "what do you see", "look at my screen",
        "describe my screen", "read my screen"
    ]):
        return controller.describe_screen()

    if "read" in lower and "screen" in lower:
        return controller.read_screen_text()

    if "find" in lower and "screen" in lower:
        target = lower.split("find")[-1].replace("on screen", "").replace("on my screen", "").strip()
        if target:
            result = controller.find_on_screen(target)
            if result and result.get("found"):
                return f"Found '{target}' at approximately ({result['x']}, {result['y']})."
            return f"Couldn't find '{target}' on screen."

    # Clipboard
    if "clipboard" in lower or "copy that" in lower:
        if "read" in lower or "what's in" in lower or "show" in lower:
            return controller.get_clipboard()
        if "paste" in lower:
            return controller.paste()

    if "paste" in lower:
        return controller.paste()

    # Window management
    if "minimize" in lower:
        return controller.minimize_window()

    if "fullscreen" in lower or "full screen" in lower:
        return controller.fullscreen_window()

    if "what app" in lower and ("open" in lower or "active" in lower or "front" in lower):
        return f"Active window: {controller.get_active_window()}"

    # Keyboard shortcuts
    SHORTCUTS = {
        "copy": "cmd+c",
        "cut": "cmd+x",
        "paste": "cmd+v",
        "undo": "cmd+z",
        "redo": "cmd+shift+z",
        "select all": "cmd+a",
        "save": "cmd+s",
        "new tab": "cmd+t",
        "close tab": "cmd+w",
        "new window": "cmd+n",
        "find": "cmd+f",
        "print": "cmd+p",
        "refresh": "cmd+r",
    }

    if "press" in lower or "shortcut" in lower:
        for name, shortcut in SHORTCUTS.items():
            if name in lower:
                return controller.press_key(shortcut)
    import re as _re

    def _extract_quoted(cmd):
        m = _re.search(r'"([^"]+)"', cmd)
        return m.group(1) if m else None

    def _parse_note_command(cmd):
        """Return (title, content) for a note creation command.

        Handles:
          called/titled/named X with the content Y  →  (X.title(), Y.cap())
          called/titled/named X with Y              →  (X.title(), Y.cap())
          called/titled/named X  (no content)       →  (X.title(), "")
          that says / saying Y   (no title)         →  (auto from Y, Y.cap())
          anything else          (no title or body) →  (auto, stripped command)
        """
        _TITLE_PAT = r'(?:called|titled|named)'
        # Content markers ordered most-specific → least-specific so "with" doesn't
        # eat "with the content" first.
        _CONTENT_MARKERS = [
            r'with the content',
            r'with content',
            r'that says?',
            r'saying',
            r'with',
        ]

        def _cap(s):
            return (s[0].upper() + s[1:]) if s else s

        # Quoted text → content only, auto-title from it
        q = _extract_quoted(cmd)
        if q:
            words = q.split()
            return " ".join(words[:3]).title().rstrip(".,!?;:"), q

        # [title_marker] TITLE [content_marker] CONTENT
        for cm in _CONTENT_MARKERS:
            m = _re.search(
                rf'{_TITLE_PAT}\s+(.+?)\s+{cm}\s+(.+)',
                cmd, _re.IGNORECASE
            )
            if m:
                return m.group(1).strip().title(), _cap(m.group(2).strip())

        # [title_marker] TITLE only (no content marker present)
        m = _re.search(rf'{_TITLE_PAT}\s+(.+)', cmd, _re.IGNORECASE)
        if m:
            return m.group(1).strip().title(), ""

        # No title marker — extract content via standalone markers
        content = ""
        for cm in [r'that says?', r'saying', r'note:\s*']:
            m = _re.search(rf'(?:{cm})\s+(.+)', cmd, _re.IGNORECASE)
            if m:
                content = _cap(m.group(1).strip())
                break

        # Last resort: strip the creation verb and use the remainder
        if not content:
            stripped = _re.sub(
                r'(?:make a?|create a?|write a?|add a?|new)\s+note\s*',
                '', cmd, flags=_re.IGNORECASE
            ).strip()
            if stripped:
                content = _cap(stripped)

        # Auto-derive title from first 3 content words
        title = ""
        if content:
            words = content.split()
            title = " ".join(words[:3]).title().rstrip(".,!?;:")

        return title, content

    def _extract_append_text(cmd):
        """Pull the text from an append-to-note command (quoted or unquoted)."""
        q = _extract_quoted(cmd)
        if q:
            return q
        # "add to my note X" / "append to that note X" (text AFTER the word note)
        # then fall back to "add X to my note" / "append X to note" (text BEFORE)
        for pat in [
            r'(?:add|append|write|put)\s+(?:to|in)\s+(?:my\s+|that\s+|the\s+)?notes?[:,]?\s+(.+)',
            r'(?:add|append)\s+(.+?)\s+to\s+(?:my\s+)?(?:that\s+)?note',
            r'(?:write|type)\s+(.+?)\s+in\s+that\s+note',
        ]:
            m = _re.search(pat, cmd, _re.IGNORECASE)
            if m:
                return m.group(1).strip()
        return ""

    # Notes — append to most recent note
    # triggers: "add X to my note", "append X to note", "write X in that note"
    if any(w in lower for w in ["note", "notes"]):
        is_append = (
            ("add" in lower and ("to my note" in lower or "to that note" in lower or "to note" in lower)) or
            ("append" in lower) or
            ("in that note" in lower) or
            ("write" in lower and "in that note" in lower)
        )
        is_new = (
            any(phrase in lower for phrase in [
                "make a note", "make note", "new note", "create a note",
                "create note", "open a new note", "open new note", "new note:",
                "in my notes", "into my notes", "to my notes", "in notes",
                "write a note", "add a note", "note that says", "note saying",
            ]) or
            ("write" in lower and "in my note" in lower) or
            ("type" in lower and "in my note" in lower)
        )
        # Check creation first: a note *titled* with the word "append" must not
        # be misread as an append-to-existing-note command.
        if is_new:
            note_title, note_content = _parse_note_command(command)
            return controller.notes_new(note_content, title=note_title)
        elif is_append:
            text = _extract_append_text(command)
            if text:
                return controller.notes_append(text)

    # Type/write text in a specific (non-Notes) app
    if any(v in lower for v in ["type", "write"]) and ("in" in lower or "into" in lower):
        text = _extract_quoted(command)
        if text:
            app_name = None
            for trigger in [" in my ", " into my ", " in ", " into "]:
                if trigger in lower:
                    raw = lower.split(trigger)[-1].strip()
                    raw = raw.replace(" app", "").replace(" application", "").strip()
                    app_name = " ".join(w.capitalize() for w in raw.split())
                    break
            if app_name:
                return controller.type_text_in_app(text, app_name)
            return controller.type_text(text, confirm=False)

    # Click on something
    if "click" in lower and "on" in lower:
        target = lower.split("click on")[-1].strip()
        if target:
            return controller.click_on(target, confirm=False)

    # What's on screen / describe screen (exclude calendar queries)
    if any(phrase in lower for phrase in ["what's on", "whats on", "look at my screen", "what do you see"]) \
            and "calendar" not in lower and "schedule" not in lower:
        return controller.describe_screen()

    if "read" in lower and "screen" in lower:
        return controller.read_screen_text()

    if "describe" in lower and "screen" in lower:
        return controller.describe_screen()

    if "what app" in lower or "active app" in lower or "what website" in lower:
        active = controller.get_active_window()
        if "website" in lower:
            return controller.see_screen("What website or URL is currently open in the browser?")
        return f"Active app: {active}"
    return None


if __name__ == "__main__":
    controller = MacController()
    print("Testing screen vision...")
    print(controller.describe_screen())
