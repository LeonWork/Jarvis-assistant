"""
JARVIS MACRO REPLAY RESOLVER

Turns a RECORDED macro step back into a click, locally, with no per-step model
call. Replaces "replay the absolute coordinate and hope" with three ordered
resolution tiers, each of which verifies something before it acts.

Why this is a new module and not an extension of accessibility_control
---------------------------------------------------------------------
`AccessibilityControl.perform_action` plans with `call_model`, and — less
obviously — `_execute_plan` falls back to `vision.do_task()` (a Computer Use
model loop) whenever its element is missing. That miss branch is exactly where a
resolver lands when resolution fails, so reusing it would smuggle a model
round-trip into the one path that must stay local. Measured, not theoretical:
see docs/ax-replay-resolver-findings.md §4.

The three tiers
---------------
1. **identifier** — `find_by_label(app, identifier)`, which matches AXIdentifier
   exactly as of Piece E-A. Actuated with a real AX action when the element
   exposes one.
2. **frame** — re-find the element by role among the candidates inside the
   CURRENT window, pick the one whose live frame best matches where the recorded
   frame should now be, then click at the recorded offset INSIDE that frame.
   This is the tier that matters for controls whose only action is something
   like AXShowMenu: a text area's click sets a caret position, and no AX action
   can express "at this point within you".
3. **coordinate** — window-relative replay of the recorded point, with a live
   hit-test whose role must match what was recorded. Findings measured this
   comparison churning across three different roles in the moments after a
   click, so the hit-test happens only after a settle buffer, and a mismatch
   after that buffer is a resolution FAILURE, not a warning.

Coordinates are re-based on the window's CURRENT origin, never replayed
absolutely, and the recorded `window_bounds` is used only as the origin the
recorded point was relative to — the live bounds are re-read at replay time.

Failure semantics
-----------------
Abort on the first step that no tier can resolve. This is a deliberate change
from `MacroRecorder.replay`'s continue-and-count behaviour: continuing is
defensible when a failed step is an inert click into empty space, but once a
step's TARGET could not be found, every later step is acting on a UI that is not
in the state the recording assumed.
"""

import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

try:
    import pyautogui
    _PYAUTOGUI = True
except Exception:  # pragma: no cover - non-mac / headless
    _PYAUTOGUI = False

try:
    from ApplicationServices import (
        AXUIElementCreateSystemWide,
        AXUIElementCopyElementAtPosition,
        AXUIElementCopyAttributeValue,
        kAXErrorSuccess,
    )
    _AX_SYSTEM_WIDE = AXUIElementCreateSystemWide()
except Exception:  # pragma: no cover - non-mac / no PyObjC
    _AX_SYSTEM_WIDE = None


# The minimum quiet period before a tier-3 hit-test. The recorded inter-step
# delay is the only settle signal a macro carries, but it can be a few tens of
# milliseconds, and the findings pass measured one untouched point resolving
# AXButton -> AXMenuBar -> AXGroup across a single click and escape. 0.35s is the
# same settle mac_automations.apply_layout waits before its AX read-back.
_MIN_SETTLE = 0.35
# Same cap capture applies to recorded delays, so replay can never stall.
_CAP_DELAY = 3.0
# How far a candidate's live frame may sit from where the recorded frame should
# now be, in points, before it stops being considered the same control. Matches
# verify_layout's window tolerance.
_FRAME_TOLERANCE = 20.0


def _resolver_enabled() -> bool:
    return os.getenv("JARVIS_MACRO_RESOLVER", "1").strip() != "0"


def _is_volatile_identifier(ident: str) -> bool:
    """True for identifiers that are guaranteed to differ on the next launch.

    Piece B measured Safari minting `BrowserView?…&WebViewProcessID=39467` and
    `SafariWindow?…&UUID=677D687F-…` — a pid and a per-window UUID, both of which
    change by construction. Matching those wastes a tree walk on every step and,
    worse, can match the WRONG window in a multi-window app.
    """
    low = (ident or "").lower()
    if not low:
        return True
    for marker in ("processid=", "uuid=", "pid=", "-0x"):
        if marker in low:
            return True
    # A bare hex UUID anywhere in the string.
    parts = [p for p in low.replace("?", "&").replace("=", "&").split("&")]
    for p in parts:
        chunk = p.strip()
        if len(chunk) >= 32 and all(c in "0123456789abcdef-" for c in chunk):
            return True
    return False


