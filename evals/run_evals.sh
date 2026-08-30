#!/usr/bin/env bash
# Jarvis eval harness — local merge gate (human-run, not CI).
#   ./evals/run_evals.sh                      full gate: structural + pass^3 judge + JSON + Langfuse
#   ./evals/run_evals.sh --no-judge --no-langfuse   fast, free, offline (routing only)
#   ./evals/run_evals.sh --k 5 --run-name my-change
# Exit 0 = PASS, 1 = FAIL. Read the summary; don't land on FAIL.
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python3 evals/run_evals.py --json "$@"
