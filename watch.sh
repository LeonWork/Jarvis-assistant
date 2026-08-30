#!/bin/bash
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if ! command -v fswatch &>/dev/null; then
    echo "fswatch not found. Install with: brew install fswatch"
    exit 1
fi

echo "Watching $SCRIPT_DIR for .py changes..."

fswatch \
    --recursive \
    --include=".*\\.py$" \
    --exclude=".*\\.db$" \
    --exclude=".*\\.log$" \
    --exclude=".*\\.pyc$" \
    --exclude=".*__pycache__.*" \
    --exclude=".*\\.git.*" \
    --exclude=".*\\.sqlite$" \
    --exclude=".*\\.cache$" \
    --event-flags \
    --event=Updated \
    "$SCRIPT_DIR" | \
while read file event; do
    if [[ "$file" == *.py ]]; then
        echo "$(date '+%H:%M:%S') Changed: $file — restarting Jarvis..."
        "$SCRIPT_DIR/jarvis_ctl.sh" restart
        sleep 2
    fi
done