@dataclass
class TierAttempt:
    tier: str
    ok: bool
    reason: str = ""


@dataclass
class StepResolution:
    """How one step was resolved, and everything needed to explain a failure."""
    ok: bool = False
    tier: str = ""
    point: tuple | None = None          # absolute point to click, if any
    element: object | None = None
    use_ax_action: bool = False
    label: str = ""                     # live on-screen text, for the safety gate
    attempts: list[TierAttempt] = field(default_factory=list)
    reason: str = ""

    def summary(self) -> str:
        return "; ".join(
            f"{a.tier}: {'ok' if a.ok else a.reason or 'no match'}"
            for a in self.attempts) or "no tiers attempted"


class MacroStepResolver:
    """Resolves recorded steps to live targets. Holds no macro state."""

    def __init__(self, ac=None, emit=None):
        # Its OWN AccessibilityControl by default, deliberately. _safety_gate
        # arms `self._pending` on the instance it is called on, and the voice
        # assistant shares one AccessibilityControl across the AX command path;
        # borrowing that instance would let a gated replay step evict a pending
        # AX action the operator was mid-way through confirming.
        if ac is None:
            from tools.accessibility_control import AccessibilityControl
            ac = AccessibilityControl()
        self.ac = ac
        self._emit_cb = emit

    def _emit(self, msg: str):
        if self._emit_cb:
            try:
                self._emit_cb(msg)
            except Exception:
                pass

    # ── geometry ─────────────────────────────────────────────────

    def current_window_bounds(self, app: str) -> dict | None:
        """The app's front-window bounds, read live at replay time.

        AX first (sub-millisecond, and restart-safe as of Piece E-A), falling
        back to the recorder's System Events reader. Never the bounds stored at
        record time — those are the origin the recorded point was relative to,
        not where the window is now."""
        try:
            win = self.ac.get_window(app)
            frame = self.ac.element_frame(win)
            if frame:
                return {"x": frame[0], "y": frame[1], "w": frame[2], "h": frame[3]}
        except Exception as e:
            print(f"[DBG RESOLVER] AX window read failed for {app}: {e}")
        try:
            from tools.macro_recorder import _window_bounds
            return _window_bounds(app)
        except Exception:
            return None

    @staticmethod
    def rebase(point: tuple, rec_win: dict, now_win: dict) -> tuple:
        """Recorded absolute point -> the equivalent point in the window's
        CURRENT position.

        Offset-from-origin, not fractional scaling. Under a pure move (the
        common case) offset is exact, while fractional would be too. Under a
        resize they diverge, and offset is the better bet: real UI does not
        scale proportionally — a toolbar button stays put when a window is
        widened, so fractional would walk the click off it. Where a resize does
        invalidate the offset, tier 3's role check is what catches it.
        """
        dx = point[0] - rec_win["x"]
        dy = point[1] - rec_win["y"]
        return (now_win["x"] + dx, now_win["y"] + dy)

    @staticmethod
    def _frame_distance(a: list, b: list) -> float:
        """Max per-corner deviation between two [x, y, w, h] frames."""
        return max(abs(a[0] - b[0]), abs(a[1] - b[1]),
                   abs(a[2] - b[2]), abs(a[3] - b[3]))

    @staticmethod
    def _inside(frame: list, win: dict, slack: float = 2.0) -> bool:
        cx, cy = frame[0] + frame[2] / 2.0, frame[1] + frame[3] / 2.0
        return (win["x"] - slack <= cx <= win["x"] + win["w"] + slack
                and win["y"] - slack <= cy <= win["y"] + win["h"] + slack)

    # ── tiers ────────────────────────────────────────────────────

    def _tier_identifier(self, step: dict, app: str) -> tuple:
        """(element, reason). Element is None when this tier does not apply."""
        ident = (step.get("identifier") or "").strip()
        if not ident:
            return None, "step has no identifier"
        if _is_volatile_identifier(ident):
            return None, f"identifier {ident[:40]!r} is volatile (pid/UUID)"
        el = self.ac.find_by_label(app, ident)
        if el is None:
            return None, f"no element with identifier {ident[:40]!r}"
        rec_role = (step.get("role") or "").strip()
        live = self.ac.element_identity(el)
        if rec_role and live.get("role") and live["role"] != rec_role:
            return None, (f"identifier matched but role changed "
                          f"({rec_role} -> {live['role']})")
        return el, ""

    def _tier_frame(self, step: dict, app: str, rec_win: dict,
                    now_win: dict, known_element=None) -> tuple:
        """(element, expected_frame, reason)."""
        frame = step.get("frame")
        if not frame or len(frame) != 4:
            return None, None, "step has no recorded frame"
        # Where that frame should be now, given the window moved.
        exp = [now_win["x"] + (frame[0] - rec_win["x"]),
               now_win["y"] + (frame[1] - rec_win["y"]),
               frame[2], frame[3]]
        if known_element is not None:
            return known_element, exp, ""
        role = (step.get("role") or "").strip()
        if not role:
            return None, exp, "step has no recorded role to search by"
        try:
            candidates = self.ac.find_all_elements(app, role=role)
        except Exception as e:
            return None, exp, f"tree walk failed: {e}"
        if not candidates:
            return None, exp, f"no {role} elements in {app}"
        best, best_d = None, None
        for el in candidates:
            f = self.ac.element_frame(el)
            if not f or not self._inside(f, now_win):
                continue
            d = self._frame_distance(f, exp)
            if best_d is None or d < best_d:
                best, best_d = el, d
        if best is None:
            return None, exp, f"no {role} inside the current window"
        if best_d > _FRAME_TOLERANCE:
            return None, exp, (f"closest {role} is {best_d:.0f}pt from where the "
                               f"recorded one should be (tolerance {_FRAME_TOLERANCE:.0f})")
        return best, exp, ""

    def _tier_coordinate(self, step: dict, rec_win: dict, now_win: dict) -> tuple:
        """(point, reason). Hit-tests and compares role; the caller has settled."""
        point = self.rebase((step["x"], step["y"]), rec_win, now_win)
        rec_role = (step.get("role") or "").strip()
        if _AX_SYSTEM_WIDE is None:
            # No AX at all: we cannot verify, so we must not silently click.
            return None, "accessibility unavailable, cannot verify the target"
        live_role = self._hit_test_role(point)
        if live_role is None:
            return None, f"nothing resolves at ({point[0]:.0f},{point[1]:.0f})"
        if not rec_role:
            # Recorded before enrichment existed, or by a capture with
            # JARVIS_MACRO_AX_ENRICH=0. There is no recorded role to contradict,
            # so this is not a mismatch — but nothing verifies it either. It
            # resolves UNVERIFIED and the coordinate gate then demands explicit
            # approval, which is the whole reason that gate exists. Failing here
            # instead would make every pre-enrichment macro unreplayable.
            return point, "unverified: step recorded no role to check against"
        if live_role != rec_role:
            return None, (f"role mismatch at ({point[0]:.0f},{point[1]:.0f}): "
                          f"recorded {rec_role}, found {live_role}")
        return point, ""

    @staticmethod
    def _hit_test_role(point: tuple) -> str | None:
        try:
            err, el = AXUIElementCopyElementAtPosition(
                _AX_SYSTEM_WIDE, float(point[0]), float(point[1]), None)
            if err != kAXErrorSuccess or el is None:
                return None
            e2, role = AXUIElementCopyAttributeValue(el, "AXRole", None)
            if e2 != kAXErrorSuccess or role is None:
                return None
            return str(role)
        except Exception as e:
            print(f"[DBG RESOLVER] hit-test failed: {e}")
            return None

    # ── the resolution cascade ───────────────────────────────────

    def resolve_click(self, step: dict, app: str, rec_win: dict,
                      now_win: dict) -> StepResolution:
        res = StepResolution()
        # Settle before ANY tier reads the tree, not just before the hit-test.
        # Measured: immediately after a window resize, find_all_elements(role=
        # "AXToolbar") returned 0 for a toolbar that was plainly there and that
        # the same query finds once settled. Under abort-on-failure semantics a
        # transient miss like that is a spurious abort, so the quiet period has
        # to cover the tree walk too.
        self._settle(step)

        el, why = self._tier_identifier(step, app)
        res.attempts.append(TierAttempt("identifier", el is not None, why))
        if el is not None:
            ident = self.ac.element_identity(el)
            res.label = ident.get("title") or ident.get("identifier") or ""
            # An element found by name is still only clickable if it exposes a
            # real action. Measured: the recorded AXTextArea's only action is
            # AXShowMenu, so ac.click() returns False on it. When that is the
            # case we keep the element we already found and actuate it through
            # tier 2's geometry instead of re-finding it — which is what tier 2
            # exists for.
            if self._has_press_action(el):
                res.ok, res.tier, res.element, res.use_ax_action = True, "identifier", el, True
                return res
            res.attempts[-1] = TierAttempt(
                "identifier", False,
                "element found but exposes no pressable AX action; "
                "handing it to the frame tier")

        el2, exp, why2 = self._tier_frame(step, app, rec_win, now_win,
                                          known_element=el)
        res.attempts.append(TierAttempt("frame", el2 is not None, why2))
        if el2 is not None:
            live = self.ac.element_frame(el2)
            off = step.get("frame_offset")
            if live and off and len(off) == 2:
                point = (live[0] + off[0] * live[2], live[1] + off[1] * live[3])
                ident = self.ac.element_identity(el2)
                res.label = res.label or ident.get("title") or ident.get("identifier") or ""
                res.ok, res.tier, res.element, res.point = True, "frame", el2, point
                return res
            res.attempts[-1] = TierAttempt(
                "frame", False,
                "element found but the step has no frame offset to click at"
                if live else "element found but its live frame is unreadable")

        point, why3 = self._tier_coordinate(step, rec_win, now_win)
        res.attempts.append(TierAttempt("coordinate", point is not None, why3))
        if point is not None:
            res.ok, res.tier, res.point = True, "coordinate", point
            return res

        res.reason = res.summary()
        return res

    def _has_press_action(self, el) -> bool:
        try:
            with self.ac._lock:
                actions = set(self.ac._action_names(el))
        except Exception:
            return False
        return bool(actions & {"AXPress", "AXPick", "AXConfirm", "AXOpen"})

    @staticmethod
    def _settle(step: dict):
        recorded = min(float(step.get("delay", 0.0) or 0.0), _CAP_DELAY)
        extra = _MIN_SETTLE - recorded
        if extra > 0:
            time.sleep(extra)

    def ensure_frontmost(self, app: str) -> str | None:
        """None when `app` is frontmost (or we can't tell), else why it isn't.

        A geometry or coordinate click assumes the recorded app owns the point it
        is about to hit. Nothing enforced that before: legacy replay raised the
        app once at the start, so a macro spanning apps — or an app that lost
        focus mid-replay — landed clicks in whatever happened to be in front."""
        if not app:
            return None
        name = self._frontmost_name()
        if name is None or name == app:
            return None
        self._emit(f"⚙️  Bringing {app} to the front…")
        try:
            self.ac._activate_app(app)
        except Exception:
            pass
        time.sleep(0.6)
        name = self._frontmost_name()
        if name is None or name == app:
            return None
        return (f"{app} wouldn't come to the front (it's {name or 'unknown'}), so "
                f"a click there would have landed in the wrong app.")

    @staticmethod
    def _frontmost_name() -> str | None:
        """The frontmost app's name, or None when it cannot be determined —
        which callers must treat as "don't invent a failure", not as a mismatch."""
        try:
            from AppKit import NSWorkspace
            front = NSWorkspace.sharedWorkspace().frontmostApplication()
            return (front.localizedName() or "") if front else None
        except Exception:
            return None

    # ── execution ────────────────────────────────────────────────

    def execute(self, res: StepResolution, button: str = "left") -> str | None:
        """Perform the resolved action. None on success, else an error string."""
        try:
            if res.use_ax_action and res.element is not None:
                return None if self.ac.click(res.element) else "AX action failed"
            if res.point is None:
                return "nothing to click"
            if not _PYAUTOGUI:
                return "PyAutoGUI unavailable"
            pyautogui.click(res.point[0], res.point[1], button=button)
            return None
        except Exception as e:
            return str(e)


