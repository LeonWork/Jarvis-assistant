#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUTPUT="$ROOT/build/Jarvis Mac Bridge.app"
IDENTITY="${JARVIS_CODESIGN_IDENTITY:-}"

# TCC pins each grant to the app's *designated requirement*. A certificate-signed
# build yields `identifier "com.jarvis.macbridge" and certificate root = H"..."`,
# which survives rebuilds. An ad-hoc signature (`-`) yields a bare `cdhash`, so any
# source change silently drops Accessibility and Screen Recording — and AX failures
# are silent, not loud. Refuse to build ad-hoc unless it is asked for explicitly.
if [[ -z "$IDENTITY" ]]; then
  if [[ "${JARVIS_ALLOW_ADHOC_SIGNING:-0}" == "1" ]]; then
    IDENTITY="-"
    echo "WARNING: signing ad-hoc (JARVIS_ALLOW_ADHOC_SIGNING=1)." >&2
    echo "WARNING: this rebuild WILL drop the bridge's TCC grants; re-approve in System Settings." >&2
  else
    cat >&2 <<'ERR'
ERROR: JARVIS_CODESIGN_IDENTITY is not set.

Signing the Mac Bridge ad-hoc changes its designated requirement on every build,
which silently revokes its Accessibility and Screen Recording grants. Refusing.

Set a stable signing identity, e.g.:

  export JARVIS_CODESIGN_IDENTITY="Jarvis Local Code Signing"

Available identities on this machine:
ERR
    security find-identity -v -p codesigning >&2 2>/dev/null || true
    cat >&2 <<'ERR'

See docs/mac-bridge-stable-signing-identity.md to create one.
To build ad-hoc anyway (and re-grant permissions by hand afterwards):

  JARVIS_ALLOW_ADHOC_SIGNING=1 scripts/build_mac_bridge.sh
ERR
    exit 1
  fi
elif ! security find-identity -v -p codesigning | grep -qF "$IDENTITY"; then
  echo "ERROR: JARVIS_CODESIGN_IDENTITY='$IDENTITY' is not a valid code signing identity." >&2
  echo "Available identities:" >&2
  security find-identity -v -p codesigning >&2 2>/dev/null || true
  exit 1
fi

STAGING="$(mktemp -d /tmp/jarvis-mac-bridge.XXXXXX)"
STAGED_APP="$STAGING/Jarvis Mac Bridge.app"
trap 'rm -rf "$STAGING"' EXIT

mkdir -p "$STAGED_APP/Contents/MacOS"
clang -fobjc-arc -O2 \
  -framework Cocoa -framework ApplicationServices -framework CoreGraphics -framework Security \
  -framework Carbon \
  "$ROOT/mac_bridge/Sources/JarvisMacBridge/main.m" \
  -o "$STAGED_APP/Contents/MacOS/JarvisMacBridge"
cp "$ROOT/mac_bridge/Resources/Info.plist" "$STAGED_APP/Contents/Info.plist"
codesign --force --deep --sign "$IDENTITY" --identifier com.jarvis.macbridge "$STAGED_APP"
codesign --verify --deep --strict "$STAGED_APP"
rm -rf "$OUTPUT"
mkdir -p "$(dirname "$OUTPUT")"
COPYFILE_DISABLE=1 ditto "$STAGED_APP" "$OUTPUT"
echo "$OUTPUT"
