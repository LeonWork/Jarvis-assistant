"""
JARVIS COMPUTER USE — GPT primary, Claude fallback
Uses OpenAI's native Computer Use loop first and retains the proven Anthropic
Computer Use implementation as an automatic whole-task fallback.

The model drives the Mac directly:
  1. We send a task + current screenshot
  2. Claude returns tool_use blocks (click, type, key, scroll, screenshot …)
  3. We execute each action via PyAutoGUI and fulfill screenshot requests
  4. Loop until Claude stops issuing tool calls (task complete) or step budget hit

Why this beats the old approach
---------------------------------
Old: screenshot → ask Claude for JSON plan → parse → execute → repeat
New: Claude controls the loop itself, inspects its own actions, and self-corrects.
     No brittle JSON parsing, no coordinate-guess errors from a single snapshot.

Safety
------
Identical gates to vision_control.py — financial/system-settings blocked unless
approved; destructive actions (send, buy, delete …) pause for confirmation.

Retina / HiDPI
--------------
PyAutoGUI works in LOGICAL points. We pass logical display dimensions to the
computer tool so the model's coordinates map directly to pyautogui calls without
any scale conversion.
"""

import base64
import os
import subprocess
import tempfile
import time
from typing import Callable

import anthropic

try:
    import pyautogui
    pyautogui.FAILSAFE = True
    _PYAUTOGUI = True
except Exception:
    _PYAUTOGUI = False

from config.config import (
    ANTHROPIC_API_KEY,
    LLM_PROVIDER,
    MODEL_COMPLEX,
    MODEL_SIMPLE,
)
from core.api_client import call_model, get_openai_client
from memory.memory import log_task

# Safety lists + predicates are shared with vision_control.py (single source of
# truth — see tools/mac_control_safety.py). _is_destructive / _safety_block keep
# their old names here so the call sites below are unchanged.
from tools.mac_control_safety import is_destructive as _is_destructive, safety_block as _safety_block

# Computer Use action names that commit a click (so they're gated when the task
# itself is destructive). mouse_move / screenshot / scroll / cursor_position /
# wait are navigation-only and never gated on their own.
_CLICK_ACTIONS = {
    "left_click", "right_click", "middle_click", "double_click",
    "triple_click", "left_click_drag", "left_mouse_down", "click", "drag",
}

_MAX_STEPS = 20  # higher ceiling because Claude self-paces better than the JSON loop
# Computer-use tool + beta version. NOTE: the model matters — claude-opus-4-8 and
# claude-sonnet-4-6 do NOT support the computer tool at all (the API 400s); among
# the configured models only claude-haiku-4-5 does, and only on the 2025-01-24
# tool/beta. The old computer_20241022 + computer-use-2024-10-22 pinned here was
# dead with MODEL_COMPLEX (opus-4-8) — every do_task() 400'd on its first call.
_COMPUTER_USE_BETA = "computer-use-2025-01-24"
_TOOL_TYPE = "computer_20250124"
# The only configured model that supports the computer tool today.
_CU_MODEL = "claude-haiku-4-5"

# Dedicated client with the computer-use beta enabled.
# We keep this separate from the main call_claude() path so the beta header
# doesn't bleed into unrelated calls.
_cu_client = anthropic.Anthropic(
    api_key=ANTHROPIC_API_KEY,
    default_headers={"anthropic-beta": _COMPUTER_USE_BETA},
)


def _display_size() -> tuple[int, int]:
    """Return logical display dimensions in points (what PyAutoGUI uses)."""
    if _PYAUTOGUI:
        s = pyautogui.size()
        return s.width, s.height
    return 1470, 956  # safe fallback for this Retina Mac


