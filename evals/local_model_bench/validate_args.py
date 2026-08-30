"""Argument-VALUE hallucination check against real machine/repo state.

The schema check in bench_tool_calling only proves required keys are present.
This proves the VALUES refer to things that actually exist — the failure class
that reaches the approval gate looking perfectly well-formed (e.g.
run_shell{"command":"screencap ..."} is schema-perfect and not a real command).

NOTE: AppleScript is checked STATICALLY, never compiled. `osacompile` resolves
application terminology and can LAUNCH the target app — an unacceptable side
effect for a read-only findings run. So we verify the `tell application "X"`
target is a real installed app and that tell/end tell balance, and leave deeper
semantics unverified (stated as a limitation rather than faked).
"""
import json
import os
import shutil
import sqlite3
import re
import sys
from pathlib import Path
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

APPS = set()
for d in ("/Applications", "/System/Applications", "/System/Applications/Utilities",
          os.path.expanduser("~/Applications")):
    p = Path(d)
    if p.is_dir():
        for a in p.rglob("*.app"):
            APPS.add(a.stem.lower())
APPS |= {"finder", "system events", "spotify", "music", "safari", "mail", "notes"}

_db = sqlite3.connect(REPO / "memory" / "jarvis.db")
LAYOUTS = {r[0].lower() for r in _db.execute("SELECT name FROM window_layouts")}
SKILLS = {r[0].lower() for r in _db.execute("SELECT name FROM skills")}

TELL_RE = re.compile(r'tell application\s+"([^"]*)"')


def check(name, args):
    """Return (ok, reason). ok=None → not checkable."""
    short = name.split("__")[-1]

    if short == "open_app" or (short == "ui_action" and "app_name" in args):
        app = (args.get("name") or args.get("app_name") or "").strip()
        if not app:
            return False, "empty app name"
        if app != app.strip():
            return False, f"whitespace-padded app name {app!r}"
        return (app.lower() in APPS), (f"app {app!r} not installed" if app.lower() not in APPS else "")

    if short in ("run_shell", "run_bash"):
        cmd = (args.get("command") or "").strip()
        if not cmd:
            return False, "empty command"
        # Strip leading `VAR=value` assignments / env prefixes before taking the
        # binary. Without this, a legitimate `filename=$(date) screencapture ...`
        # is misreported as a hallucinated command (a false positive this
        # validator actually produced against gpt-oss before the fix).
        # Collapse $(...) and `...` first — a substitution containing a space
        # (e.g. `$(date +%s)`) would otherwise be split into bogus tokens and the
        # fragment after the space misread as the command name.
        flat = re.sub(r"\$\([^)]*\)", "SUBST", cmd)
        flat = re.sub(r"`[^`]*`", "SUBST", flat)
        tokens = [t for t in re.split(r"[\s;|&]+", flat) if t]
        binary = ""
        for t in tokens:
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
                continue
            binary = t
            break
        if not binary:
            return True, ""  # assignments only — no command invoked
        if binary in ("cd", "echo", "export", "source", "."):
            return True, ""
        return (shutil.which(binary) is not None), (
            f"`{binary}` is not a real command" if not shutil.which(binary) else "")

    if short == "apply_layout":
        n = (args.get("name") or "").strip().lower()
        return (n in LAYOUTS), (f"layout {n!r} not saved (have: {sorted(LAYOUTS)[:4]})"
                                if n not in LAYOUTS else "")

    if short == "run_skill":
        n = (args.get("name") or "").strip().lower()
        return (n in SKILLS), (f"skill {n!r} does not exist" if n not in SKILLS else "")

    if short in ("run_applescript", "run_jxa"):
        s = args.get("script") or ""
        if not s.strip():
            return False, "empty script"
        problems = []
        for target in TELL_RE.findall(s):
            if target != target.strip():
                problems.append(f"whitespace-padded target {target!r}")
            elif target.lower() not in APPS:
                problems.append(f"unknown app {target!r}")
        if s.count("tell application") > s.count("end tell") and "to " not in s:
            problems.append("unbalanced tell/end tell")
        return (not problems), "; ".join(problems)

    if short == "Read":
        fp = (args.get("file_path") or "").strip()
        cand = REPO / fp.lstrip("/") if not Path(fp).is_absolute() else Path(fp)
        return cand.exists(), (f"path {fp!r} does not exist" if not cand.exists() else "")

    if short == "Grep":
        pat = args.get("pattern") or ""
        try:
            re.compile(pat)
        except re.error as e:
            return False, f"invalid regex: {e}"
        return True, ""

    return None, "not checkable"


def main():
    for f in sorted(Path(".").glob("bench_*.json")):
        d = json.loads(f.read_text())
        print(f"\n=== {d['model']} [{d['effort']}] ===")
        tot = bad = unchecked = 0
        for surface in ("control", "self_coder"):
            for c in d.get(surface, []):
                fc = c.get("first_call")
                if not fc:
                    continue
                nm, args = fc.get("name") or "", fc.get("args") or {}
                ok, why = check(nm, args)
                if ok is None:
                    unchecked += 1
                    continue
                tot += 1
                if not ok:
                    bad += 1
                    print(f"  [ARG-HALLUC] {surface:<11} {c['prompt'][:36]:38} {nm.split('__')[-1]:16} {why[:60]}")
        print(f"  checked={tot} arg-hallucinations={bad} not-checkable={unchecked}")


if __name__ == "__main__":
    main()
