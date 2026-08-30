# Local-model tool-calling benchmark

Measures whether a local (Ollama) model can drive Jarvis's **real** tool schemas
well enough to sit behind the approval gate. Findings-only: nothing here is
wired into a live path, and every script talks to Ollama directly.

Built 2026-08-16 for the "can local models cover the gated paths?" question.
Re-run it after a RAM upgrade — the 16GB ceiling is what disqualified the larger
model class, not the model class itself.

## Why these surfaces

`bench_tool_calling.py` imports `control_agent.TOOLS` directly (17 tools,
Anthropic `input_schema` form) rather than retyping it, so the benchmark can
never drift from the live schema.

The self-coder's 6-tool surface is **reconstructed**, not imported, because the
live self-coder never sends a JSON tool schema to a model: `execute_task` runs
through `claude_agent_sdk.query()` and the Claude Code CLI resolves tools itself.
Descriptions/params are copied verbatim from the real `@tool` definitions in
`agents/sdk_bridge.py` so difficulty is genuine, but treat it as a proxy for a
transport that does not exist today.

Gmail send / calendar create are **not** covered: `tools/gmail_calendar.py`
exposes no tool schema at all (`send_email` is a plain method reached by dispatch
logic), so there is nothing model-facing to benchmark.

## Prompt provenance

Control prompts are real strings from `task_log`, `command_history`, and
`control_trajectories` in `memory/jarvis.db` (two are from the session brief,
marked `brief`). Self-coder prompts come from the project backlog: the DB's
`self_code` routings are misroutes ("what do you know about me"), so there was no
usable real self-coder task to draw on.

## Scripts

    bench_tool_calling.py <model> [--effort none|default]   # correctness + latency
    determinism.py <model> [K]                              # same prompt K times
    validate_args.py                                        # argument-VALUE validity
    trap_check.py <model>...                                # reasoning-trap re-check
    analyze.py                                              # summary table

Run from this directory with the repo venv. Requires `ollama serve` and the model
pulled. Scoring is first-tool-call only.

## Two traps baked into these scripts

**`validate_args` must be self-tested before you trust a zero.** It checks
argument VALUES against real machine state (installed apps, `command -v`, saved
layouts in `window_layouts`, existing `skills`, real repo paths) — the failure
class a schema validator cannot see, e.g. `run_shell{"command":"screencap ..."}`
is schema-perfect but `screencap` is not a macOS command. It has already produced
one false positive (a legitimate `filename=$(date +%s)` shell assignment read as
a bogus command name); that is fixed, but re-run the known-good/known-bad cases
after any edit.

**AppleScript is checked statically, never compiled.** `osacompile` resolves
application terminology and can LAUNCH the target app — an unacceptable side
effect for a read-only run. So we verify `tell application "X"` targets are real
installed apps and that tell/end tell balance, and leave deeper semantics
unverified rather than faking coverage.

## Headline result (2026-08-16, 16GB M-series)

Single-run correctness looks fine for all three candidates; **determinism is what
fails**. Re-running the identical benchmark moved gpt-oss:20b from 12/15 to 14/15.
gemma4:12b emitted an invalid `screencap` in 3 of 5 runs of the same prompt.
qwen3.5:9b chose four different tools across five runs of "Mail: click 'Send'".

Scores are first-call-only and therefore an UPPER BOUND on multi-step `do()` loop
success: per-step errors compound.
