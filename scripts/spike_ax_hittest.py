#!/usr/bin/env python3
"""SPIKE (Item 17, Piece D): cost of AXUIElementCopyElementAtPosition.

The question this answers: can learn-by-demonstration capture enrich a click with
its AX element (role/title/identifier) SYNCHRONOUSLY inside the CGEventTap
callback, or must the raw event be stored first and enriched on a background
thread? A tap callback that takes too long is disabled by the OS with
kCGEventTapDisabledByTimeout, which would silently stop capture mid-recording.

Two phases, because they answer different halves of it:
  1. The primitive in isolation, sampled over a grid inside each app's front
     window. Cheap, large N, no clicking.
  2. The same work inside a REAL listen-only tap callback, driven by synthetic
     clicks into a scratch TextEdit document. This is the number that matters —
     phase 1 systematically understates it (see docs/ax-hittest-spike.md).

Nothing here is wired into tools/macro_recorder.py. Re-run it after an OS update
before trusting the recommendation.

Usage:  ./.venv/bin/python3 scripts/spike_ax_hittest.py [--phase 1|2|all]
"""
import argparse
import statistics
import subprocess
import threading
import time

import Quartz
from AppKit import NSWorkspace
from ApplicationServices import (
    AXUIElementCreateSystemWide,
    AXUIElementCopyElementAtPosition,
    AXUIElementCopyAttributeValue,
    kAXErrorSuccess,
)

SYSTEM_WIDE = AXUIElementCreateSystemWide()
ATTRS = ("AXRole", "AXTitle", "AXIdentifier")
TIMEOUT_EVT = int(Quartz.kCGEventTapDisabledByTimeout)
USERINPUT_EVT = int(Quartz.kCGEventTapDisabledByUserInput)

# Apps sampled in phase 1: native AppKit, WebKit, Chromium, and two Electron
# apps. Missing ones are skipped, not fatal.
PHASE1_APPS = ["Finder", "Safari", "Google Chrome", "Code", "Spotify",
               "System Settings"]


def enrich(x: float, y: float):
    """Hit-test (x, y) and read the attributes capture would actually want.

    Times the attribute reads too — a bare hit-test that returns an element you
    then have to interrogate is not the real cost.
    """
    err, el = AXUIElementCopyElementAtPosition(SYSTEM_WIDE, float(x), float(y), None)
    if err != kAXErrorSuccess or el is None:
        return None
    out = {}
    for attr in ATTRS:
        e2, val = AXUIElementCopyAttributeValue(el, attr, None)
        out[attr] = str(val) if e2 == kAXErrorSuccess and val is not None else None
    return out


def front_window_bounds(pid: int):
    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly
        | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    ) or []
    for w in windows:
        # Layer 0 is the normal window layer — skip menu bars and overlays.
        if w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowLayer", 1) == 0:
            b = w["kCGWindowBounds"]
            return b["X"], b["Y"], b["Width"], b["Height"]
    return None


def raise_app(name: str, wait: float = 8.0):
    """Launch/raise `name`, returning its pid once it has an on-screen window."""
    subprocess.run(["open", "-a", name], capture_output=True)
    deadline = time.time() + wait
    while time.time() < deadline:
        for a in NSWorkspace.sharedWorkspace().runningApplications():
            if a.localizedName() == name:
                a.activateWithOptions_(1 << 1)  # IgnoringOtherApps
                pid = a.processIdentifier()
                if front_window_bounds(pid):
                    return pid
        time.sleep(0.4)
    return None


def summarize(samples):
    s = sorted(samples)
    return statistics.median(s), s[max(0, int(0.95 * len(s)) - 1)], s[-1]


def phase1(grid: int = 11):
    print("=== PHASE 1: primitive in isolation (no clicking) ===")
    results = {}
    for app in PHASE1_APPS:
        pid = raise_app(app)
        if pid is None:
            print(f"{app:22s} unavailable (no on-screen window)")
            continue
        time.sleep(1.0)
        bounds = front_window_bounds(pid)
        if not bounds:
            print(f"{app:22s} no on-screen window")
            continue
        x, y, w, h = bounds
        times, resolved = [], 0
        for i in range(grid):
            for j in range(grid):
                # Inset 12% so we stay off the window edge and its shadow.
                px = x + w * (0.12 + 0.76 * i / (grid - 1))
                py = y + h * (0.12 + 0.76 * j / (grid - 1))
                t0 = time.perf_counter()
                info = enrich(px, py)
                times.append((time.perf_counter() - t0) * 1000.0)
                resolved += bool(info)
        p50, p95, mx = summarize(times)
        warm = sorted(times[1:]) or times
        print(f"{app:22s} n={len(times):3d}  p50={p50:6.2f}ms  p95={p95:6.2f}ms  "
              f"max={mx:7.2f}ms  cold_first={times[0]:7.2f}ms  "
              f"warm_max={warm[-1]:6.2f}ms  resolved={resolved}/{len(times)}")
        results[app] = times
    pooled = [v for ts in results.values() for v in ts]
    if pooled:
        p50, p95, mx = summarize(pooled)
        print(f"\nPOOLED n={len(pooled)}  p50={p50:.2f}ms  p95={p95:.2f}ms  max={mx:.2f}ms")
    return results


