"""
JARVIS VISION CONTROL LOOP
A screen watcher that can ACT, not just observe.

Flow: screenshot → Claude Vision → action plan (JSON) → execute via PyAutoGUI,
then loop (re-screenshot) until the task is done or a step budget is hit.

Retina mapping
--------------
On this Mac `screencapture` produces a 2940-wide image while PyAutoGUI clicks in
1470-wide logical points (a 2.0 scale factor). Claude sees the full-resolution
image and returns coordinates in IMAGE pixels, so every coordinate is divided by
the measured scale factor before it reaches pyautogui.

Safety
------
- System Settings / System Preferences and financial/banking sites are blocked
  unless Leon's command explicitly approves them.
- Destructive steps (send, buy, pay, delete, confirm, submit) pause the loop and
  ask for confirmation before continuing — the caller stores the pending plan and
  resumes on "go ahead".
"""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from core.api_client import call_model
from config.config import MODEL_SIMPLE, MODEL_COMPLEX
from memory.memory import log_task

try:
    import pyautogui
    pyautogui.FAILSAFE = True
    _PYAUTOGUI = True
except Exception:
    _PYAUTOGUI = False

# Safety lists + predicates are shared with computer_use_control.py (single
# source of truth — see tools/mac_control_safety.py).
from tools.mac_control_safety import is_destructive, safety_block

_MAX_STEPS = 12


def _scale_factor() -> float:
    """image_pixels / logical_points (2.0 on Retina, 1.0 otherwise)."""
    if not _PYAUTOGUI:
        return 1.0
    try:
        shot = tempfile.mktemp(suffix=".png")
        subprocess.run(["/usr/sbin/screencapture", "-x", shot], check=True, timeout=15)
        from PIL import Image
        with Image.open(shot) as im:
            px_w = im.size[0]
        os.unlink(shot)
        log_w = pyautogui.size().width
        return round(px_w / log_w, 3) if log_w else 1.0
    except Exception:
        return 2.0  # safe default for this Retina Mac