def _take_screenshot_b64() -> str:
    """Capture screen, downscale to LOGICAL display points, return base64 PNG.

    Critical Retina fix: `screencapture` writes the full native pixel buffer
    (e.g. 2940×1912 on this 2× display), but the computer tool is declared with
    the LOGICAL dimensions (1470×956) — the same space PyAutoGUI clicks in. If we
    sent the 2× image, the model would be looking at a frame twice the size of
    the coordinate system it was told to use, so every click it returned could be
    off by up to a full factor of two. We resize the capture down to the logical
    size before sending so image space == declared display space == PyAutoGUI
    space, and the model's coordinates map straight through.
    """
    path = tempfile.mktemp(suffix=".png")
    # -x = no sound; -C = include the cursor in the capture.
    subprocess.run(["/usr/sbin/screencapture", "-x", "-C", path],
                   check=True, timeout=15)
    try:
        from PIL import Image
        import io as _io
        target_w, target_h = _display_size()
        with Image.open(path) as im:
            if im.size != (target_w, target_h):
                im = im.convert("RGB").resize((target_w, target_h), Image.LANCZOS)
            buf = _io.BytesIO()
            im.save(buf, format="PNG")
            return base64.standard_b64encode(buf.getvalue()).decode()
    except Exception:
        # Fall back to the raw capture rather than failing the task outright.
        with open(path, "rb") as f:
            return base64.standard_b64encode(f.read()).decode()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _key_name(key: str) -> str:
    """Normalise modifier names for pyautogui.hotkey()."""
    return {
        "super": "win", "return": "enter", "escape": "esc",
        "command": "command", "cmd": "command",
        "option": "alt", "opt": "alt",
        "ctrl": "ctrl", "control": "ctrl",
        "shift": "shift", "delete": "delete", "backspace": "backspace",
        "tab": "tab", "space": "space", "up": "up", "down": "down",
        "left": "left", "right": "right", "pageup": "pageup",
        "pagedown": "pagedown", "home": "home", "end": "end",
    }.get(key.lower(), key.lower())


