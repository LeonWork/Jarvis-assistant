#!/usr/bin/env python3
"""Item 17 Piece B: how stable are AX role/title/identifier across restart / resize / move?

Method: snapshot every element in the app's front window (plus its menu bar) in
deterministic DFS order, keyed by STRUCTURAL PATH (the child-index chain, e.g.
"0.3.1"). The key deliberately avoids role/title/identifier — those are the
variables under test, so using them as identity would beg the question.

Then diff snapshots taken (A) fresh, (B) after quit+relaunch, (C) after the
window is moved and resized.
"""
import json, subprocess, sys, time
import Quartz
from AppKit import NSWorkspace
from ApplicationServices import (
    AXUIElementCreateApplication, AXUIElementCopyAttributeValue,
    AXUIElementSetAttributeValue, AXValueCreate, kAXErrorSuccess,
    kAXValueCGPointType, kAXValueCGSizeType)

MAX_NODES = 1500


def attr(el, name):
    try:
        err, val = AXUIElementCopyAttributeValue(el, name, None)
        return val if err == kAXErrorSuccess else None
    except Exception:
        return None


def children(el):
    c = attr(el, "AXChildren")
    return list(c) if c else []


def snap_tree(root, path="", out=None, budget=None):
    if out is None: out, budget = [], [MAX_NODES]
    if budget[0] <= 0: return out
    budget[0] -= 1
    role = attr(root, "AXRole")
    rec = {
        "path": path or "root",
        "role": str(role) if role else None,
        "title": _s(attr(root, "AXTitle")),
        "desc": _s(attr(root, "AXDescription")),
        "identifier": _s(attr(root, "AXIdentifier")),
        "help": _s(attr(root, "AXHelp")),
    }
    out.append(rec)
    for i, ch in enumerate(children(root)):
        snap_tree(ch, f"{path}.{i}" if path else str(i), out, budget)
    return out


def _s(v):
    return None if v is None else str(v)


def pid_of(name):
    """Via pgrep, not NSWorkspace: runningApplications() is cached and needs a
    runloop spin to refresh, so in this long-lived probe it kept handing back the
    pid of the instance we had just terminated."""
    r = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True)
    pids = [int(x) for x in r.stdout.split()]
    return pids[0] if pids else None


# Apps that open with no window unless handed a document.
DOC_APPS = {"TextEdit": "/tmp/axstab scratch.txt"}


def launch(name, wait=12.0):
    doc = DOC_APPS.get(name)
    if doc:
        try:
            open(doc, "x").close()   # stable content across runs
        except FileExistsError:
            pass
        subprocess.run(["open", "-a", name, doc], capture_output=True)
    else:
        subprocess.run(["open", "-a", name], capture_output=True)
    end = time.time() + wait
    while time.time() < end:
        p = pid_of(name)
        if p:
            app = AXUIElementCreateApplication(p)
            if attr(app, "AXWindows"):
                time.sleep(1.5)
                return p
        time.sleep(0.5)
    return None


def front_window(pid):
    app = AXUIElementCreateApplication(pid)
    wins = attr(app, "AXWindows")
    return (list(wins)[0] if wins else None), app


def snapshot(pid, label):
    win, app = front_window(pid)
    recs = []
    if win is not None:
        recs += [dict(r, area="window", path="window/" + r["path"])
                 for r in snap_tree(win)]
    mb = attr(app, "AXMenuBar")
    if mb is not None:
        # Top-level menus + one level of items is enough to characterise drift.
        recs += [dict(r, area="menubar", path="menubar/" + r["path"])
                 for r in snap_tree(mb)[:400]]
    print(f"    {label}: {len(recs)} elements")
    return recs


def move_resize(pid):
    win, _ = front_window(pid)
    if win is None: return False
    pos = AXValueCreate(kAXValueCGPointType, Quartz.CGPoint(120, 120))
    size = AXValueCreate(kAXValueCGSizeType, Quartz.CGSize(980, 640))
    a = AXUIElementSetAttributeValue(win, "AXPosition", pos)
    b = AXUIElementSetAttributeValue(win, "AXSize", size)
    time.sleep(1.5)
    return a == kAXErrorSuccess and b == kAXErrorSuccess


def compare(a, b, label):
    ai = {r["path"]: r for r in a}
    bi = {r["path"]: r for r in b}
    common = sorted(set(ai) & set(bi))
    only_a, only_b = len(set(ai) - set(bi)), len(set(bi) - set(ai))
    fields = ("role", "title", "identifier", "desc")
    drift = {f: 0 for f in fields}
    present = {f: 0 for f in fields}
    examples = {f: [] for f in fields}
    for p in common:
        for f in fields:
            va, vb = ai[p].get(f), bi[p].get(f)
            if va is not None:
                present[f] += 1
            if va != vb:
                drift[f] += 1
                if len(examples[f]) < 3:
                    examples[f].append(f"{p}: {va!r} -> {vb!r}")
    print(f"  {label}")
    print(f"    structural: {len(common)} shared paths, "
          f"{only_a} vanished, {only_b} new")
    for f in fields:
        pct = (100.0 * drift[f] / len(common)) if common else 0
        cov = (100.0 * present[f] / len(common)) if common else 0
        print(f"    {f:11s} present_in_A={cov:5.1f}%  drifted={drift[f]:4d}/{len(common)} ({pct:5.1f}%)")
        for ex in examples[f]:
            print(f"        e.g. {ex[:110]}")
    return {"common": len(common), "only_a": only_a, "only_b": only_b,
            "drift": drift, "present": present}


APPS = sys.argv[1:] or ["TextEdit", "Safari", "Spotify"]  # native / WebKit / Electron
results = {}
for name in APPS:
    print(f"\n=== {name} ===")
    pid = launch(name)
    if not pid:
        print("  unavailable"); continue
    A = snapshot(pid, "A fresh")
    if not A:
        print("  no elements"); continue

    ok = move_resize(pid)
    C = snapshot(pid, "C after move+resize") if ok else []
    if ok:
        results[(name, "move_resize")] = compare(A, C, "A -> C  (window moved 120,120 + resized 980x640)")
    else:
        print("  move/resize refused by app")

    # SIGTERM, not -9: a force-kill makes macOS treat the next launch as crash
    # recovery (restore prompt, slow/absent window) and the relaunch never
    # produces a comparable snapshot.
    subprocess.run(["pkill", "-x", name], capture_output=True)
    time.sleep(3.5)
    pid2 = launch(name)
    if not pid2:
        print("  relaunch failed"); continue
    B = snapshot(pid2, "B after quit+relaunch")
    results[(name, "restart")] = compare(A, B, "A -> B  (quit + relaunch)")

    with open(f"/tmp/axstab_{name.replace(' ','_')}.json", "w") as fh:
        json.dump({"A": A, "B": B, "C": C}, fh)