class VisionControl:
    def __init__(self):
        self.available = _PYAUTOGUI
        self.progress_callback = None
        self._scale = _scale_factor() if _PYAUTOGUI else 1.0
        # Pending plan awaiting Leon's "go ahead" (set when a destructive step is hit).
        self._pending: dict | None = None

    # ── screenshot + vision ──────────────────────────────────────

    def take_screenshot(self) -> str:
        path = tempfile.mktemp(suffix=".png")
        subprocess.run(["/usr/sbin/screencapture", "-x", path], check=True, timeout=15)
        return path

    def _emit(self, msg: str):
        if self.progress_callback:
            try:
                self.progress_callback(msg)
            except Exception:
                pass

    def capture_and_describe(
        self,
        prompt: str = (
            "Describe what the user is working on in one sentence. Be specific: "
            "mention file names, document titles, website URLs, or code topics if "
            "visible. Do not describe the UI chrome, only the content."
        ),
        max_tokens: int = 120,
    ) -> str:
        """Take one screenshot, ask Claude Vision for a one-line summary, and return
        it. The screenshot is deleted immediately — only the text summary survives
        (no pixel data is persisted or logged). Does not require PyAutoGUI."""
        shot = self.take_screenshot()
        try:
            with open(shot, "rb") as f:
                image_data = base64.standard_b64encode(f.read()).decode("utf-8")
        finally:
            try:
                os.unlink(shot)
            except Exception:
                pass

        resp = call_model(
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": image_data,
                        },
                    },
                    {"type": "text", "text": prompt},
                ],
            }],
            system="",
            model=MODEL_SIMPLE,
            max_tokens=max_tokens,
        )
        try:
            return resp.content[0].text.strip()
        except Exception:
            return ""

    def _ask_vision(self, task: str, history: list[str]) -> dict:
        """Screenshot the screen and ask Claude for the next 1-3 concrete actions."""
        shot = self.take_screenshot()
        try:
            with open(shot, "rb") as f:
                image_data = base64.standard_b64encode(f.read()).decode("utf-8")
        finally:
            try:
                os.unlink(shot)
            except Exception:
                pass

        done_note = (
            "Actions already taken this run:\n" + "\n".join(f"- {h}" for h in history)
            if history else "No actions taken yet."
        )
        prompt = f"""You are Jarvis controlling Leon's Mac to accomplish a task.

TASK: {task}

{done_note}

Look at the screenshot (it is the full screen at native resolution). Decide the
NEXT 1-3 concrete actions. Reply ONLY with JSON in this exact shape:

{{
  "done": false,
  "reason": "short status",
  "actions": [
    {{"type": "click", "x": 100, "y": 200, "label": "what is here"}},
    {{"type": "type", "text": "hello"}},
    {{"type": "press", "key": "enter"}},
    {{"type": "scroll", "direction": "down"}},
    {{"type": "wait", "seconds": 1}}
  ]
}}

Rules:
- Coordinates are in IMAGE PIXELS (the screenshot you see), center of the target.
- Set "done": true with an empty "actions" list when the task is complete.
- Prefer the smallest number of safe steps. Never guess wildly — if you can't see
  the target, scroll or set done:true with a reason.
"""
        resp = call_model(
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {
                        "type": "base64", "media_type": "image/png", "data": image_data}},
                    {"type": "text", "text": prompt},
                ],
            }],
            system="You output only valid JSON action plans for desktop automation.",
            model=MODEL_SIMPLE,
            max_tokens=700,
        )
        text = next((b.text for b in resp.content if hasattr(b, "text")), "").strip()
        if "```" in text:
            text = text.split("```")[1].replace("json", "").strip()
        try:
            return json.loads(text)
        except Exception as e:
            print(f"[DBG VISION] plan parse failed: {e} — raw={text[:200]!r}")
            return {"done": True, "reason": "couldn't parse a plan", "actions": []}

    # ── safety ───────────────────────────────────────────────────

    def _safety_block(self, task: str) -> str | None:
        return safety_block(task)

    @staticmethod
    def _is_destructive(action: dict) -> bool:
        # Per-step, wording-INDEPENDENT detection: the planner labels each action
        # (e.g. {"type":"click","label":"Place Order"}), so joining the action's
        # values and running the shared destructive-keyword check catches a
        # destructive button regardless of how the task was phrased. This is the
        # legacy path's equivalent of computer_use_control's on-screen label read
        # (its Computer Use tool gives no label, so it reads the screen instead).
        return is_destructive(" ".join(str(v) for v in action.values()))

    # ── execution ────────────────────────────────────────────────

    def execute_plan(self, plan: dict) -> list[str]:
        """Execute a single plan's action list. Returns human-readable step logs."""
        logs = []
        for action in plan.get("actions", []):
            logs.append(self._execute_action(action))
        return logs

    def _execute_action(self, action: dict) -> str:
        atype = (action.get("type") or "").lower()
        try:
            if atype == "click":
                x = int(action["x"] / self._scale)
                y = int(action["y"] / self._scale)
                pyautogui.moveTo(x, y, duration=0.15)
                pyautogui.click()
                label = action.get("label", "")
                return f"click {label} ({x},{y})".strip()
            if atype in ("double_click", "doubleclick"):
                x = int(action["x"] / self._scale)
                y = int(action["y"] / self._scale)
                pyautogui.doubleClick(x, y)
                return f"double-click ({x},{y})"
            if atype == "type":
                pyautogui.typewrite(action.get("text", ""), interval=0.02)
                return f"type '{action.get('text','')[:40]}'"
            if atype == "press":
                key = action.get("key", "enter").lower()
                # Support simple chords like "cmd+t".
                if "+" in key:
                    pyautogui.hotkey(*[k.strip() for k in key.split("+")])
                else:
                    pyautogui.press(key)
                return f"press {key}"
            if atype == "scroll":
                direction = (action.get("direction") or "down").lower()
                clicks = action.get("amount", 5)
                pyautogui.scroll(-clicks * 100 if direction == "down" else clicks * 100)
                return f"scroll {direction}"
            if atype == "wait":
                secs = float(action.get("seconds", 1))
                time.sleep(min(secs, 5))
                return f"wait {secs}s"
            if atype in ("move", "moveto"):
                x = int(action["x"] / self._scale)
                y = int(action["y"] / self._scale)
                pyautogui.moveTo(x, y, duration=0.2)
                return f"move ({x},{y})"
            return f"(skipped unknown action '{atype}')"
        except Exception as e:
            return f"(failed {atype}: {e})"

    # ── top-level task loop ──────────────────────────────────────

    def do_task(self, task: str, progress_callback=None,
                history: list | None = None, approved_plan: dict | None = None) -> str:
        """Watch the screen and drive it step by step until the task is done.

        Destructive steps ALWAYS pause for a fresh confirmation — there is no
        blanket auto-approve. When the user confirms, `resume()` re-enters here
        with the one `approved_plan` to execute; the loop then continues in
        gated mode, so the NEXT destructive step pauses again rather than the
        whole remainder running unconfirmed.
        """
        if not self.available:
            return "Screen control needs PyAutoGUI, which isn't available."
        if progress_callback:
            self.progress_callback = progress_callback

        block = self._safety_block(task)
        if block:
            return block

        history = list(history) if history else []
        if approved_plan is None:
            self._emit(f"👁  Starting on-screen task: {task}")
        for step in range(_MAX_STEPS):
            # The just-approved destructive plan executes once, WITHOUT re-gating
            # (the user explicitly confirmed exactly it); then we fall back to the
            # normal gated loop for everything after it.
            if approved_plan is not None:
                plan = approved_plan
                approved_plan = None
                for a in plan.get("actions", []):
                    desc = a.get("label") or a.get("type")
                    self._emit(f"Step {step+1}: {self._execute_action(a)}")
                    history.append(desc)
                time.sleep(0.6)
                continue

            plan = self._ask_vision(task, history)
            if plan.get("done"):
                reason = plan.get("reason", "task complete")
                self._emit(f"✅ {reason}")
                log_task("vision_control", task[:100], result=reason)
                return f"Done — {reason}."

            actions = plan.get("actions", [])
            if not actions:
                return "I couldn't determine a next step, so I stopped."

            # Re-arm a fresh confirmation at EVERY destructive step. The pending
            # plan is stored so resume() can execute exactly it (and only it).
            if any(self._is_destructive(a) for a in actions):
                labels = ", ".join(x.get("label") or x.get("type") for x in actions)
                self._pending = {"task": task, "history": list(history), "plan": plan}
                return (
                    f"Next I'd: {labels}. That changes something — confirm to let "
                    f"me continue (say 'go ahead', 'approved', or 'i approve'), or "
                    f"'stop'."
                )

            for a in actions:
                desc = a.get("label") or a.get("type")
                self._emit(f"Step {step+1}: {self._execute_action(a)}")
                history.append(desc)
            time.sleep(0.6)

        return (
            f"I worked through {_MAX_STEPS} steps on '{task}' and stopped to avoid "
            f"running away. Tell me to continue if it's not finished."
        )

    def resume(self, progress_callback=None) -> str | None:
        """Resume a paused destructive task: execute ONLY the one approved plan,
        then continue in gated mode so the next destructive step re-pauses. No
        blanket auto-approve of the rest of the sequence."""
        if not self._pending:
            return None
        pending = self._pending
        self._pending = None
        return self.do_task(
            pending["task"],
            progress_callback=progress_callback,
            history=pending.get("history", []),
            approved_plan=pending.get("plan"),
        )

    def cancel(self) -> str:
        self._pending = None
        return "Cancelled the on-screen task."


