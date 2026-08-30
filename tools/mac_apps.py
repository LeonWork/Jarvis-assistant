"""
Shared Mac app-name resolution.

Two maps used to live in two places — PROCESS_NAMES inside
mac_automations._apply_window_layout and VARIANTS inside voice_assistant's
window-tiling path — so "vscode" / "vs code" / "VS Code" could resolve
differently (or not at all) depending on which path you hit. This is the single
home: spoken/typed variants → canonical macOS app name, and canonical app name →
System Events process name (they differ for a few apps, e.g. VS Code's process
is "Code").
"""

import difflib

# Canonical macOS application name → System Events process name.
_APP_TO_PROCESS = {
    "Visual Studio Code": "Code",
    "Cursor": "Cursor",
    "Google Chrome": "Google Chrome",
    "Safari": "Safari",
    "Arc": "Arc",
    "Firefox": "Firefox",
    "iTerm2": "iTerm2",
    "Terminal": "Terminal",
    "Slack": "Slack",
    "Discord": "Discord",
    "Spotify": "Spotify",
    "Finder": "Finder",
    "Notes": "Notes",
    "Mail": "Mail",
    "Messages": "Messages",
}

# Spoken / typed alias (lower-cased) → canonical app name. Case-insensitive by
# construction; multi-word forms included so "vs code" and "google chrome" hit.
_ALIASES = {
    "safari": "Safari",
    "chrome": "Google Chrome", "google": "Google Chrome",
    "google chrome": "Google Chrome",
    "vscode": "Visual Studio Code", "vs code": "Visual Studio Code",
    "vs": "Visual Studio Code", "code": "Visual Studio Code",
    "visual": "Visual Studio Code", "visual studio": "Visual Studio Code",
    "visual studio code": "Visual Studio Code", "visualstudio": "Visual Studio Code",
    "terminal": "Terminal",
    "iterm": "iTerm2", "iterm2": "iTerm2", "iterm 2": "iTerm2",
    "cursor": "Cursor",
    "slack": "Slack",
    "discord": "Discord",
    "spotify": "Spotify",
    "arc": "Arc",
    "firefox": "Firefox",
    "finder": "Finder",
    "notes": "Notes",
    "mail": "Mail",
    "messages": "Messages", "imessage": "Messages",
}

_CANONICAL = sorted(set(_APP_TO_PROCESS) | set(_ALIASES.values()))
_PROCESS_TO_APP = {proc: app for app, proc in _APP_TO_PROCESS.items()}


def resolve_app(spoken: str) -> str:
    """Map a spoken/typed app name to its canonical macOS application name.

    Case-insensitive; tries the alias table, then a case-insensitive canonical
    match, then a fuzzy alias match. Falls back to the title-cased input so an
    unknown app still gets a reasonable launch/activate attempt.
    """
    if not spoken:
        return ""
    key = " ".join(spoken.strip().lower().split())
    if key in _ALIASES:
        return _ALIASES[key]
    for c in _CANONICAL:
        if c.lower() == key:
            return c
    match = difflib.get_close_matches(key, list(_ALIASES.keys()), n=1, cutoff=0.8)
    if match:
        return _ALIASES[match[0]]
    return spoken.strip().title()


def process_name(app: str) -> str:
    """System Events process name for a canonical app name (identity if unmapped)."""
    return _APP_TO_PROCESS.get(app, app)


def app_for_process(proc: str) -> str:
    """Reverse of process_name: canonical app name for a System Events process."""
    return _PROCESS_TO_APP.get(proc, proc)
