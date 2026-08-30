#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv-gepa"

python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --upgrade pip
"$VENV/bin/python" -m pip install "gepa==0.1.1"

echo "GEPA is ready in $VENV"
echo "Check readiness: $VENV/bin/python $ROOT/evals/gepa_control.py status"
