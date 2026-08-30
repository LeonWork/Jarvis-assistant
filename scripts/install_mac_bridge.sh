#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="Jarvis Mac Bridge.app"
SOURCE="$ROOT/build/$APP_NAME"
DEST="$HOME/Applications/$APP_NAME"
PLIST="$HOME/Library/LaunchAgents/com.jarvis.macbridge.plist"

if [[ "${JARVIS_SKIP_BRIDGE_BUILD:-0}" != "1" ]]; then
  "$ROOT/scripts/build_mac_bridge.sh"
fi
if [[ ! -x "$SOURCE/Contents/MacOS/JarvisMacBridge" ]]; then
  echo "Built Jarvis Mac Bridge app is missing" >&2
  exit 1
fi
mkdir -p "$HOME/Applications" "$HOME/Library/LaunchAgents"
COPYFILE_DISABLE=1 ditto "$SOURCE" "$DEST"

/usr/bin/python3 - "$DEST" "$PLIST" <<'PY'
import plistlib, sys
app, path = sys.argv[1:]
payload = {
    "Label": "com.jarvis.macbridge",
    "ProgramArguments": [f"{app}/Contents/MacOS/JarvisMacBridge"],
    "RunAtLoad": True,
    "KeepAlive": True,
    "ProcessType": "Interactive",
    "StandardOutPath": f"{__import__('os').path.expanduser('~')}/Library/Logs/JarvisMacBridge.log",
    "StandardErrorPath": f"{__import__('os').path.expanduser('~')}/Library/Logs/JarvisMacBridge.error.log",
}
with open(path, "wb") as handle:
    plistlib.dump(payload, handle)
PY

launchctl bootout "gui/$(id -u)/com.jarvis.macbridge" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed and started $DEST"