# ── Voice/web command router ─────────────────────────────────────

_TRIGGERS = [
    "do this on my screen", "do that on my screen", "on my screen",
    "handle this for me", "fill this out", "click", "do this for me",
    "take over my screen", "control my screen", "operate my screen",
]


def route_vision_command(command: str, vision: "VisionControl",
                         progress_callback=None) -> str | None:
    if vision is None:
        return None
    if progress_callback:
        vision.progress_callback = progress_callback
    lower = command.lower().strip()

    # NOTE: resume/cancel of a paused destructive step is NO LONGER handled here.
    # When do_task pauses, _handle_vision arms the shared pending-action gate
    # (kind="vision_resume"), which intercepts the confirm/cancel with a STRICT
    # phrase + TTL before routing ever reaches this function. The old loose
    # bare-"yes"/"continue"/"proceed" resume here was the top finding (S8 #1).

    if not any(t in lower for t in _TRIGGERS):
        return None

    # Strip the trigger phrasing to recover the actual task.
    task = command
    for p in ["do this on my screen", "do that on my screen", "handle this for me",
              "do this for me", "take over my screen", "control my screen",
              "operate my screen", "on my screen", "for me"]:
        task = re.sub(re.escape(p), "", task, flags=re.IGNORECASE)
    task = re.sub(r"^\s*(jarvis|please|can you|could you|i want you to|go|and)\s+",
                  "", task.strip(), flags=re.IGNORECASE).strip(" ,.")

    if not task or len(task) < 3:
        return "What do you want me to do on your screen?"
    return vision.do_task(task, progress_callback=progress_callback)
