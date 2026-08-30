#!/usr/bin/env python3
"""Item 17 Piece E: can anything in the codebase turn a captured step into a click?

Findings probe for docs/ax-replay-resolver-findings.md. Read-only with respect to
the repo; it records and then deletes one scratch macro, and every synthetic click
lands in a scratch TextEdit document (clicking a text area is inert). Aborts if
TextEdit is not frontmost, so clicks can never land in another app — the same
guard scripts/spike_ax_hittest.py uses.

Sections:
  1. What does a REAL captured macro contain? (drives the real MacroRecorder)
  2. Do the existing primitives resolve it? (find_by_label / click / _safety_gate)
  3. The two surprises, confirmed: the NSWorkspace pid cache, and whether
     hit-test at one point is actually unstable or was only reading app state.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from AppKit import NSWorkspace
from ApplicationServices import (
    AXUIElementCreateApplication, AXUIElementCreateSystemWide,
    AXUIElementCopyElementAtPosition, AXUIElementCopyAttributeValue,
    AXUIElementCopyActionNames, AXValueGetValue, AXValueGetType,
    kAXErrorSuccess, kAXValueCGPointType, kAXValueCGSizeType)

from tools import macro_recorder as mr
from tools.accessibility_control import AccessibilityControl
from tools.mac_control_safety import is_destructive, safety_block

SW = AXUIElementCreateSystemWide()
DOC = "/tmp/axreplay probe.txt"
NAME = "__probe_replay_findings"


def attr(el, name):
    try:
        err, v = AXUIElementCopyAttributeValue(el, name, None)
        return v if err == kAXErrorSuccess else None
    except Exception:
        return None


def unwrap(v):
    if v is None:
        return None
    t = AXValueGetType(v)
    if t == kAXValueCGPointType:
        ok, p = AXValueGetValue(v, kAXValueCGPointType, None)
        return (p.x, p.y) if ok else None
    if t == kAXValueCGSizeType:
        ok, s = AXValueGetValue(v, kAXValueCGSizeType, None)
        return (s.width, s.height) if ok else None
    return None


def actions(el):
    try:
        err, n = AXUIElementCopyActionNames(el, None)
        return [str(a) for a in (n or [])] if err == kAXErrorSuccess else []
    except Exception:
        return []


def hit(x, y):
    err, el = AXUIElementCopyElementAtPosition(SW, float(x), float(y), None)
    return None if err != kAXErrorSuccess or el is None else el


def describe(el):
    if el is None:
        return "None"
    return (f"role={attr(el, 'AXRole')!s} id={attr(el, 'AXIdentifier')!s} "
            f"title={attr(el, 'AXTitle')!s} pos={unwrap(attr(el, 'AXPosition'))} "
            f"size={unwrap(attr(el, 'AXSize'))} actions={actions(el)}")


def front_window_bounds(pid):
    app = AXUIElementCreateApplication(pid)
    win = attr(app, "AXMainWindow") or attr(app, "AXFocusedWindow")
    if win is None:
        wins = attr(app, "AXWindows") or []
        win = wins[0] if wins else None
    p, s = unwrap(attr(win, "AXPosition")), unwrap(attr(win, "AXSize"))
    return (p[0], p[1], s[0], s[1]) if p and s else None


def open_textedit():
    Path(DOC).touch()
    subprocess.run(["open", "-a", "TextEdit", DOC], capture_output=True)
    time.sleep(2.5)
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app.localizedName() != "TextEdit":
        raise SystemExit(f"ABORT: TextEdit not frontmost ({app.localizedName()!r}); "
                         f"refusing to synthesize clicks into another app")
    return app.processIdentifier()


def textedit_pids():
    r = subprocess.run(["pgrep", "-x", "TextEdit"], capture_output=True, text=True)
    real = [int(p) for p in r.stdout.split()]
    ns = [a.processIdentifier() for a in
          NSWorkspace.sharedWorkspace().runningApplications()
          if (a.localizedName() or "") == "TextEdit"]
    return real, ns


# ── 1. what a real capture contains ─────────────────────────────────────────

def section1():
    print("\n=== 1. WHAT A REAL CAPTURED MACRO CONTAINS ===")
    pid = open_textedit()
    wb = front_window_bounds(pid)
    print("front-window bounds (AX):", wb)
    print("_window_bounds() (System Events — what the recorder stores):",
          mr._window_bounds("TextEdit"))
    x, y, w, h = wb

    rec = mr.MacroRecorder()
    print("recorder.available:", rec.available)
    print(rec.start_recording())
    time.sleep(0.8)

    import pyautogui
    for px, py in [(x + w * 0.5, y + h * 0.5),
                   (x + w * 0.25, y + h * 0.35),
                   (x + 40, y + 12)]:
        pyautogui.click(px, py)
        time.sleep(0.25)
    time.sleep(0.8)
    print(rec.stop_recording(NAME))

    macro = rec._load(NAME)
    print("\nSTORED ROW:", {k: macro[k] for k in
                            ("name", "app_context", "event_count", "window_bounds")})
    events = json.loads(macro["events"])
    print("STORED EVENTS (verbatim):")
    print(json.dumps(events, indent=2))
    print("\nabsolute vs window-relative:")
    for e in events:
        if e.get("type") == "click":
            print(f"  abs=({e['x']},{e['y']})  rel=({e['x'] - x:.0f},{e['y'] - y:.0f})"
                  f"  frac=({(e['x'] - x) / w:.3f},{(e['y'] - y) / h:.3f})")
    print(rec.delete_macro(NAME))


# ── 2. do the existing primitives resolve it? ───────────────────────────────

def section2():
    print("\n=== 2. DO THE EXISTING PRIMITIVES RESOLVE IT? ===")
    ac = AccessibilityControl()
    print("AX available:", ac.available, "| is_stale:", ac.is_stale)
    open_textedit()

    print("\n[identifier is unsearchable]")
    print("  find_by_label('First Text View') ->",
          describe(ac.find_by_label("TextEdit", "First Text View")))
    els = ac.find_all_elements("TextEdit", role="AXTextArea")
    print(f"  find_all_elements(role='AXTextArea') -> {len(els)}: "
          f"{describe(els[0]) if els else '-'}")

    print("\n[no window scoping — find_by_label reaches the menu bar]")
    print("  find_by_label('Bold') ->", describe(ac.find_by_label("TextEdit", "Bold")))

    print("\n[a found element may still be unclickable]")
    if els:
        print("  ac.click(AXTextArea) ->", ac.click(els[0]))

    print("\n[reading needs no focus]")
    # `open -a Finder` alone often leaves TextEdit frontmost (Finder may have no
    # window to raise). Open a real window so the backgrounding actually happens.
    subprocess.run(["open", "-a", "Finder", str(Path.home())], capture_output=True)
    time.sleep(1.5)
    front = NSWorkspace.sharedWorkspace().frontmostApplication().localizedName()
    print("  frontmost:", front,
          "" if front != "TextEdit" else "  ← NOT backgrounded; result below is not a valid test")
    print("  find_by_label('Bold') backgrounded ->",
          ac.find_by_label("TextEdit", "Bold") is not None)
    print("  hit-test (474,282) backgrounded ->", describe(hit(474, 282)))

    print("\n[_safety_gate on macro-shaped input]")
    print("  is_destructive('')         =", is_destructive(""))
    print("  safety_block('')           =", safety_block(""))
    print("  is_destructive('AXButton') =", is_destructive("AXButton"))
    pend = {"app": "TextEdit", "action": "click", "target": "",
            "text": "", "menu": "", "item": ""}
    print("  gate(label='', instruction='') ->", ac._safety_gate("", "", False, pend))
    print("  gate(label='Send')             ->",
          ac._safety_gate("Send", "", False, dict(pend, target="Send")))
    ac.cancel()


# ── 3. the two surprises, confirmed ─────────────────────────────────────────

def section3():
    print("\n=== 3. PID CACHE + HIT-TEST STABILITY ===")
    ac = AccessibilityControl()
    open_textedit()
    print("[pid cache] fresh    pgrep=%s NSWorkspace=%s" % textedit_pids())
    print("[pid cache] fresh    find_all_elements(AXTextArea) =",
          len(ac.find_all_elements("TextEdit", role="AXTextArea")))

    subprocess.run(["osascript", "-e", 'tell application "TextEdit" to quit'],
                   capture_output=True)
    time.sleep(2.0)
    subprocess.run(["open", "-a", "TextEdit", DOC], capture_output=True)
    time.sleep(3.0)
    real, ns = textedit_pids()
    print("[pid cache] relaunch pgrep=%s NSWorkspace=%s STALE=%s" % (real, ns, real != ns))
    print("[pid cache] relaunch find_all_elements(AXTextArea) =",
          len(ac.find_all_elements("TextEdit", role="AXTextArea")))
    print("[pid cache] relaunch find_by_label('Bold') =",
          ac.find_by_label("TextEdit", "Bold") is not None)
    print("[pid cache] relaunch hit-test (474,282) ->", describe(hit(474, 282)))
    time.sleep(2.0)
    real2, ns2 = textedit_pids()
    print("[pid cache] +2s      pgrep=%s NSWorkspace=%s STALE=%s" % (real2, ns2, real2 != ns2))
    print("[pid cache] +2s      FRESH AccessibilityControl find_all_elements =",
          len(AccessibilityControl().find_all_elements("TextEdit", role="AXTextArea")))

    print("\n[hit-test at one untouched point, 10 samples over 3s]")
    for i in range(10):
        el = hit(186, 83)
        print(f"   {i} {attr(el, 'AXRole') if el else 'MISS'}")
        time.sleep(0.3)


if __name__ == "__main__":
    section1()
    section2()
    section3()
