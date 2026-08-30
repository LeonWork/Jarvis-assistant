"""
JARVIS UNIFIED CONTROL AGENT  —  do(goal)

The spine of "control anything on the Mac without recoding a feature every time."

Instead of keyword-matching a request to a hand-written handler, this hands the model
a small set of GENERAL verbs (open app, run AppleScript/JXA, run a Shortcut, click,
type, read the accessibility tree, drive the screen with vision, run shell) and lets
it COMPOSE them in a tool-use loop to satisfy whatever was asked — including tasks no
one ever wrote code for.

The verbs are deliberately chosen to blanket every control layer of macOS:
  • scriptable apps        → run_applescript / run_jxa
  • accessibility tree     → ui_action / ax_read   (any native/Electron app)
  • anything visible       → vision_task           (sandboxed apps, games, custom UIs)
  • OS / files / settings  → run_shell, open_app, keystroke
  • the Shortcuts universe → run_shortcut          (HomeKit, iPhone, 3rd-party apps)

Because almost every "new feature" is just a new COMBINATION of these verbs, this
loop removes the need to write a new route_*_command() for each new capability.

Safety: shell and AppleScript are screened by a danger heuristic. Anything flagged
destructive routes through `confirm_callback` (if provided) or is refused. Everything
reversible runs autonomously so the loop can actually finish a task.

Reuses the existing singletons from web/server.py (MacAgent, MacController,
AccessibilityControl, VisionControl) — it does not re-implement control, it routes to
the primitives you already built.
"""

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from core.api_client import call_model
from config.config import MODEL_COMPLEX, MODEL_SIMPLE
from memory.memory import log_task
from core.turn_taint import TurnTaint, fides_check
from core.output_firewall import firewall_tool_output
from core import langfuse_tracing  # observability-only ui_action tier telemetry (P4)
from tools.mac_control_safety import is_destructive, safety_block
from tools.control_verification import VerificationTracker
from tools.control_trajectory_store import ControlTrajectoryStore

_MAX_STEPS = 16          # tool-use rounds before we force a stop
_MODEL = MODEL_COMPLEX   # planning + composition wants the strong model

# Prefix of the string _native_ui_action returns when the bridge itself errors
# (down/unreachable mid-action). The STALE bridge tier keys off this to fall
# through cleanly to vision instead of surfacing a dead bridge error as a result.
_BRIDGE_FAIL_PREFIX = "Native Mac Bridge action failed"

# Coarse substrings that mark a targeting result as an inability/failure, for the
# best-effort success flag in ui_action telemetry (P4). A gated (approval-pending)
# result is NOT a failure — it's recorded on its own `gated` dimension instead.
_UI_ACTION_FAIL_MARKERS = (
    "isn't available", "not available", "i can't", "couldn't", "can't read",
    "failed", "error", "unknown verb",
)
# Historical dependency-injection seam retained for offline safety tests. The
# object it points to is the GPT-primary shared facade, despite the old name.
call_claude = call_model


# ── Safety heuristics ────────────────────────────────────────────────────────
# Patterns that can destroy data, escalate privilege, or be irreversible. These
# never auto-run: they go through confirm_callback or are refused.
_DANGEROUS_SHELL = re.compile(
    r"""(?xi)
    \brm\s+-[a-z]*[rf]          |  # rm -rf / rm -f
    \bsudo\b                    |
    \bdd\b                      |
    \bmkfs\b                    |
    \b(shutdown|reboot|halt)\b  |
    \bkillall\b                 |
    >\s*/dev/r?disk             |  # writing to a raw disk device (NOT /dev/null)
    \bdiskutil\s+(erase|partition|reformat) |
    \bchmod\s+-R\b              |
    \bchown\s+-R\b              |
    :\(\)\s*\{                  |  # fork bomb
    \bcurl\b.*\|\s*(sh|bash|zsh) |  # curl | sh
    \bgit\s+push\b              |  # pushing is outward-facing
    \bdefaults\s+delete\b
    """
)
# AppleScript verbs that delete/move/empty things.
_DANGEROUS_APPLESCRIPT = re.compile(
    r"(?i)\b(delete|empty trash|erase|move .* to trash|quit application|restart|shut down)\b"
)


def _is_dangerous_shell(cmd: str) -> bool:
    return bool(_DANGEROUS_SHELL.search(cmd or ""))


def _is_dangerous_applescript(script: str) -> bool:
    return bool(_DANGEROUS_APPLESCRIPT.search(script or ""))