def _tap_run(label: str, do_enrich: bool, clicks: int = 30):
    """One tap run against a scratch TextEdit doc. Clicking a text area is inert."""
    durations, disabled, state, loop = [], [], {}, {}

    def callback(proxy, etype, event, refcon):
        if etype in (TIMEOUT_EVT, USERINPUT_EVT):
            disabled.append(int(etype))
            Quartz.CGEventTapEnable(state["tap"], True)  # re-arm and continue
            return event
        t0 = time.perf_counter()
        if do_enrich:
            loc = Quartz.CGEventGetLocation(event)
            enrich(loc.x, loc.y)
        durations.append((time.perf_counter() - t0) * 1000.0)
        return event

    tap = Quartz.CGEventTapCreate(
        Quartz.kCGSessionEventTap, Quartz.kCGHeadInsertEventTap,
        Quartz.kCGEventTapOptionListenOnly,
        Quartz.CGEventMaskBit(Quartz.kCGEventLeftMouseDown), callback, None)
    if not tap:
        raise SystemExit("could not create event tap — check Accessibility access")
    state["tap"] = tap

    def run_loop():
        src = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
        loop["ref"] = Quartz.CFRunLoopGetCurrent()
        Quartz.CFRunLoopAddSource(loop["ref"], src, Quartz.kCFRunLoopCommonModes)
        Quartz.CGEventTapEnable(tap, True)
        Quartz.CFRunLoopRun()

    threading.Thread(target=run_loop, daemon=True).start()
    time.sleep(0.8)

    import pyautogui
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app.localizedName() != "TextEdit":
        raise SystemExit(f"ABORT: TextEdit not frontmost ({app.localizedName()!r}); "
                         f"refusing to synthesize clicks into another app")
    x, y, w, h = front_window_bounds(app.processIdentifier())
    for i in range(clicks):
        pyautogui.click(x + w * (0.25 + 0.5 * (i % 5) / 4),
                        y + h * (0.30 + 0.4 * (i // 5) / 5))
        time.sleep(0.09)
    time.sleep(1.0)
    Quartz.CGEventTapEnable(tap, False)
    if loop.get("ref"):
        Quartz.CFRunLoopStop(loop["ref"])

    p50, p95, mx = summarize(durations)
    kinds = {("TIMEOUT" if d == TIMEOUT_EVT else "USER_INPUT"): disabled.count(d)
             for d in set(disabled)}
    warm_max = max(durations[1:]) if len(durations) > 1 else durations[0]
    print(f"[{label}] n={len(durations)}  p50={p50:6.2f}ms  p95={p95:6.2f}ms  "
          f"max={mx:7.2f}ms  cold={durations[0]:7.2f}ms  warm_max={warm_max:6.2f}ms")
    print(f"        tap-disable events: {kinds or 'none'}")
    return durations


def phase2():
    """A/B/A/B with the order deliberately alternated.

    A single ordering cannot distinguish "enrichment disabled the tap" from "the
    first run after the focus transition did" — alternating does.
    """
    print("\n=== PHASE 2: enrichment INSIDE a real tap callback ===")
    print(f"constants: DisabledByTimeout={TIMEOUT_EVT}  "
          f"DisabledByUserInput={USERINPUT_EVT}")
    scratch = "/tmp/ax spike scratch.txt"
    with open(scratch, "w") as fh:
        fh.write("scratch\n" * 40)
    subprocess.run(["open", "-a", "TextEdit", scratch], check=True)
    time.sleep(3.0)
    try:
        for label, do in [("B1 control      ", False), ("A1 enrich       ", True),
                          ("A2 enrich       ", True), ("B2 control      ", False)]:
            _tap_run(label, do)
            time.sleep(1.5)
    finally:
        subprocess.run(["osascript", "-e",
                        'tell application "TextEdit" to close every document saving no'],
                       capture_output=True)
        subprocess.run(["osascript", "-e", 'tell application "TextEdit" to quit'],
                       capture_output=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["1", "2", "all"], default="all")
    args = ap.parse_args()
    if args.phase in ("1", "all"):
        phase1()
    if args.phase in ("2", "all"):
        phase2()