# ── the resolved replay loop ─────────────────────────────────────

@dataclass
class ReplayOutcome:
    ok: bool
    message: str
    total: int = 0
    completed: int = 0
    failed_index: int | None = None
    needs_coordinate_approval: bool = False
    tiers: dict = field(default_factory=dict)


def replay_resolved(events: list[dict], app: str, rec_win: dict | None,
                    *, resolver: "MacroStepResolver | None" = None,
                    coordinate_approved: bool = False,
                    emit=None, play_input=None) -> ReplayOutcome:
    """Replay `events` through the resolver, aborting on the first unresolved step.

    `play_input` replays the non-click steps (keys, scrolls) — injected so this
    module does not duplicate MacroRecorder._play_one. Those steps have no target
    to resolve: a keystroke goes to whatever is focused.
    """
    resolver = resolver or MacroStepResolver(emit=emit)
    ac = resolver.ac

    def _emit(m):
        if emit:
            try:
                emit(m)
            except Exception:
                pass

    total = len(events)
    tiers: dict = {}
    for i, step in enumerate(events):
        time.sleep(min(float(step.get("delay", 0.1) or 0.0), _CAP_DELAY))

        if step.get("type") != "click":
            err = play_input(step) if play_input else None
            if err:
                return ReplayOutcome(
                    False,
                    f"Stopped at step {i + 1} of {total}: the recorded "
                    f"{step.get('type', 'input')} step failed ({err}).",
                    total, i, i, tiers=tiers)
            continue

        step_app = (step.get("app") or app or "").strip()
        front_err = resolver.ensure_frontmost(step_app)
        if front_err:
            return ReplayOutcome(
                False,
                f"Stopped at step {i + 1} of {total}: {front_err}",
                total, i, i, tiers=tiers)

        now_win = resolver.current_window_bounds(step_app)
        if not now_win:
            return ReplayOutcome(
                False,
                f"Stopped at step {i + 1} of {total}: I couldn't read "
                f"{step_app}'s window, so I had nothing to position the click "
                f"against.",
                total, i, i, tiers=tiers)
        # A macro recorded before window_bounds existed has no origin to rebase
        # from. Assuming the window has not moved is the only honest option, and
        # the tier checks still verify the result.
        base_win = rec_win or now_win

        res = resolver.resolve_click(step, step_app, base_win, now_win)
        if not res.ok:
            return ReplayOutcome(
                False,
                f"Stopped at step {i + 1} of {total} (click in {step_app}). "
                f"I couldn't work out what it should click: {res.summary()}.",
                total, i, i, tiers=tiers)

        gate_label = res.label or (step.get("title") or "")
        strategy = res.tier
        if res.tier == "coordinate" and coordinate_approved:
            # The operator already approved coordinate-only replay for this run.
            # The destructive-label check below still applies.
            strategy = None
        gate = ac._safety_gate(
            gate_label, "", False,
            {"app": step_app, "action": "click", "target": gate_label,
             "text": "", "menu": "", "item": ""},
            resolution_strategy=strategy,
        )
        if gate is not None:
            ac.cancel()  # never leave a half-armed pending action behind
            return ReplayOutcome(
                False,
                f"Stopped at step {i + 1} of {total}. {gate}",
                total, i, i,
                needs_coordinate_approval=(res.tier == "coordinate"
                                           and not coordinate_approved),
                tiers=tiers)

        tiers[res.tier] = tiers.get(res.tier, 0) + 1
        _emit(f"▸ step {i + 1}/{total} via {res.tier}"
              + (f" — {res.label}" if res.label else ""))
        err = resolver.execute(res, button=step.get("button", "left"))
        if err:
            return ReplayOutcome(
                False,
                f"Stopped at step {i + 1} of {total}: resolved the target via "
                f"{res.tier} but the click failed ({err}).",
                total, i, i, tiers=tiers)

    used = ", ".join(f"{n}× {t}" for t, n in tiers.items()) or "no clicks"
    return ReplayOutcome(True, f"Replayed all {total} actions ({used}).",
                         total, total, tiers=tiers)