# ── Tool schemas exposed to Claude ───────────────────────────────────────────
TOOLS = [
    {
        "name": "open_app",
        "description": "Launch or focus a macOS application by name (e.g. 'Safari', 'Notes', 'Cursor').",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "run_applescript",
        "description": (
            "Run an AppleScript and return its output. Use for ANY app with a scripting "
            "dictionary (Mail, Notes, Music, Finder, Safari, Reminders, System Events, etc.). "
            "This is the fastest, most reliable way to drive scriptable apps and the OS."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"script": {"type": "string", "description": "Full AppleScript source."}},
            "required": ["script"],
        },
    },
    {
        "name": "run_jxa",
        "description": "Run JavaScript for Automation (JXA). Same reach as AppleScript with JS syntax.",
        "input_schema": {
            "type": "object",
            "properties": {"script": {"type": "string"}},
            "required": ["script"],
        },
    },
    {
        "name": "run_shortcut",
        "description": (
            "Run an Apple Shortcut by name, optionally with text input. Shortcuts expose "
            "HomeKit, the iPhone, and thousands of third-party app actions. Call list_shortcuts "
            "first if unsure of the exact name."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "input": {"type": "string", "description": "Optional text passed to the shortcut."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "list_shortcuts",
        "description": "List every installed Apple Shortcut by name.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "ui_action",
        "description": (
            "THE DEFAULT verb to click/type/act on a specific app's UI. Give a natural-language "
            "instruction (e.g. app_name='Slack', instruction='click the search box and type hello'). "
            "Tries the fast, precise Accessibility path first (native AND Electron apps — Cursor, "
            "VS Code, Discord, Notion, Arc) and automatically falls back to vision when the app "
            "exposes no usable AX tree or the target isn't in it. Handles the vast majority of UI "
            "control on its own — reach for vision_task ONLY for pure-pixel content (games, canvas, "
            "video) that exposes no UI tree at all."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string"},
                "instruction": {"type": "string"},
            },
            "required": ["app_name", "instruction"],
        },
    },
    {
        "name": "ax_read",
        "description": "Read an app's on-screen UI elements (buttons, fields, text) via the Accessibility tree. Use to inspect state or verify a result.",
        "input_schema": {
            "type": "object",
            "properties": {"app_name": {"type": "string"}},
            "required": ["app_name"],
        },
    },
    {
        "name": "native_ui_snapshot",
        "description": (
            "Read a native/Electron app through the signed Jarvis Mac Bridge. Returns semantic "
            "UI elements with handles and supported actions. An alternate path to ax_read (e.g. "
            "when the in-process AX tree is unavailable) — not the default; prefer ax_read/ui_action "
            "for routine control. Bridge actions are safety-gated the same way as the ui_action path."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string"},
                "max_nodes": {"type": "integer", "default": 500},
            },
        },
    },
    {
        "name": "native_ui_action",
        "description": "Act on a handle returned by native_ui_snapshot: press, focus, open, confirm, or set_value.",
        "input_schema": {
            "type": "object",
            "properties": {
                "handle": {"type": "string"},
                "action": {"type": "string", "enum": ["press", "focus", "open", "confirm", "set_value"]},
                "value": {"type": "string"},
            },
            "required": ["handle", "action"],
        },
    },
    {
        "name": "vision_task",
        "description": (
            "EXPLICIT visual-only escape hatch, powered by GPT-first Computer Use: screenshots the "
            "screen and clicks/types step by step to accomplish a task on pure-pixel content that "
            "exposes no Accessibility tree — sandboxed apps, games, canvas/video UIs. Slower and less "
            "precise than ui_action; use it ONLY when ui_action can't reach the target (ui_action "
            "already falls back to this driver automatically for normal apps)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"task": {"type": "string"}},
            "required": ["task"],
        },
    },
    {
        "name": "type_text",
        "description": "Type text via the keyboard into whatever is focused.",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "press_key",
        "description": "Press a key or combo, e.g. 'enter', 'esc', 'cmd+t', 'cmd+shift+4'.",
        "input_schema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "describe_screen",
        "description": "Ask GPT-first vision what is currently on screen. Use to VERIFY an action achieved the goal.",
        "input_schema": {
            "type": "object",
            "properties": {"question": {"type": "string", "default": "What is on the screen right now?"}},
        },
    },
    {
        "name": "apply_layout",
        "description": (
            "Restore a saved window layout by name (e.g. 'coding', 'focus', 'gaming'). This is the "
            "ONLY correct way to arrange windows for a named layout — it launches any closed apps, "
            "waits for their windows, restores Safari tabs, and positions every window from the saved "
            "definition. NEVER hand-write AppleScript to move windows for a layout; call this instead "
            "so re-saved layouts and cold-start apps are handled."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Layout name, e.g. 'coding'."}},
            "required": ["name"],
        },
    },
    {
        "name": "run_shell",
        "description": (
            "Run a shell command from the home directory and return stdout/stderr. Use for files, "
            "system state, `defaults`, `open`, anything CLI. Destructive commands require confirmation."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
    {
        "name": "run_skill",
        "description": (
            "Run a previously-learned skill by name (see the SKILLS list in the system prompt). "
            "Pass any required params as `args`. Prefer this over re-deriving a task you've done before."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "args": {"type": "object", "description": "Param name → value, e.g. {\"level\": \"30\"}."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "save_skill",
        "description": (
            "Save a reusable recipe so you never have to re-derive this task. Use AFTER you've "
            "confirmed a multi-step task works. Put {{param}} placeholders in the body for the parts "
            "that vary (e.g. a name, a level, a message). kind is one of: applescript, jxa, shell, shortcut."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string", "description": "One line: what it does and when to use it."},
                "kind": {"type": "string", "enum": ["applescript", "jxa", "shell", "shortcut"]},
                "body": {"type": "string", "description": "The script/command/shortcut-name, with {{param}} placeholders."},
            },
            "required": ["name", "description", "kind", "body"],
        },
    },
]


_PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "control_agent.txt"
_SYSTEM = _PROMPT_PATH.read_text(encoding="utf-8").strip()


class ControlAgent:
    """Unified do(goal) loop over the existing Mac-control primitives."""

    def __init__(self, mac=None, mac_controller=None, accessibility=None, vision=None,
                 trajectory_store=None):
        # Reuse server.py's singletons; lazily build any that weren't passed.
        self.mac = mac
        self.mac_controller = mac_controller
        self.accessibility = accessibility
        self.vision = vision
        self.progress_callback = None
        # Voice and web share this instance.  Its pending description and progress
        # callback are per-run mutable state, so serialize goals rather than letting
        # simultaneous callers cross-wire approvals or UI updates.
        self._run_lock = threading.RLock()
        # Set by do() when a risky action is blocked for lack of approval, so the
        # caller (server.py) can ask the user and re-enter with approve_risky=True.
        # Single-user assumption (one Jarvis, one operator) — same as the rest of the app.
        self.pending_desc = None
        self.last_run_receipt = None
        # handle → node dict from the most recent native_ui_snapshot, so the Mac
        # Bridge action gate (P3a) can resolve the LABEL an opaque handle points
        # at and reuse the same mac_control_safety predicates the AX path uses.
        self._bridge_nodes: dict = {}
        try:
            self.trajectory_store = (
                None if trajectory_store is False
                else trajectory_store if trajectory_store is not None
                else ControlTrajectoryStore()
            )
        except Exception as e:
            print(f"⚠️  Control trajectory store unavailable: {e}")
            self.trajectory_store = None
        try:
            from tools.mac_bridge_client import MacBridgeClient
            self.bridge = MacBridgeClient()
        except Exception:
            self.bridge = None
        try:
            from tools.skill_library import SkillLibrary
            self.skills = SkillLibrary()
        except Exception as e:
            print(f"⚠️  Skill library unavailable: {e}")
            self.skills = None
        print("🧠 Control agent online — unified do(goal) loop")

    # ── progress streaming (mirrors vision/accessibility handlers) ──
    def _emit(self, msg: str):
        if self.progress_callback:
            try:
                self.progress_callback(msg)
            except Exception:
                pass
        print(f"[CTRL] {msg}")

    # ── lazy singletons ──
    def _ensure_controller(self):
        if self.mac_controller is None:
            from agents.mac_controller import MacController
            self.mac_controller = MacController()
        return self.mac_controller

    def _ensure_accessibility(self):
        if self.accessibility is None:
            from tools.accessibility_control import AccessibilityControl
            # Share the agent's unified vision driver so perform_action's deep
            # fallback and the ui_action router's trigger-1 fallback are the SAME
            # instance. `self.vision` may be None here (web-only lazy path) — then
            # AccessibilityControl lazily builds the same unified driver itself, so
            # the driver TYPE is consistent either way. We don't force-create the
            # driver here (AX may satisfy the action and never need vision).
            self.accessibility = AccessibilityControl(vision=self.vision)
        elif self.vision is not None and getattr(self.accessibility, "_vision", None) is None:
            # A pre-wired AccessibilityControl (voice/server) without a vision driver
            # yet — hand it the agent's shared instance so both fallbacks converge.
            self.accessibility._vision = self.vision
        return self.accessibility

    def _ensure_vision(self):
        # Unified vision driver: prefer the GPT-first native Computer Use loop
        # (tools/computer_use_control.py), fall back to the legacy coordinate-guessing
        # VisionControl. Same do_task()/resume()/cancel() interface either way — this
        # mirrors how voice_assistant selects va.vision_control, so the control agent
        # and the voice path share one universal screen driver instead of two.
        if self.vision is None:
            try:
                from tools.computer_use_control import ComputerUseControl
                self.vision = ComputerUseControl()
            except Exception as e:
                print(f"[CTRL] Computer Use unavailable ({e}); using legacy VisionControl")
                from tools.vision_control import VisionControl
                self.vision = VisionControl()
        return self.vision

    def _ensure_mac_automations(self):
        # The single robust window-layout seam (readiness polling, auto-launch,
        # Safari tab restore, cold-start). Reuse the engine attached to self.mac
        # if it exposes apply_layout; otherwise build one — it's stateless over the
        # shared jarvis.db, so a second instance is safe.
        engine = getattr(self, "_mac_automations", None)
        if engine is None:
            engine = getattr(self.mac, "mac_automations", None)
            if not hasattr(engine, "apply_layout"):
                from tools.mac_automations import MacAutomationEngine
                engine = MacAutomationEngine()
            self._mac_automations = engine
        return engine

    # ── primitive implementations ──
    def _apply_layout(self, name: str) -> str:
        return self._ensure_mac_automations().apply_layout(name)

    def _open_app(self, name: str) -> str:
        if self.mac:
            return self.mac.open_app(name)
        subprocess.Popen(["open", "-a", name])
        return f"Opened {name}."

    def _run_applescript(self, script: str, approve_risky: bool = False) -> str:
        if _is_dangerous_applescript(script):
            if not self._approve(f"Run AppleScript that may delete/quit/restart:\n{script[:300]}", approve_risky):
                return "BLOCKED pending your approval: this AppleScript looks destructive (delete/quit/restart)."
        try:
            r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=30)
            out = (r.stdout or r.stderr or "").strip()
            return out if out else "Done (no output)."
        except subprocess.TimeoutExpired:
            return "AppleScript timed out."
        except Exception as e:
            return f"AppleScript error: {e}"

    def _run_jxa(self, script: str) -> str:
        try:
            r = subprocess.run(["osascript", "-l", "JavaScript", "-e", script],
                               capture_output=True, text=True, timeout=30)
            out = (r.stdout or r.stderr or "").strip()
            return out if out else "Done (no output)."
        except Exception as e:
            return f"JXA error: {e}"

    def _list_shortcuts(self) -> str:
        try:
            r = subprocess.run(["shortcuts", "list"], capture_output=True, text=True, timeout=15)
            names = (r.stdout or "").strip()
            return names if names else "No shortcuts installed."
        except FileNotFoundError:
            return "The `shortcuts` CLI isn't available on this macOS version."
        except Exception as e:
            return f"Couldn't list shortcuts: {e}"

    def _run_shortcut(self, name: str, text_input: str | None = None) -> str:
        try:
            cmd = ["shortcuts", "run", name]
            if text_input:
                # Pass input via stdin; shortcuts reads it when the shortcut accepts input.
                r = subprocess.run(cmd + ["--input-path", "-"], input=text_input,
                                   capture_output=True, text=True, timeout=60)
            else:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                return f"Shortcut '{name}' failed: {(r.stderr or '').strip()}"
            out = (r.stdout or "").strip()
            return out if out else f"Ran shortcut '{name}'."
        except FileNotFoundError:
            return "The `shortcuts` CLI isn't available on this macOS version."
        except Exception as e:
            return f"Couldn't run shortcut '{name}': {e}"

    def _ui_action(self, app_name: str, instruction: str,
                   approve_risky: bool = False) -> str:
        """Unified AX-first→(bridge if stale)→vision router (P3b + P3c). Ordering:

          1. AX trusted → the hardened perform_action (P0 gate + P2 indexed
             resolution), which itself falls back to vision on an empty/opaque
             tree, an out-of-range index, or no match.
          2. AX unusable but specifically STALE (P1 stale-TCC-cache signature) →
             try the independently-signed Mac Bridge first (P3c). The bridge has
             its OWN TCC grant, so it can survive the exact failure that degraded
             the in-process path. Gated identically via _native_ui_action (P3a).
             If the bridge can't handle it (absent, unreachable, no match, error),
             fall through to vision.
          3. AX genuinely untrusted (never granted, NOT stale) OR any other
             unusable state → skip straight to the unified vision driver, as P3b.
             There's no reason the bridge would succeed if AX was never granted.

        This orchestrates the already-shipped P0/P1/P2/P3a logic; it does not
        duplicate the safety gate, the trust check, or the resolution steps.

        P4: emits one lightweight, fire-and-forget Langfuse event per call tagging
        which tier resolved it, so the AX-hit vs fallback breakdown is measurable."""
        ac = self._ensure_accessibility()
        ac.progress_callback = self.progress_callback
        t0 = time.perf_counter()
        if not ac.available:
            # STALE-only bridge tier: only the stale-cache failure mode justifies
            # the bridge — never a genuinely-untrusted state (is_stale is False
            # for untrusted, so that path still goes straight to vision).
            stale = bool(getattr(ac, "is_stale", False))
            if stale:
                self._emit("Accessibility looks stale — trying the signed Mac Bridge…")
                bridged = self._bridge_ui_action(app_name, instruction, approve_risky)
                if bridged is not None:
                    self._trace_ui_action(app_name, instruction, "bridge_stale", bridged, t0)
                    return bridged
            self._emit("Accessibility unavailable — using vision control.")
            vres = self._vision_task(f"In {app_name}: {instruction}")
            self._trace_ui_action(
                app_name, instruction, "vision", vres, t0,
                vision_reason="stale_bridge_unavailable" if stale else "untrusted")
            return vres
        result = ac.perform_action(app_name, instruction, approved=approve_risky)
        # If the AX gate paused a destructive action, surface it through the
        # control-agent's existing approval gate (pending_desc → the caller asks,
        # then re-enters with approve_risky=True), exactly like run_shell.
        if getattr(ac, "_pending", None) is not None and not approve_risky:
            if self.pending_desc is None:
                self.pending_desc = f"Confirm accessibility action in {app_name}: {instruction}"
        self._trace_ui_action(app_name, instruction, "ax", result, t0,
                              gated=getattr(ac, "_pending", None) is not None)
        return result

    def _trace_ui_action(self, app, instruction, tier, result, t0, *,
                         gated=None, vision_reason=None):
        """Fire-and-forget P4 telemetry for one ui_action call: which tier resolved
        it, whether it was gated, resolution latency, and a coarse success flag.
        Fully swallowed — telemetry can never break or slow the targeting path."""
        try:
            latency = time.perf_counter() - t0
            rstr = result if isinstance(result, str) else ""
            low = rstr.lower()
            if gated is None:
                gated = "pending your approval" in low or "say 'confirm'" in low
            # A gated result is an approval-pending outcome, not a success/failure;
            # leave success unset so it doesn't skew the success rate.
            success = None if gated else not any(m in low for m in _UI_ACTION_FAIL_MARKERS)
            langfuse_tracing.record_ui_action(
                app=app, instruction=instruction, tier=tier, gated=bool(gated),
                latency_s=latency, success=success, detail=rstr[:200],
                vision_reason=vision_reason)
        except Exception:
            pass

    def _ax_read(self, app_name: str) -> str:
        ac = self._ensure_accessibility()
        try:
            return ac.describe_ui(app_name) or f"No accessibility elements readable in {app_name}."
        except Exception as e:
            return f"AX read error: {e}"

    def _native_ui_snapshot(self, app_name: str | None, max_nodes: int = 500) -> str:
        if self.bridge is None:
            return "Native Mac Bridge isn't configured."
        try:
            from tools.mac_bridge_client import summarize_snapshot
            snap = self.bridge.snapshot(app_name, max_nodes=max_nodes)
            self._cache_bridge_nodes(snap)
            return summarize_snapshot(snap)
        except Exception as e:
            return f"Native Mac Bridge snapshot failed: {e}"

    def _cache_bridge_nodes(self, snap: dict) -> None:
        """Index the latest snapshot's nodes by handle so a later action can gate
        off the element's real label. Replaced per snapshot — handles are fresh
        UUIDs each capture, so a stale one is correctly treated as unverified."""
        nodes = (snap or {}).get("nodes") or []
        self._bridge_nodes = {
            n["handle"]: n for n in nodes
            if isinstance(n, dict) and n.get("handle")
        }

    @staticmethod
    def _bridge_label(node: dict | None) -> str:
        """Best human-readable label for a bridge node — the on-screen text the
        safety predicates key off, mirroring the AX path's resolved label."""
        if not node:
            return ""
        for key in ("title", "label", "value"):
            val = node.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return str(node.get("role", "") or "")

    def _bridge_action_risk(self, label: str, entry: str, known: bool) -> str | None:
        """Reason string if this bridge action needs approval, else None. Reuses
        mac_control_safety's shared is_destructive/safety_block (never forks them)
        so the bridge gates identically to the P0 AX path — keyed off the resolved
        element label plus, for text entry, the value being typed."""
        if not known:
            return "act on an unverified Mac Bridge element (no snapshot captured it)"
        if safety_block(label) or safety_block(entry):
            return f"touch a protected context ('{(label or entry).strip()}')"
        if is_destructive(label) or is_destructive(entry):
            return f"perform a state-changing action on '{(label or entry).strip()}'"
        return None

    def _native_ui_action(self, handle: str, action: str, value: str | None = None,
                          approve_risky: bool = False) -> str:
        if self.bridge is None:
            return "Native Mac Bridge isn't configured."
        node = self._bridge_nodes.get(handle)
        label = self._bridge_label(node)
        entry = value or "" if action in ("set_value", "type") else ""
        # Safety parity with the AX path (P0): gate the destructive/protected case
        # through the SAME unified _approve/pending gate as run_shell before the
        # action can reach the bridge. FIDES still layers on top in tainted turns.
        reason = self._bridge_action_risk(label, entry, node is not None)
        if reason and not self._approve(f"Mac Bridge {action}: {reason}", approve_risky):
            return f"BLOCKED pending your approval: I would {reason} via the Mac Bridge."
        try:
            return json.dumps(self.bridge.perform(handle, action, value), ensure_ascii=False)
        except Exception as e:
            return f"{_BRIDGE_FAIL_PREFIX}: {e}"

    def _bridge_ui_action(self, app_name: str, instruction: str,
                          approve_risky: bool = False) -> str | None:
        """P3c: the P1-STALE fallback tier of the ui_action router.

        Tried ONLY when the in-process AX layer is stale (see AccessibilityControl.
        is_stale) — the one failure mode where the independently-signed Mac Bridge,
        with its own TCC grant, can succeed where PyObjC AX currently can't. Reads
        the app through the bridge, has the model resolve the instruction to one
        (handle, action) from that snapshot, and executes it through the SAME
        P3a-gated _native_ui_action (so the destructive-action gate + FIDES still
        apply — this tier creates no ungated path).

        Returns the action result (including a BLOCKED-pending string when the gate
        holds a destructive action), or None to signal "the bridge couldn't handle
        this — fall through to vision": bridge absent/unreachable, an empty snapshot,
        no confident target, or a bridge error mid-action. None never masks a
        gated/successful outcome, so the final vision tier stays the clean fallback."""
        if self.bridge is None:
            return None
        try:
            snap = self.bridge.snapshot(app_name, max_nodes=500)
        except Exception as e:
            self._emit(f"Mac Bridge unreachable ({e}); falling back to vision.")
            return None
        self._cache_bridge_nodes(snap)
        nodes = list(self._bridge_nodes.values())
        if not nodes:
            return None

        # Present only actionable nodes (a handle + at least one action) so the
        # model picks a real target; cap the listing so a huge tree stays cheap.
        listing = "\n".join(
            f"{n['handle']} | {str(n.get('role', '')).replace('AX', '').lower()}: "
            f"{self._bridge_label(n)!r} | actions={','.join(map(str, n.get('actions') or []))}"
            for n in nodes if n.get("actions")
        )[:6000]
        if not listing:
            return None
        prompt = f"""You are Jarvis controlling the macOS app "{app_name}" through the
signed Mac Bridge (Accessibility). Here are its actionable elements — each line is
`handle | role: label | actions=...`:

{listing}

INSTRUCTION: {instruction}

Decide ONE action. Reply ONLY with JSON in this exact shape:
{{"handle": "<the handle of the target element, or ''>",
  "action": "press|focus|open|confirm|set_value|none",
  "value": "<text to type, for set_value only>",
  "reason": "<short>"}}

Pick the handle whose label best matches the instruction. Use "none" with handle
"" if nothing here matches."""
        try:
            resp = call_model(
                messages=[{"role": "user", "content": prompt}],
                system="You output only valid JSON for macOS Mac Bridge actions.",
                model=MODEL_SIMPLE,
                max_tokens=250,
            )
            text_out = next((b.text for b in resp.content if hasattr(b, "text")), "").strip()
            if "```" in text_out:
                text_out = text_out.split("```")[1].replace("json", "").strip()
            plan = json.loads(text_out)
        except Exception as e:
            print(f"[DBG BRIDGE] plan failed: {e}")
            return None

        action = (plan.get("action") or "none").lower()
        handle = plan.get("handle") or ""
        # No confident match, or a hallucinated handle no snapshot captured →
        # don't arm a pointless approval; let vision take over.
        if action == "none" or handle not in self._bridge_nodes:
            return None

        self._emit(f"🌉 Mac Bridge: {action} on {self._bridge_label(self._bridge_nodes[handle])!r}")
        result = self._native_ui_action(handle, action, plan.get("value"), approve_risky)
        # A bridge error mid-action (down/unreachable) is not a real outcome —
        # fall through to vision rather than returning a dead error string.
        if isinstance(result, str) and result.startswith(_BRIDGE_FAIL_PREFIX):
            return None
        return result

    def _vision_task(self, task: str) -> str:
        v = self._ensure_vision()
        if not getattr(v, "available", False):
            return "Vision control isn't available (PyAutoGUI missing)."
        return v.do_task(task, progress_callback=self.progress_callback)

    def _type_text(self, text: str) -> str:
        c = self._ensure_controller()
        return c.type_text(text, confirm=False)

    def _press_key(self, key: str) -> str:
        c = self._ensure_controller()
        return c.press_key(key)

    def _describe_screen(self, question: str) -> str:
        c = self._ensure_controller()
        return c.see_screen(question)

    def _run_shell(self, command: str, approve_risky: bool = False) -> str:
        if _is_dangerous_shell(command):
            if not self._approve(f"Run risky shell command:  {command}", approve_risky):
                return (f"BLOCKED pending your approval: the command `{command}` is flagged "
                        f"as destructive/irreversible.")
        try:
            r = subprocess.run(command, shell=True, capture_output=True, text=True,
                               timeout=45, cwd=str(Path.home()))
            out = (r.stdout or r.stderr or "").strip()
            return out if out else "Done (no output)."
        except subprocess.TimeoutExpired:
            return "Command timed out."
        except Exception as e:
            return f"Shell error: {e}"

    def _approve(self, description: str, approve_risky: bool) -> bool:
        """Approve a risky action. If pre-approved for this run, allow it; otherwise
        record the first blocked description so the caller can ask the user, and refuse."""
        if approve_risky:
            return True
        if self.pending_desc is None:   # keep the FIRST block — the most relevant prompt
            self.pending_desc = description
        self._emit(f"⛔ Needs approval: {description[:120]}")
        return False

    # ── skill verbs ──
    def _run_skill(self, name: str, args: dict | None, approve_risky: bool) -> str:
        if not self.skills:
            return "Skill library isn't available."
        guard = (lambda cmd: self._approve(f"Run risky shell command from skill '{name}':  {cmd}", approve_risky))

        def action_guard(skill: dict, rendered: str, drifted: bool) -> bool:
            # Non-shell skill bodies (applescript/jxa/shortcut) drive osascript /
            # Shortcuts directly, so route them through the SAME unified approval
            # gate as run_shell. A DRIFTED skill (changed since it was saved) never
            # rides the goal's pre-approval — it must be confirmed explicitly.
            desc = f"Run skill '{skill['name']}' ({skill['kind']}):  {rendered[:200]}"
            if drifted:
                return self._approve(
                    f"⚠ Skill '{skill['name']}' CHANGED since it was saved — {desc}",
                    approve_risky=False)
            # Operator allowlist: a skill blessed for its EXACT CURRENT content skips
            # confirmation. is_trusted compares against the LIVE hash, so a tampered body
            # can never ride trust even when drift *logging* is disabled.
            if self.skills.is_trusted(skill):
                return True
            return self._approve(desc, approve_risky)

        return self.skills.run_skill(name, args or {}, shell_guard=guard,
                                     action_guard=action_guard)

    def _save_skill(self, name: str, description: str, kind: str, body: str) -> str:
        if not self.skills:
            return "Skill library isn't available."
        return self.skills.save_skill(name, description, kind, body)

    # ── dispatch ──
    def _dispatch(self, name: str, inp: dict, approve_risky: bool = False) -> str:
        try:
            if name == "open_app":
                return self._open_app(inp["name"])
            if name == "run_applescript":
                return self._run_applescript(inp["script"], approve_risky)
            if name == "run_jxa":
                return self._run_jxa(inp["script"])
            if name == "run_shortcut":
                return self._run_shortcut(inp["name"], inp.get("input"))
            if name == "list_shortcuts":
                return self._list_shortcuts()
            if name == "ui_action":
                return self._ui_action(inp["app_name"], inp["instruction"], approve_risky)
            if name == "ax_read":
                return self._ax_read(inp["app_name"])
            if name == "native_ui_snapshot":
                return self._native_ui_snapshot(inp.get("app_name"), inp.get("max_nodes", 500))
            if name == "native_ui_action":
                return self._native_ui_action(inp["handle"], inp["action"],
                                              inp.get("value"), approve_risky)
            if name == "vision_task":
                return self._vision_task(inp["task"])
            if name == "type_text":
                return self._type_text(inp["text"])
            if name == "press_key":
                return self._press_key(inp["key"])
            if name == "describe_screen":
                return self._describe_screen(inp.get("question", "What is on the screen right now?"))
            if name == "apply_layout":
                return self._apply_layout(inp["name"])
            if name == "run_shell":
                return self._run_shell(inp["command"], approve_risky)
            if name == "run_skill":
                return self._run_skill(inp["name"], inp.get("args"), approve_risky)
            if name == "save_skill":
                return self._save_skill(inp["name"], inp["description"], inp["kind"], inp["body"])
            return f"Unknown verb: {name}"
        except KeyError as e:
            return f"Missing argument {e} for {name}."
        except Exception as e:
            return f"{name} failed: {e}"

    def _system_prompt(self) -> str:
        """Base prompt plus the catalog of skills already learned, so the agent
        reuses them instead of re-deriving."""
        catalog = self.skills.describe_for_prompt() if self.skills else ""
        if catalog:
            return f"{_SYSTEM}\n\nSKILLS you have already learned (call run_skill to reuse):\n{catalog}"
        return _SYSTEM

    # ── the loop ──
    def do(self, goal: str, progress_callback=None, approve_risky: bool = False) -> str:
        """Run one goal at a time across the shared voice/web control surface."""
        with self._run_lock:
            return self._do_locked(goal, progress_callback, approve_risky)

    def _do_locked(self, goal: str, progress_callback=None,
                   approve_risky: bool = False) -> str:
        """Run the tool-use loop until the goal is achieved (or we give up).

        progress_callback(str): stream step updates to the UI/voice.
        approve_risky: when True, destructive shell/AppleScript runs without pausing
        (the operator already approved this exact goal). When False, the first risky
        action is blocked, recorded in self.pending_desc, and the loop reports it so
        the caller can ask the user and re-enter with approve_risky=True.
        """
        if progress_callback:
            self.progress_callback = progress_callback
        self.pending_desc = None   # reset per run (single-operator assumption)
        self.last_run_receipt = None
        self._emit(f"🎯 Goal: {goal}")

        # FIDES turn boundary: one do() run is one turn. Taint accumulates across
        # this run's tool observations (a later step stays tainted by an earlier
        # one) and never resets mid-run.
        turn = TurnTaint()
        verification = VerificationTracker()

        messages = [{"role": "user", "content": f"GOAL: {goal}"}]
        system = self._system_prompt()
        trajectory_id = self._start_trajectory(goal, system)
        last_text = ""

        for step in range(_MAX_STEPS):
            if verification.recovery_exhausted:
                final = verification.exhausted_message()
                self.last_run_receipt = verification.summary()
                self._finish_trajectory(trajectory_id, "failed", final, self.last_run_receipt)
                log_task("control_agent", goal[:120], final[:200], status="failed")
                self._emit("⛔ Recovery budget exhausted")
                return final

            try:
                resp = call_claude(
                    messages=messages,
                    system=system,
                    model=_MODEL,
                    tools=TOOLS,
                    max_tokens=1500,
                )
            except Exception:
                self.last_run_receipt = verification.summary()
                self._finish_trajectory(
                    trajectory_id,
                    "model_error",
                    "The control model failed before the goal could be completed.",
                    self.last_run_receipt,
                )
                raise

            # Collect any text + tool calls from this turn.
            tool_uses = []
            text_parts = []
            for block in resp.content:
                if block.type == "text":
                    text_parts.append(block.text)
                elif block.type == "tool_use":
                    tool_uses.append(block)
            if text_parts:
                last_text = " ".join(t.strip() for t in text_parts if t.strip()).strip() or last_text

            # No tool calls → the model is done; its text is the final answer.
            if resp.stop_reason != "tool_use" or not tool_uses:
                if verification.needs_verification:
                    self._emit("🔎 Read-back required before I can report success")
                    messages.append({"role": "assistant", "content": resp.content})
                    messages.append({"role": "user", "content": verification.reminder()})
                    continue
                if verification.needs_recovery:
                    self._emit("↻ Action failed; switching control strategy")
                    messages.append({"role": "assistant", "content": resp.content})
                    messages.append({"role": "user", "content": verification.recovery_reminder()})
                    continue
                final = last_text or "Done."
                self.last_run_receipt = verification.summary()
                self._finish_trajectory(trajectory_id, "completed", final, self.last_run_receipt)
                log_task("control_agent", goal[:120], final[:200])
                self._emit("✅ Done")
                return final

            # Record the assistant turn verbatim, then run each tool.
            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for tu in tool_uses:
                self._emit(f"▸ {tu.name}({_short_args(tu.input)})")

                # FIDES invariant: if this turn already consumed untrusted content,
                # a destructive/external tool may not fire unless the operator has
                # pre-approved this goal (approve_risky). This ADDS a precondition
                # on top of _dispatch's own _approve gate; it never loosens it.
                decision = fides_check(
                    tu.name, turn, approved=approve_risky,
                    args_text=_short_args(tu.input),
                )
                recovery_blocked = False
                if not decision.allowed:
                    self.pending_desc = decision.reason
                    self._emit(f"⛔ Needs approval (injection guard): {decision.reason[:120]}")
                    out = f"BLOCKED pending your approval (FIDES injection guard): {decision.reason}"
                elif recovery_block := verification.recovery_block_reason(tu.name, tu.input):
                    receipt = verification.record_recovery_block(
                        step=step, tool=tu.name, arguments=tu.input,
                        reason=recovery_block,
                    )
                    out = receipt.result
                    recovery_blocked = True
                    self._emit(f"↪ Blocked repeated failed action: {tu.name}")
                else:
                    out = self._dispatch(tu.name, tu.input, approve_risky)

                # Sanitize before the recovery tracker stores or repeats any
                # failure detail. This keeps prompt-injection text from being
                # copied into a later recovery instruction or final blocker.
                fr = firewall_tool_output(out, source=tu.name, turn=turn)
                if not recovery_blocked:
                    receipt = verification.record(
                        step=step, tool=tu.name, arguments=tu.input,
                        result=fr.clean_text, allowed=decision.allowed,
                    )
                if receipt.failure and receipt.allowed:
                    self._emit(f"↻ {tu.name} failed; recovery required")
                if receipt.observation and not verification.needs_verification:
                    self._emit(f"✓ Read-back captured via {tu.name}")

                results.append({
                    "type": "tool_result",
                    "tool_use_id": tu.id,
                    "content": fr.clean_text[:4000],
                })
            messages.append({"role": "user", "content": results})

        # Ran out of steps.
        self.last_run_receipt = verification.summary()
        final = last_text or "I worked on that but hit my step limit before fully confirming it — want me to keep going?"
        self._finish_trajectory(trajectory_id, "step_limit", final, self.last_run_receipt)
        log_task("control_agent", goal[:120], "step limit reached")
        return final

    def _start_trajectory(self, goal: str, system: str) -> str | None:
        if not self.trajectory_store:
            return None
        try:
            return self.trajectory_store.start(goal, system)
        except Exception as e:
            print(f"⚠️  Could not start control trajectory: {e}")
            return None

    def _finish_trajectory(self, run_id: str | None, status: str, final: str,
                           receipt: dict) -> None:
        if not run_id or not self.trajectory_store:
            return
        try:
            self.trajectory_store.finish(
                run_id, status=status, final_result=final, receipt=receipt,
            )
        except Exception as e:
            print(f"⚠️  Could not finish control trajectory: {e}")


def _short_args(inp: dict) -> str:
    try:
        s = json.dumps(inp, ensure_ascii=False)
    except Exception:
        s = str(inp)
    return s[:80] + ("…" if len(s) > 80 else "")
