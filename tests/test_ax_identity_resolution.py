"""Identity resolution prerequisites for the replay resolver (Item 17, Piece E).

Two fixes, both driven by findings measured live in
docs/ax-replay-resolver-findings.md:

  1. find_by_label could not match AXIdentifier at all, so the one field capture
     reliably obtained was unsearchable by every existing finder.
  2. get_app served a DEAD pid after an app quit+relaunch inside a long-lived
     process, making every tree-walk primitive return nothing with no error.

The staleness tests here are pure — they drive the resolution logic with fake
NSRunningApplication objects, because the real scenario needs a real app to die.
The live reproduction is scripts/probe_replay_resolver.py; see the report.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from tools.accessibility_control import AccessibilityControl

pytest.importorskip("ApplicationServices", reason="macOS AX bindings required")


class _FakeApp:
    """Stands in for NSRunningApplication."""

    def __init__(self, name, pid, bundle="com.example.app", terminated=False):
        self._name, self._pid, self._bundle = name, pid, bundle
        self._terminated = terminated

    def localizedName(self):
        return self._name

    def processIdentifier(self):
        return self._pid

    def bundleIdentifier(self):
        return self._bundle

    def isTerminated(self):
        return self._terminated


# ── 1. AXIdentifier matching ────────────────────────────────────────────────

class _Ctl(AccessibilityControl):
    """AccessibilityControl with the AX reads faked out, so the MATCH RULE can be
    tested without a live screen."""

    def __init__(self, elements):
        super().__init__()
        self._els = elements

    def _walk(self, element, predicate, results, counter, first_only):
        for el in self._els:
            if predicate(el):
                results.append(el)
                if first_only:
                    return

    def _attr(self, element, name):
        return element.get({"AXTitle": "title", "AXDescription": "desc",
                            "AXValue": "value", "AXIdentifier": "identifier"}
                           .get(name, name))

    def _role(self, element):
        return element.get("role", "")


def _find(elements, label):
    ctl = _Ctl(elements)
    return ctl.find_by_label(object(), label)


def test_identifier_matches_exactly():
    """The real captured step from the findings pass: a TextEdit click whose only
    enrichment was identifier='First Text View'."""
    el = {"role": "AXTextArea", "identifier": "First Text View"}
    assert _find([el], "First Text View") is el


def test_identifier_match_is_case_insensitive():
    el = {"role": "AXTextArea", "identifier": "First Text View"}
    assert _find([el], "first text view") is el


def test_identifier_match_is_exact_not_substring():
    """Deliberate asymmetry. Identifiers are frequently AppKit's auto-generated
    `_NS:<digits>` nib artifacts, so substring-matching them would let a short
    label collide with unrelated controls and silently widen every existing
    caller's match set."""
    el = {"role": "AXButton", "identifier": "_NS:41"}
    assert _find([el], "41") is None
    assert _find([el], "_NS:4") is None
    assert _find([el], "_NS:41") is el


def test_partial_identifier_does_not_match():
    el = {"role": "AXTextArea", "identifier": "First Text View"}
    assert _find([el], "First Text") is None


def test_title_substring_matching_is_unchanged():
    """Regression guard: the existing displayed-text behaviour must not narrow."""
    el = {"role": "AXButton", "title": "Reply All"}
    assert _find([el], "reply") is el


def test_description_and_value_matching_are_unchanged():
    desc = {"role": "AXButton", "desc": "Close the window"}
    val = {"role": "AXStaticText", "value": "Inbox (12)"}
    assert _find([desc], "close") is desc
    assert _find([val], "inbox") is val


def test_identifier_match_wins_when_the_element_has_no_text():
    """The realistic shape: capture stores an identifier for an element whose
    title is empty, which is exactly why title-only matching failed."""
    el = {"role": "AXTextArea", "identifier": "First Text View", "title": ""}
    assert _find([el], "First Text View") is el


def test_empty_identifier_is_not_matched_by_an_empty_label():
    el = {"role": "AXGroup", "identifier": "", "title": ""}
    assert _find([el], "") is None


# ── 2. pid liveness / cache staleness ───────────────────────────────────────

def _patch_bundle_lookup(monkeypatch, result):
    """Swap AppKit.NSRunningApplication for a plain fake.

    _live_instance imports NSRunningApplication inside the function, so replacing
    the module attribute is enough. Patching the real ObjC classmethod in place
    is not possible and breaks monkeypatch teardown."""
    import AppKit

    class _FakeNSRA:
        @staticmethod
        def runningApplicationsWithBundleIdentifier_(bid):
            return result

    monkeypatch.setattr(AppKit, "NSRunningApplication", _FakeNSRA)