def _execute_action(action: dict) -> str:
    """Execute a single computer-use tool action. Returns a human-readable log line."""
    if not _PYAUTOGUI:
        return f"(skipped — pyautogui unavailable): {action}"

    # The Computer Use tool keys its input by "action" (NOT "type"). The old code
    # read .get("type") and so every action fell through to "unknown" — kept the
    # legacy fallback for safety.
    atype = action.get("action") or action.get("type") or ""

    # OpenAI's computer tool uses x/y fields and concise action names. Normalize
    # those into the long-standing PyAutoGUI executor below.
    if atype == "click":
        button = action.get("button", "left")
        atype = {"right": "right_click", "middle": "middle_click"}.get(
            button, "left_click"
        )
        action = {**action, "action": atype,
                  "coordinate": [action.get("x", 0), action.get("y", 0)]}
    elif atype == "double_click":
        action = {**action, "coordinate": [action.get("x", 0), action.get("y", 0)]}
    elif atype == "move":
        atype = "mouse_move"
        action = {**action, "action": atype,
                  "coordinate": [action.get("x", 0), action.get("y", 0)]}
    elif atype == "keypress":
        atype = "key"
        keys = action.get("keys") or []
        action = {**action, "action": atype, "text": "+".join(keys)}

    if atype == "screenshot":
        return "(screenshot)"  # handled by the caller

    if atype in ("left_click", "right_click", "middle_click", "double_click",
                 "triple_click", "mouse_move", "left_mouse_down", "left_mouse_up"):
        coord = action.get("coordinate", [0, 0])
        x, y = int(coord[0]), int(coord[1])
        if atype == "left_click":
            pyautogui.click(x, y)
            return f"left_click ({x},{y})"
        if atype == "right_click":
            pyautogui.rightClick(x, y)
            return f"right_click ({x},{y})"
        if atype == "middle_click":
            pyautogui.middleClick(x, y)
            return f"middle_click ({x},{y})"
        if atype == "double_click":
            pyautogui.doubleClick(x, y)
            return f"double_click ({x},{y})"
        if atype == "triple_click":
            pyautogui.click(x, y, clicks=3, interval=0.05)
            return f"triple_click ({x},{y})"
        if atype == "mouse_move":
            pyautogui.moveTo(x, y, duration=0.15)
            return f"mouse_move ({x},{y})"
        if atype == "left_mouse_down":
            pyautogui.mouseDown(x, y)
            return f"left_mouse_down ({x},{y})"
        if atype == "left_mouse_up":
            pyautogui.mouseUp(x, y)
            return f"left_mouse_up ({x},{y})"

    if atype == "left_click_drag":
        start = action.get("start_coordinate", [0, 0])
        end = action.get("coordinate", [0, 0])
        pyautogui.moveTo(int(start[0]), int(start[1]), duration=0.15)
        pyautogui.dragTo(int(end[0]), int(end[1]), duration=0.3, button="left")
        return f"drag ({start[0]},{start[1]}) → ({end[0]},{end[1]})"

    if atype == "drag":
        path = action.get("path") or []
        if not path:
            return "drag (empty path)"
        first = path[0]
        pyautogui.moveTo(int(first.get("x", 0)), int(first.get("y", 0)), duration=0.1)
        pyautogui.mouseDown(button="left")
        for point in path[1:]:
            pyautogui.moveTo(int(point.get("x", 0)), int(point.get("y", 0)), duration=0.08)
        pyautogui.mouseUp(button="left")
        return f"drag through {len(path)} points"

    if atype == "type":
        text = action.get("text", "")
        # pyautogui.write can't handle Unicode; use typewrite for ASCII, pyperclip for the rest
        try:
            pyautogui.write(text, interval=0.02)
        except Exception:
            # Fallback: paste via clipboard for special characters
            subprocess.run(["pbcopy"], input=text.encode(), check=True)
            pyautogui.hotkey("command", "v")
        return f"type '{text[:60]}'"

    if atype == "key":
        key_str = action.get("text", "")
        parts = [_key_name(k.strip()) for k in key_str.replace("+", " ").split()]
        if len(parts) == 1:
            pyautogui.press(parts[0])
        else:
            pyautogui.hotkey(*parts)
        return f"key {key_str}"

    if atype == "scroll":
        if "scroll_y" in action or "scrollY" in action:
            x, y = int(action.get("x", 0)), int(action.get("y", 0))
            sx = int(action.get("scroll_x", action.get("scrollX", 0)) or 0)
            sy = int(action.get("scroll_y", action.get("scrollY", 0)) or 0)
            pyautogui.moveTo(x, y, duration=0.1)
            if sy:
                pyautogui.scroll(-max(1, abs(sy) // 100) if sy > 0 else max(1, abs(sy) // 100))
            if sx and hasattr(pyautogui, "hscroll"):
                pyautogui.hscroll(-max(1, abs(sx) // 100) if sx > 0 else max(1, abs(sx) // 100))
            return f"scroll ({sx},{sy}) at ({x},{y})"
        coord = action.get("coordinate", [0, 0])
        # computer_20250124 uses scroll_direction / scroll_amount (older shape was
        # direction / amount) — accept both.
        direction = action.get("scroll_direction") or action.get("direction") or "down"
        amount = int(action.get("scroll_amount") or action.get("amount") or 3)
        pyautogui.moveTo(int(coord[0]), int(coord[1]), duration=0.1)
        clicks = -amount if direction in ("down", "right") else amount
        pyautogui.scroll(clicks)
        return f"scroll {direction} ×{amount} at ({coord[0]},{coord[1]})"

    if atype == "wait":
        secs = float(action.get("duration", 1))
        time.sleep(min(secs, 5))
        return f"wait {secs}s"

    if atype == "cursor_position":
        pos = pyautogui.position()
        return f"cursor_position ({pos.x},{pos.y})"

    return f"(unknown action type '{atype}')"


class ComputerUseControl:
    """
    High-level interface for Anthropic Computer Use API.

    Drop-in companion to VisionControl — same public API (do_task / resume /
    cancel / capture_and_describe / progress_callback) so voice_assistant.py
    can swap between them transparently.
    """

    def __init__(self):
        self.available = _PYAUTOGUI
        self.progress_callback: Callable | None = None
        self._pending: dict | None = None  # paused destructive task state
        self._display_w, self._display_h = _display_size()

    def _emit(self, msg: str):
        if self.progress_callback:
            try:
                self.progress_callback(msg)
            except Exception:
                pass

    def _computer_tool(self) -> dict:
        return {
            "type": _TOOL_TYPE,
            "name": "computer",
            "display_width_px": self._display_w,
            "display_height_px": self._display_h,
        }

    def capture_and_describe(self, prompt: str = (
        "Describe what the user is working on in one sentence. Be specific: "
        "mention file names, document titles, website URLs, or code topics if "
        "visible. Do not describe the UI chrome, only the content."
    ), max_tokens: int = 120) -> str:
        """Screenshot + one-line Claude Vision summary. No tool loop needed."""
        shot_b64 = _take_screenshot_b64()
        resp = call_model(
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64",
                                              "media_type": "image/png",
                                              "data": shot_b64}},
                {"type": "text", "text": prompt},
            ]}],
            system="",
            model=MODEL_SIMPLE,
            max_tokens=max_tokens,
        )
        try:
            return resp.content[0].text.strip()
        except Exception:
            return ""

    def _destructive_click_label(self, coordinate) -> str | None:
        """Per-step on-screen check for benign-WORDED tasks.

        The Computer Use tool gives us a click's coordinate but no button label,
        so a benign-worded task ("clean up this page") that clicks "Place Order"
        wouldn't be caught by the task-string check. Here we crop a small region
        around the click target from a fresh screenshot, ask a cheap vision model
        for the control's visible label, and run the SHARED destructive-keyword
        check on it. Returns the label if it reads as destructive, else None.

        Only called for clicks in non-destructive-worded tasks (destructive-worded
        tasks already gate every click), so the extra vision call is bounded. On
        any failure it returns None (fail-open) — the task-string signal still
        covers the obvious cases, and failing closed would pause benign tasks on
        every transient API hiccup. The Retina logical→pixel scale is handled by
        reading the screenshot's real pixel size.
        """
        try:
            coord = coordinate or [0, 0]
            lx, ly = int(coord[0]), int(coord[1])
            import io as _io
            from PIL import Image
            path = tempfile.mktemp(suffix=".png")
            subprocess.run(["/usr/sbin/screencapture", "-x", path],
                           check=True, timeout=15)
            try:
                with Image.open(path) as im:
                    pw, ph = im.size
                    scale = pw / self._display_w if self._display_w else 1.0
                    cx, cy = lx * scale, ly * scale
                    bw, bh = 160 * scale, 80 * scale  # ~160×80 logical box
                    box = (max(0, int(cx - bw)), max(0, int(cy - bh)),
                           min(pw, int(cx + bw)), min(ph, int(cy + bh)))
                    buf = _io.BytesIO()
                    im.crop(box).save(buf, format="PNG")
                    crop_b64 = base64.standard_b64encode(buf.getvalue()).decode()
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            resp = call_model(
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64",
                                                 "media_type": "image/png",
                                                 "data": crop_b64}},
                    {"type": "text", "text": (
                        "This is a close-up crop of the UI control an assistant is "
                        "about to click. Reply with ONLY the visible text/label on "
                        "that button or control (a few words). If there's no clear "
                        "control, reply 'none'.")},
                ]}],
                system="", model=MODEL_SIMPLE, max_tokens=30,
            )
            label = (resp.content[0].text or "").strip()
            if label and label.lower() != "none" and _is_destructive(label):
                return label
            return None
        except Exception as e:
            print(f"[DBG CU] click-target screen check failed (allowing): {e}")
            return None

    @staticmethod
    def _action_dict(action) -> dict:
        if isinstance(action, dict):
            return dict(action)
        dump = getattr(action, "model_dump", None)
        if dump:
            return dump(exclude_none=True)
        return {
            key: value for key, value in vars(action).items()
            if not key.startswith("_")
        }

    @staticmethod
    def _action_coordinate(action: dict):
        if "x" in action and "y" in action:
            return [action.get("x", 0), action.get("y", 0)]
        path = action.get("path") or []
        if path:
            return [path[-1].get("x", 0), path[-1].get("y", 0)]
        return action.get("coordinate", [0, 0])

    def _openai_action_is_destructive(self, task: str, action: dict) -> tuple[bool, str]:
        action_type = action.get("type") or action.get("action") or ""
        is_click = action_type in _CLICK_ACTIONS or action_type in {
            "double_click", "drag",
        }
        text = action.get("text", "") or " ".join(action.get("keys") or [])
        if _is_destructive(f"{action_type} {text}"):
            return True, f"{action_type} as part of \"{task}\""
        if is_click and _is_destructive(task):
            return True, f"{action_type} at {self._action_coordinate(action)} as part of \"{task}\""
        if is_click:
            label = self._destructive_click_label(self._action_coordinate(action))
            if label:
                return True, f'click "{label}"'
        return False, ""

    def _execute_openai_batch(
        self,
        *,
        task: str,
        response_id: str,
        call_id: str,
        actions: list,
        start_index: int = 0,
        approved_first: bool = False,
    ) -> tuple[str | None, dict | None]:
        """Execute one OpenAI action batch, pausing before any risky action."""
        normalized = [self._action_dict(action) for action in actions]
        for index in range(start_index, len(normalized)):
            action = normalized[index]
            destructive, reason = self._openai_action_is_destructive(task, action)
            if destructive and not (approved_first and index == start_index):
                self._pending = {
                    "provider": "openai",
                    "task": task,
                    "response_id": response_id,
                    "call_id": call_id,
                    "actions": normalized,
                    "action_index": index,
                }
                return (
                    f"Next I'd {reason}. That can't be undone — confirm to continue "
                    f"(say 'go ahead', 'approved', or 'i approve'), or 'stop'.",
                    None,
                )

            log_line = _execute_action(action)
            self._openai_actions_executed = True
            self._emit(f"OpenAI action {index + 1}/{len(normalized)}: {log_line}")
            time.sleep(0.3)

        shot_b64 = _take_screenshot_b64()
        return None, {
            "type": "computer_call_output",
            "call_id": call_id,
            "output": {
                "type": "computer_screenshot",
                "image_url": f"data:image/png;base64,{shot_b64}",
                "detail": "original",
            },
        }

    def _computer_system_prompt(self) -> str:
        w, h = self._display_w, self._display_h
        return (
            f"You are Jarvis controlling Leon's Mac. Display: {w}×{h} logical points. "
            "Inspect the screen before acting and verify every state change. Use cmd+space "
            "to launch apps and cmd+l for a browser address bar. Never touch System Settings "
            "or financial, banking, or payment screens without explicit approval. Stop on "
            "unexpected confirmation dialogs and report them. When finished, briefly state "
            "what you actually accomplished."
        )

    def _do_task_openai(
        self,
        task: str,
        progress_callback=None,
        _previous_response_id: str | None = None,
        _resume_input: dict | None = None,
    ) -> str:
        client = get_openai_client()
        if client is None:
            raise RuntimeError("OpenAI client is not configured")
        if progress_callback:
            self.progress_callback = progress_callback
        self._emit(f"🖥  GPT Computer Use: {task}")

        kwargs = {
            "model": MODEL_COMPLEX,
            "tools": [{"type": "computer"}],
        }
        if _previous_response_id and _resume_input:
            response = client.responses.create(
                **kwargs,
                previous_response_id=_previous_response_id,
                input=[_resume_input],
            )
        else:
            response = client.responses.create(
                **kwargs,
                instructions=self._computer_system_prompt(),
                input=task,
            )

        for step in range(_MAX_STEPS):
            calls = [
                item for item in (getattr(response, "output", None) or [])
                if getattr(item, "type", None) == "computer_call"
            ]
            if not calls:
                summary = (getattr(response, "output_text", "") or "Task complete.").strip()
                log_task("computer_use", task[:100], result=summary[:200])
                self._emit(f"✅ {summary}")
                return f"Done — {summary}"

            computer_call = calls[0]
            paused, output_item = self._execute_openai_batch(
                task=task,
                response_id=response.id,
                call_id=computer_call.call_id,
                actions=list(computer_call.actions or []),
            )
            if paused:
                return paused
            response = client.responses.create(
                **kwargs,
                previous_response_id=response.id,
                input=[output_item],
            )

        return (
            f"Reached the {_MAX_STEPS}-step limit on '{task}'. "
            "Tell me to continue if it's not finished."
        )

    def do_task(self, task: str, progress_callback=None) -> str:
        """Run GPT Computer Use first, with Claude as the compatible fallback."""
        if not self.available:
            return "Screen control needs PyAutoGUI, which isn't available."
        if progress_callback:
            self.progress_callback = progress_callback
        block = _safety_block(task)
        if block:
            return block

        self._openai_actions_executed = False
        if LLM_PROVIDER == "openai" and get_openai_client() is not None:
            try:
                return self._do_task_openai(task, progress_callback=progress_callback)
            except Exception as error:
                self._emit(f"GPT Computer Use failed; switching to Claude: {error}")
                if self._openai_actions_executed:
                    task = (
                        "Continue and verify this task from the screen's current state; "
                        "GPT may have completed some non-destructive steps already. " + task
                    )
        return self._do_task_claude(task, progress_callback=progress_callback)

    def _do_task_claude(self, task: str, progress_callback=None,
                        _resume_messages: list | None = None) -> str:
        """
        Drive the Mac to complete `task` using the Computer Use API.

        Claude controls the loop — it takes screenshots, clicks, types, and
        decides when it's done. We pause on destructive actions for confirmation.
        """
        if not self.available:
            return "Screen control needs PyAutoGUI, which isn't available."
        if progress_callback:
            self.progress_callback = progress_callback

        block = _safety_block(task)
        if block:
            return block

        w, h = self._display_w, self._display_h
        system = (
            f"You are Jarvis, an AI assistant controlling Leon's Mac (macOS).\n"
            f"Display: {w}×{h} logical points. The screenshots you receive are in "
            f"exactly this coordinate space — click the pixel you see.\n"
            f"Always take a screenshot first to orient yourself, and take a fresh "
            f"screenshot after any action that changes the screen before deciding "
            f"the next step. Verify each step landed before moving on.\n"
            f"\n"
            f"macOS UI patterns — disambiguate these precisely:\n"
            f"• NAVIGATE to a URL vs SEARCH for text are different. To open a "
            f"specific site/URL, click the browser's ADDRESS BAR (the wide field at "
            f"the top of the window, often showing the current URL or 'Search or "
            f"enter website name'), type the full URL, and press Enter. Only use an "
            f"on-page search box when the task is to search WITHIN a site.\n"
            f"• To launch or switch apps, prefer Spotlight: press cmd+space, type "
            f"the app name, press Enter — more reliable than hunting the Dock.\n"
            f"• Menu bar items (File, Edit, View…) are at the very top of the "
            f"screen; click the menu, then the item. Use keyboard shortcuts when "
            f"you know them (cmd+t new tab, cmd+l focus address bar, cmd+w close).\n"
            f"• Dialog boxes: read the actual button labels and click the one that "
            f"matches the intent (e.g. 'Save', 'Don't Save', 'Cancel'). Don't guess "
            f"blindly — if a confirmation dialog appears you didn't expect, stop and "
            f"describe it rather than dismissing it.\n"
            f"• File pickers (open/save sheets): you can type a path with "
            f"cmd+shift+g, or navigate the sidebar; confirm the filename before "
            f"clicking Open/Save.\n"
            f"• If the target isn't visible, scroll to find it instead of guessing "
            f"coordinates off-screen.\n"
            f"\n"
            f"When the task is done, stop using tools and reply with a short "
            f"completion summary of what you actually accomplished.\n"
            f"Safety: never touch System Settings or financial/banking/payment "
            f"screens without explicit approval."
        )

        if _resume_messages:
            messages = _resume_messages
        else:
            messages = [{"role": "user", "content": task}]

        self._emit(f"🖥  Computer Use: {task}")

        # Per-step destructive gate: the Computer Use API gives us a click's
        # COORDINATE but no button label, so a click on "Buy"/"Send"/"Delete"
        # carries no destructive keyword in the action itself. We therefore judge
        # destructiveness from the TASK intent and apply it to every click for the
        # whole task (re-checked each step, not just screened once at start). A
        # benign task ("scroll and read", "open Spotlight") has no destructive
        # keyword, so its clicks are NOT gated — usability is preserved.
        task_destructive = _is_destructive(task)

        for step in range(_MAX_STEPS):
            resp = _cu_client.messages.create(
                model=_CU_MODEL,
                max_tokens=4096,
                system=system,
                tools=[self._computer_tool()],
                messages=messages,
            )

            # Collect all content blocks from this response
            tool_results = []
            has_tool_use = False
            completion_text = ""

            for block in resp.content:
                if block.type == "text":
                    completion_text = block.text
                    self._emit(f"💬 {block.text[:120]}")

                elif block.type == "tool_use":
                    has_tool_use = True
                    action = block.input  # keyed by "action"; coordinate, text, etc.
                    action_type = action.get("action") or action.get("type") or ""

                    if action_type == "screenshot":
                        self._emit(f"Step {step+1}: taking screenshot")
                        shot_b64 = _take_screenshot_b64()
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": [{
                                "type": "image",
                                "source": {"type": "base64",
                                           "media_type": "image/png",
                                           "data": shot_b64},
                            }],
                        })
                    else:
                        # Pause before destructive actions. A step is destructive
                        # if EITHER the typed text carries a destructive keyword
                        # (type/key actions) OR it is a click and the overall task
                        # is destructive (clicks have no label to inspect — see
                        # task_destructive above). The pause is staged into
                        # self._pending, which _handle_vision routes through the
                        # unified vision_resume gate (strict confirm phrase + the
                        # shared 120s/4-turn TTL) — the same gate gmail_reply uses.
                        action_desc = action.get("text", "") or str(action.get("coordinate", ""))
                        is_click = action_type in _CLICK_ACTIONS
                        text_destructive = _is_destructive(action_type + " " + action_desc)
                        # Three signals, any of which gates a click:
                        #   1. typed text carries a destructive keyword (type/key),
                        #   2. the TASK itself reads as destructive (worded clearly),
                        #   3. the on-screen LABEL at the click target reads as
                        #      destructive — closes the benign-worded-task hole.
                        # Signal 3 runs only when 1 and 2 didn't already fire, so a
                        # destructive-worded task keeps the cheap no-extra-call path.
                        screen_label = None
                        if is_click and not text_destructive and not task_destructive:
                            screen_label = self._destructive_click_label(
                                action.get("coordinate"))
                        destructive = (
                            text_destructive
                            or (is_click and task_destructive)
                            or screen_label is not None
                        )
                        if destructive:
                            # Save state so resume() can execute exactly this one
                            # action after confirmation, then continue gated.
                            self._pending = {
                                "provider": "anthropic",
                                "task": task,
                                "messages": messages + [
                                    {"role": "assistant", "content": resp.content},
                                ],
                                "pending_block": block,
                            }
                            if screen_label is not None:
                                reason = f"click \"{screen_label}\""
                            elif is_click:
                                reason = f"{action_type} at {action.get('coordinate')} as part of \"{task}\""
                            else:
                                reason = f"{action_type} as part of \"{task}\""
                            return (
                                f"Next I'd {reason}. That can't be undone — confirm "
                                f"to continue (say 'go ahead', 'approved', or 'i "
                                f"approve'), or 'stop'."
                            )

                        log_line = _execute_action(action)
                        self._emit(f"Step {step+1}: {log_line}")
                        time.sleep(0.3)

                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": [{"type": "text", "text": "done"}],
                        })

            # Append assistant turn and tool results to conversation
            messages = messages + [
                {"role": "assistant", "content": resp.content},
            ]
            if tool_results:
                messages = messages + [{"role": "user", "content": tool_results}]

            # Stop when Claude stops using tools
            if not has_tool_use:
                summary = completion_text or "Task complete."
                log_task("computer_use", task[:100], result=summary[:200])
                self._emit(f"✅ {summary}")
                return f"Done — {summary}"

            if resp.stop_reason == "end_turn":
                log_task("computer_use", task[:100], result="end_turn")
                return f"Done — {completion_text or 'task complete'}."

        return (
            f"Reached the {_MAX_STEPS}-step limit on '{task}'. "
            "Tell me to continue if it's not finished."
        )

    def resume(self, progress_callback=None) -> str | None:
        """Execute the one paused destructive action, then continue the loop."""
        if not self._pending:
            return None
        pending = self._pending
        self._pending = None

        if pending.get("provider") == "openai":
            paused, output_item = self._execute_openai_batch(
                task=pending["task"],
                response_id=pending["response_id"],
                call_id=pending["call_id"],
                actions=pending["actions"],
                start_index=pending["action_index"],
                approved_first=True,
            )
            if paused:
                return paused
            return self._do_task_openai(
                pending["task"],
                progress_callback=progress_callback,
                _previous_response_id=pending["response_id"],
                _resume_input=output_item,
            )

        block = pending["pending_block"]
        messages = pending["messages"]
        task = pending["task"]

        # Execute the approved destructive action
        log_line = _execute_action(block.input)
        self._emit(f"(approved) {log_line}")
        time.sleep(0.4)

        # Append its tool_result and continue
        resume_messages = messages + [{
            "role": "user",
            "content": [{
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": [{"type": "text", "text": "done"}],
            }],
        }]
        return self._do_task_claude(task, progress_callback=progress_callback,
                                    _resume_messages=resume_messages)

    def cancel(self) -> str:
        self._pending = None
        return "Cancelled the computer-use task."
