#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$SCRIPT_DIR/sound_classifier.swift"
OUT="$SCRIPT_DIR/sound_classifier"

echo "Building sound_classifier..."
swiftc -O \
    -framework AVFoundation \
    -framework SoundAnalysis \
    "$SRC" -o "$OUT"

echo "Built: $OUT"