def test_live_instance_replaces_a_dead_pid(monkeypatch):
    """The findings-pass scenario: the cached list serves the pid of a process
    that is gone, while the bundle lookup answers live."""
    stale, live = _FakeApp("TextEdit", 111), _FakeApp("TextEdit", 222)
    monkeypatch.setattr(AccessibilityControl, "_pid_alive",
                        staticmethod(lambda pid: pid == 222))
    _patch_bundle_lookup(monkeypatch, [stale, live])
    assert AccessibilityControl._live_instance(stale) is live


def test_live_instance_ignores_isterminated(monkeypatch):
    """isTerminated() was measured returning False for an entry whose process was
    long gone, so it must not be what decides liveness."""
    stale = _FakeApp("TextEdit", 111, terminated=False)   # lies
    live = _FakeApp("TextEdit", 222, terminated=False)
    monkeypatch.setattr(AccessibilityControl, "_pid_alive",
                        staticmethod(lambda pid: pid == 222))
    _patch_bundle_lookup(monkeypatch, [stale, live])
    assert AccessibilityControl._live_instance(stale).processIdentifier() == 222


def test_live_instance_pins_to_the_same_pid_when_it_is_alive(monkeypatch):
    """Repeat lookups of a multi-instance app must stay on one process."""
    a, b = _FakeApp("App", 111), _FakeApp("App", 222)
    monkeypatch.setattr(AccessibilityControl, "_pid_alive",
                        staticmethod(lambda pid: True))
    _patch_bundle_lookup(monkeypatch, [b, a])
    assert AccessibilityControl._live_instance(a) is a


def test_live_instance_falls_back_to_the_original_on_an_empty_lookup(monkeypatch):
    """A stale handle still beats none — every AX call it feeds already degrades
    to 'nothing found'."""
    stale = _FakeApp("App", 111)
    monkeypatch.setattr(AccessibilityControl, "_pid_alive",
                        staticmethod(lambda pid: False))
    _patch_bundle_lookup(monkeypatch, [])
    assert AccessibilityControl._live_instance(stale) is stale


def test_running_app_spins_the_runloop_when_the_app_was_never_seen(monkeypatch):
    """Case 2: an app launched after this process started is absent from the
    cached list ENTIRELY, so there is no bundle id to re-resolve with. Only a
    runloop spin surfaces it — and it must be paid on the miss path only."""
    seen, spun = [], []
    live = _FakeApp("TextEdit", 222)

    def match(name):
        # Absent on the first look, present after the spin.
        return live if spun else None

    monkeypatch.setattr(AccessibilityControl, "_match_running_app",
                        staticmethod(match))
    monkeypatch.setattr(AccessibilityControl, "_spin_runloop",
                        staticmethod(lambda *a: spun.append(1)))
    monkeypatch.setattr(AccessibilityControl, "_live_instance",
                        staticmethod(lambda a: a))
    monkeypatch.setattr(AccessibilityControl, "_pid_alive",
                        staticmethod(lambda pid: True))
    assert AccessibilityControl._running_app("TextEdit") is live
    assert len(spun) == 1


def test_running_app_does_not_spin_when_the_cache_is_healthy(monkeypatch):
    """The spin costs ~50ms. The common path must never pay it."""
    spun = []
    live = _FakeApp("TextEdit", 222)
    monkeypatch.setattr(AccessibilityControl, "_match_running_app",
                        staticmethod(lambda name: live))
    monkeypatch.setattr(AccessibilityControl, "_spin_runloop",
                        staticmethod(lambda *a: spun.append(1)))
    monkeypatch.setattr(AccessibilityControl, "_live_instance",
                        staticmethod(lambda a: a))
    monkeypatch.setattr(AccessibilityControl, "_pid_alive",
                        staticmethod(lambda pid: True))
    assert AccessibilityControl._running_app("TextEdit") is live
    assert spun == []


def test_running_app_respins_when_resolution_still_yields_a_dead_pid(monkeypatch):
    """Both caches can answer stale if first queried in the gap between the old
    instance dying and the new one registering, and that answer then sticks.
    Measured: this defeated the first version of the fix."""
    spun = []
    dead, live = _FakeApp("TextEdit", 111), _FakeApp("TextEdit", 222)
    monkeypatch.setattr(AccessibilityControl, "_match_running_app",
                        staticmethod(lambda name: live if spun else dead))
    monkeypatch.setattr(AccessibilityControl, "_spin_runloop",
                        staticmethod(lambda *a: spun.append(1)))
    monkeypatch.setattr(AccessibilityControl, "_live_instance",
                        staticmethod(lambda a: a))
    monkeypatch.setattr(AccessibilityControl, "_pid_alive",
                        staticmethod(lambda pid: pid == 222))
    assert AccessibilityControl._running_app("TextEdit") is live
    assert len(spun) == 1


def test_pid_alive_reports_the_current_process_alive():
    import os
    assert AccessibilityControl._pid_alive(os.getpid()) is True


def test_pid_alive_reports_an_impossible_pid_dead():
    assert AccessibilityControl._pid_alive(999_999) is False
