"""Three-tier replay resolution (Item 17, Piece E-B).

The tiers are driven with a fake AccessibilityControl so the CASCADE and the
FAILURE semantics are testable without a live screen. The tiers were exercised
against real apps too — Safari, TextEdit and Chrome — and that run is in the
report; these tests pin the decision logic that run cannot pin deterministically.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from tools.macro_resolver import (
    MacroStepResolver, replay_resolved, _is_volatile_identifier, _MIN_SETTLE,
)


REC_WIN = {"x": 100.0, "y": 100.0, "w": 800.0, "h": 600.0}


class _FakeAC:
    """Stands in for AccessibilityControl."""

    def __init__(self, *, by_identifier=None, by_role=None, frames=None,
                 identities=None, actions=None, click_ok=True,
                 window_frame=(100.0, 100.0, 800.0, 600.0)):
        self._window_frame = list(window_frame) if window_frame else None
        self._by_identifier = by_identifier or {}
        self._by_role = by_role or {}
        self._frames = frames or {}
        self._identities = identities or {}
        self._actions = actions or {}
        self._click_ok = click_ok
        self.clicked = []
        self._pending = None
        self._lock = _NullLock()
        self.gate_calls = []
        self.gate_result = None

    def find_by_label(self, app, label):
        return self._by_identifier.get(label)

    def find_all_elements(self, app, role=None, **kw):
        return list(self._by_role.get(role, []))

    def element_frame(self, el):
        if el == "window":
            return self._window_frame
        return self._frames.get(el)

    def element_identity(self, el):
        return self._identities.get(el, {})

    def _action_names(self, el):
        return self._actions.get(el, [])

    def click(self, el):
        self.clicked.append(el)
        return self._click_ok

    def get_window(self, app):
        return "window"

    def cancel(self):
        self._pending = None

    def _safety_gate(self, label, instruction, approved, pending,
                     resolution_strategy=None):
        self.gate_calls.append((label, resolution_strategy))
        return self.gate_result

    def _activate_app(self, app):
        return True


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# Captured before the autouse fixture below can patch it, so the frontmost
# guard's own tests can exercise the real implementation.
_REAL_ENSURE_FRONTMOST = MacroStepResolver.ensure_frontmost


@pytest.fixture(autouse=True)
def _no_real_frontmost_check(monkeypatch):
    """Every other test drives a fake app that is never frontmost."""
    monkeypatch.setattr(MacroStepResolver, "ensure_frontmost",
                        lambda self, app: None)


def _resolver(ac):
    return MacroStepResolver(ac=ac)


def _step(**kw):
    base = {"type": "click", "button": "left", "x": 500.0, "y": 400.0,
            "app": "TestApp", "delay": 0.0}
    base.update(kw)
    return base


# ── volatile identifiers ────────────────────────────────────────────────────

@pytest.mark.parametrize("ident", [
    "SafariWindow?IsSecure=true&UUID=677D687F-4B12-4C31-9E52-1A2B3C4D5E6F",
    "BrowserView?IsPageLoaded=true&WebViewProcessID=39467",
    "",
])
def test_volatile_identifiers_are_rejected(ident):
    """All three shapes were measured on real apps: a per-window UUID and an
    embedded pid both change on every launch by construction."""
    assert _is_volatile_identifier(ident) is True


@pytest.mark.parametrize("ident", [
    "SidebarButton", "BackButton", "ReloadButton", "First Text View",
    "_NS:41", "TabGroupPickerButton?TabGroup=",
])
def test_stable_identifiers_are_accepted(ident):
    """Real identifiers read off Safari's toolbar and TextEdit's text area."""
    assert _is_volatile_identifier(ident) is False


# ── coordinate rebasing ─────────────────────────────────────────────────────

def test_rebase_follows_a_window_move():
    now = {"x": 300.0, "y": 250.0, "w": 800.0, "h": 600.0}
    assert MacroStepResolver.rebase((500.0, 400.0), REC_WIN, now) == (700.0, 550.0)


def test_rebase_is_identity_when_the_window_has_not_moved():
    assert MacroStepResolver.rebase((500.0, 400.0), REC_WIN, REC_WIN) == (500.0, 400.0)


def test_rebase_never_replays_the_raw_absolute_point():
    """The whole point of the change: the recorded absolute coordinate is only
    ever meaningful relative to the window it was recorded in."""
    now = {"x": 0.0, "y": 0.0, "w": 800.0, "h": 600.0}
    assert MacroStepResolver.rebase((500.0, 400.0), REC_WIN, now) == (400.0, 300.0)


# ── tier 1: identifier ──────────────────────────────────────────────────────

def test_tier1_resolves_by_identifier_and_uses_an_ax_action():
    ac = _FakeAC(by_identifier={"ReloadButton": "el"},
                 identities={"el": {"role": "AXButton", "title": "Reload this page"}},
                 actions={"el": ["AXPress"]})
    res = _resolver(ac).resolve_click(
        _step(role="AXButton", identifier="ReloadButton"), "Safari", REC_WIN, REC_WIN)
    assert res.ok and res.tier == "identifier" and res.use_ax_action
    assert res.label == "Reload this page"


def test_tier1_rejects_a_role_change_under_the_same_identifier():
    ac = _FakeAC(by_identifier={"thing": "el"},
                 identities={"el": {"role": "AXMenuItem"}},
                 actions={"el": ["AXPress"]})
    res = _resolver(ac).resolve_click(
        _step(role="AXButton", identifier="thing"), "App", REC_WIN, REC_WIN)
    assert not res.ok
    assert "role changed" in res.attempts[0].reason


def test_tier1_skips_a_volatile_identifier_without_walking_the_tree():
    ac = _FakeAC(by_identifier={"x?UUID=677D687F-4B12-4C31-9E52-1A2B3C4D5E6F": "el"})
    res = _resolver(ac).resolve_click(
        _step(role="AXWindow",
              identifier="x?UUID=677D687F-4B12-4C31-9E52-1A2B3C4D5E6F"),
        "Safari", REC_WIN, REC_WIN)
    assert "volatile" in res.attempts[0].reason


# ── tier 2: frame ───────────────────────────────────────────────────────────

def test_tier2_clicks_the_recorded_offset_inside_the_live_frame():
    """The measured case that motivates this tier: TextEdit's text area exposes
    only AXShowMenu, so it cannot be AX-pressed, and the recorded click set a
    caret position that only an offset can reproduce."""
    ac = _FakeAC(by_identifier={"First Text View": "el"},
                 identities={"el": {"role": "AXTextArea"}},
                 actions={"el": ["AXShowMenu"]},
                 frames={"el": [200.0, 300.0, 400.0, 200.0]})
    res = _resolver(ac).resolve_click(
        _step(role="AXTextArea", identifier="First Text View",
              frame=[100.0, 100.0, 400.0, 200.0], frame_offset=[0.5, 0.25]),
        "TextEdit", REC_WIN, REC_WIN)
    assert res.ok and res.tier == "frame" and not res.use_ax_action
    # 200 + 0.5*400 = 400,  300 + 0.25*200 = 350
    assert res.point == (400.0, 350.0)


def test_tier2_reuses_the_element_tier1_already_found():
    """No second tree walk when the identifier already resolved the element and
    only its actuation was the problem."""
    ac = _FakeAC(by_identifier={"id": "el"},
                 identities={"el": {"role": "AXTextArea"}},
                 actions={"el": []},
                 frames={"el": [100.0, 100.0, 200.0, 100.0]},
                 by_role={})            # a tree walk would find nothing
    res = _resolver(ac).resolve_click(
        _step(role="AXTextArea", identifier="id",
              frame=[100.0, 100.0, 200.0, 100.0], frame_offset=[0.5, 0.5]),
        "App", REC_WIN, REC_WIN)
    assert res.ok and res.tier == "frame" and res.element == "el"


def test_tier2_finds_by_role_and_picks_the_nearest_frame():
    ac = _FakeAC(by_role={"AXStaticText": ["far", "near"]},
                 frames={"far": [600.0, 500.0, 60.0, 20.0],
                         "near": [152.0, 202.0, 60.0, 20.0]},
                 identities={"near": {"role": "AXStaticText"}})
    now = {"x": 150.0, "y": 150.0, "w": 800.0, "h": 600.0}
    res = _resolver(ac).resolve_click(
        _step(role="AXStaticText", frame=[100.0, 150.0, 60.0, 20.0],
              frame_offset=[0.5, 0.5]),
        "Safari", REC_WIN, now)
    assert res.ok and res.tier == "frame" and res.element == "near"


def test_tier2_rejects_a_candidate_outside_the_tolerance():
    ac = _FakeAC(by_role={"AXStaticText": ["drifted"]},
                 frames={"drifted": [400.0, 400.0, 60.0, 20.0]})
    res = _resolver(ac).resolve_click(
        _step(role="AXStaticText", frame=[100.0, 100.0, 60.0, 20.0],
              frame_offset=[0.5, 0.5], x=130.0, y=110.0),
        "App", REC_WIN, REC_WIN)
    assert not res.ok or res.tier != "frame"
    assert any("from where the recorded one should be" in a.reason
               for a in res.attempts)


def test_tier2_ignores_candidates_outside_the_current_window():
    """"Within current window bounds" is a real filter, not decoration — the tree
    walk reaches the menu bar, which is nowhere near the window."""
    ac = _FakeAC(by_role={"AXButton": ["menubar_item"]},
                 frames={"menubar_item": [10.0, 0.0, 34.0, 33.0]})
    res = _resolver(ac).resolve_click(
        _step(role="AXButton", frame=[150.0, 150.0, 34.0, 33.0],
              frame_offset=[0.5, 0.5]),
        "App", REC_WIN, REC_WIN)
    assert not any(a.tier == "frame" and a.ok for a in res.attempts)


# ── tier 3: coordinate + role check ─────────────────────────────────────────

def test_tier3_resolves_when_the_role_matches(monkeypatch):
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: "AXCell"))
    ac = _FakeAC()
    now = {"x": 200.0, "y": 200.0, "w": 800.0, "h": 600.0}
    res = _resolver(ac).resolve_click(_step(role="AXCell"), "App", REC_WIN, now)
    assert res.ok and res.tier == "coordinate"
    assert res.point == (600.0, 500.0)


def test_tier3_fails_on_a_role_mismatch(monkeypatch):
    """Findings measured this comparison churning across three roles right after
    a click, so a mismatch is a failure rather than a warning — and the settle
    below is what makes that safe to insist on."""
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: "AXGroup"))
    res = _resolver(_FakeAC()).resolve_click(
        _step(role="AXToolbar"), "Safari", REC_WIN, REC_WIN)
    assert not res.ok
    assert "role mismatch" in res.attempts[-1].reason


def test_tier3_fails_when_nothing_resolves_at_the_point(monkeypatch):
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: None))
    res = _resolver(_FakeAC()).resolve_click(
        _step(role="AXButton"), "App", REC_WIN, REC_WIN)
    assert not res.ok


def test_a_step_with_no_role_resolves_unverified(monkeypatch):
    """A macro recorded before enrichment, or with JARVIS_MACRO_AX_ENRICH=0, has
    no role to contradict. Failing it outright would make every such macro
    unreplayable; it resolves unverified and the gate then demands approval."""
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: "AXTextArea"))
    res = _resolver(_FakeAC()).resolve_click(_step(), "TextEdit", REC_WIN, REC_WIN)
    assert res.ok and res.tier == "coordinate"
    assert "unverified" in res.attempts[-1].reason


def test_settle_tops_up_a_short_recorded_delay(monkeypatch):
    slept = []
    monkeypatch.setattr("tools.macro_resolver.time.sleep", lambda s: slept.append(s))
    MacroStepResolver._settle({"delay": 0.05})
    assert slept and abs(slept[0] - (_MIN_SETTLE - 0.05)) < 1e-9


def test_settle_costs_nothing_when_the_recorded_delay_is_long_enough(monkeypatch):
    slept = []
    monkeypatch.setattr("tools.macro_resolver.time.sleep", lambda s: slept.append(s))
    MacroStepResolver._settle({"delay": 2.0})
    assert slept == []


# ── the safety gate ─────────────────────────────────────────────────────────

def _one_click_macro(**kw):
    return [_step(**kw)]


def test_coordinate_tier_is_gated_by_strategy(monkeypatch):
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: "AXCell"))
    ac = _FakeAC()
    ac.gate_result = "needs approval"
    out = replay_resolved(_one_click_macro(role="AXCell"), "App", REC_WIN,
                          resolver=_resolver(ac))
    assert not out.ok and out.needs_coordinate_approval
    assert ac.gate_calls[-1][1] == "coordinate"
    assert ac.clicked == []


def test_identifier_tier_uses_the_existing_gate_behaviour():
    ac = _FakeAC(by_identifier={"SendButton": "el"},
                 identities={"el": {"role": "AXButton", "title": "Send"}},
                 actions={"el": ["AXPress"]})
    replay_resolved(_one_click_macro(role="AXButton", identifier="SendButton"),
                    "Mail", REC_WIN, resolver=_resolver(ac))
    label, strategy = ac.gate_calls[-1]
    assert strategy == "identifier"
    # The live label reaches the gate, so is_destructive can actually see it —
    # which it never could on a coordinate-only step.
    assert label == "Send"


def test_approval_downgrades_the_strategy_but_keeps_the_destructive_check(monkeypatch):
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: "AXButton"))
    ac = _FakeAC()
    replay_resolved(_one_click_macro(role="AXButton"), "App", REC_WIN,
                    resolver=_resolver(ac), coordinate_approved=True)
    assert ac.gate_calls[-1][1] is None   # strategy waived, gate still called


def test_a_gated_step_leaves_no_armed_pending_action(monkeypatch):
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: "AXCell"))
    ac = _FakeAC()
    ac.gate_result = "needs approval"
    ac._pending = {"stale": True}
    replay_resolved(_one_click_macro(role="AXCell"), "App", REC_WIN,
                    resolver=_resolver(ac))
    assert ac._pending is None


# ── failure semantics ───────────────────────────────────────────────────────

def test_replay_aborts_on_the_first_unresolved_step(monkeypatch):
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: "AXGroup"))
    ac = _FakeAC(by_identifier={"ok": "el"},
                 identities={"el": {"role": "AXButton", "title": "Fine"}},
                 actions={"el": ["AXPress"]})
    events = [
        _step(role="AXButton", identifier="ok"),      # resolves
        _step(role="AXToolbar"),                      # role mismatch -> abort
        _step(role="AXButton", identifier="ok"),      # must never run
    ]
    out = replay_resolved(events, "App", REC_WIN, resolver=_resolver(ac))
    assert not out.ok
    assert out.failed_index == 1 and out.completed == 1
    assert len(ac.clicked) == 1          # the third step never fired


def test_abort_message_names_the_step_and_every_tier_reason(monkeypatch):
    monkeypatch.setattr(MacroStepResolver, "_hit_test_role",
                        staticmethod(lambda p: "AXGroup"))
    out = replay_resolved([_step(role="AXToolbar")], "Safari", REC_WIN,
                          resolver=_resolver(_FakeAC()))
    assert "step 1 of 1" in out.message
    assert "identifier:" in out.message
    assert "frame:" in out.message
    assert "coordinate:" in out.message
    assert "role mismatch" in out.message


def test_non_click_steps_are_replayed_through_the_injected_player():
    played = []
    events = [{"type": "key", "key": "a", "mods": [], "delay": 0.0}]
    out = replay_resolved(events, "App", REC_WIN, resolver=_resolver(_FakeAC()),
                          play_input=lambda s: played.append(s) or None)
    assert out.ok and played == events


def test_a_failing_non_click_step_also_aborts():
    events = [{"type": "key", "key": "a", "mods": [], "delay": 0.0},
              {"type": "key", "key": "b", "mods": [], "delay": 0.0}]
    out = replay_resolved(events, "App", REC_WIN, resolver=_resolver(_FakeAC()),
                          play_input=lambda s: "keyboard exploded")
    assert not out.ok and out.failed_index == 0


def test_an_unreadable_window_aborts_rather_than_clicking_blind(monkeypatch):
    ac = _FakeAC()
    r = _resolver(ac)
    monkeypatch.setattr(r, "current_window_bounds", lambda app: None)
    out = replay_resolved([_step(role="AXButton")], "App", REC_WIN, resolver=r)
    assert not out.ok
    assert "window" in out.message
    assert ac.clicked == []


def test_a_successful_run_reports_the_tiers_it_used():
    ac = _FakeAC(by_identifier={"a": "el"},
                 identities={"el": {"role": "AXButton", "title": "Go"}},
                 actions={"el": ["AXPress"]})
    out = replay_resolved([_step(role="AXButton", identifier="a"),
                           _step(role="AXButton", identifier="a")],
                          "App", REC_WIN, resolver=_resolver(ac))
    assert out.ok and out.tiers == {"identifier": 2} and out.completed == 2


# ── the frontmost guard ─────────────────────────────────────────────────────
# Legacy replay raised the recorded app once, at the start. A macro spanning
# apps, or an app that lost focus mid-replay, then landed clicks in whatever was
# in front. A geometry or coordinate click has to own the point it hits.

def test_frontmost_guard_passes_when_the_app_is_already_in_front(monkeypatch):
    r = MacroStepResolver(ac=_FakeAC())
    monkeypatch.setattr(MacroStepResolver, "_frontmost_name",
                        staticmethod(lambda: "Safari"))
    assert _REAL_ENSURE_FRONTMOST(r, "Safari") is None


def test_frontmost_guard_activates_then_rechecks(monkeypatch):
    r = MacroStepResolver(ac=_FakeAC())
    seq = iter(["Finder", "Safari"])
    monkeypatch.setattr(MacroStepResolver, "_frontmost_name",
                        staticmethod(lambda: next(seq)))
    monkeypatch.setattr("tools.macro_resolver.time.sleep", lambda s: None)
    assert _REAL_ENSURE_FRONTMOST(r, "Safari") is None


def test_frontmost_guard_reports_when_the_app_will_not_come_forward(monkeypatch):
    r = MacroStepResolver(ac=_FakeAC())
    monkeypatch.setattr(MacroStepResolver, "_frontmost_name",
                        staticmethod(lambda: "Finder"))
    monkeypatch.setattr("tools.macro_resolver.time.sleep", lambda s: None)
    msg = _REAL_ENSURE_FRONTMOST(r, "Safari")
    assert msg and "wrong app" in msg


def test_frontmost_guard_does_not_invent_a_failure_when_it_cannot_tell(monkeypatch):
    r = MacroStepResolver(ac=_FakeAC())
    monkeypatch.setattr(MacroStepResolver, "_frontmost_name",
                        staticmethod(lambda: None))
    assert _REAL_ENSURE_FRONTMOST(r, "Safari") is None


# ── the second confirmation for coordinate-only steps ───────────────────────
# The first confirm authorises replaying this macro. It does not authorise
# clicking at a point nobody could verify, so that needs its own approval — and
# it goes through the SAME strict-phrase gate rather than a new channel.

class _FakeOutcome:
    def __init__(self, needs):
        self.needs_coordinate_approval = needs


class _FakeRecorder:
    def __init__(self, needs_approval):
        self._needs = needs_approval
        self.calls = []
        self.last_replay_outcome = None

    def replay(self, name, progress_callback=None, coordinate_approved=False):
        self.calls.append(coordinate_approved)
        # Approval satisfies the gate, so the second run does not ask again.
        needs = self._needs and not coordinate_approved
        self.last_replay_outcome = _FakeOutcome(needs)
        return "Stopped." if needs else "Ran it."


class _FakeVA:
    def __init__(self, recorder):
        self.macro_recorder = recorder
        self.staged = []

    def _emit_ui(self, who, msg):
        pass

    def _stage_pending_action(self, pending):
        self.staged.append(pending)
        return True


def _exec(va, pending):
    from voice.voice_assistant import VoiceAssistant
    return VoiceAssistant._exec_macro_replay(va, pending)


def test_a_coordinate_gated_replay_arms_a_second_approval():
    va = _FakeVA(_FakeRecorder(needs_approval=True))
    out = _exec(va, {"kind": "macro_replay", "name": "m"})
    assert va.staged == [{"kind": "macro_replay", "name": "m",
                          "coordinate_approved": True}]
    assert "go ahead" in out


def test_the_second_confirm_runs_with_coordinate_approval():
    rec = _FakeRecorder(needs_approval=True)
    va = _FakeVA(rec)
    _exec(va, {"kind": "macro_replay", "name": "m"})
    out = _exec(va, va.staged[0])
    assert rec.calls == [False, True]
    assert out == "Ran it."
    assert len(va.staged) == 1          # no second re-stage


def test_a_clean_replay_never_arms_an_extra_approval():
    va = _FakeVA(_FakeRecorder(needs_approval=False))
    out = _exec(va, {"kind": "macro_replay", "name": "m"})
    assert va.staged == [] and out == "Ran it."
