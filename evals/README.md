# Jarvis eval harness

The merge gate for anything that can move routing or conversational quality —
routing tweaks, prompt edits, the Gmail/#7 rollout. Also the stable judge + golden
set that **GEPA (#5)** evolves prompts/routes against. Run it before you land a change.

## Run it

```bash
# full gate (structural routing + LLM judge + Langfuse logging)
.venv/bin/python3 evals/run_evals.py --run-name my-change
# fast, free, offline (routing only — skips the judge + Langfuse)
.venv/bin/python3 evals/run_evals.py --no-judge --no-langfuse
```
Exit code `0` = gate PASS, `1` = gate FAIL. This is a **human-run gate**, not CI:
run it, read the summary, don't land on FAIL.

## What it evaluates

* **Structural (62 cases):** route each input through the live cascade under test
  (`evals/cascade.py` = keyword tables → semantic router; the Haiku LLM classifier is
  intentionally excluded so the gate is deterministic + offline) and compare to the
  hand-labelled expected route. Exact match in the canonical 17-route + `chitchat` space.
* **Judge (6 cases):** open-ended conversational replies where correctness is
  subjective. The harness generates a reply with the current persona prompt (the thing
  GEPA varies), then the **pinned** judge scores it 1-5 against `judge_rubric.md`.

## The golden set (`golden_set.jsonl`)

68 cases (62 structural + 6 judge), curated from the 992 `command_history` rows (all
recorded `was_correct=1` → the route is ground truth), deduped and stratified across all
17 routes so rare intents aren't drowned out. Provenance: `build_golden_set.py` samples
+ flags DIFFER cases; `_curate.py` holds the hand-assigned true labels and freezes the
fixture (labels corrected where the raw `routed_to` was wrong — e.g. most `gmail` rows
are calendar-shaped). It is a **frozen, versioned fixture** — diffable in git, never
mutated by dreaming/consolidation jobs. Vision/accessibility/commitment have no
historical traffic; 1-2 representative utterances each cover them (noted in `_curate.py`).

**16 cases are `discriminating`** — the cascade currently mispredicts them (e.g. `hello`
→ imessage, `ping test` → workflow, `cancel my 3pm meeting` → commitment). These are the
cases that actually separate a working router from a broken one, and they are GEPA's
improvement targets. Each records its `baseline_pred` at freeze time.

## Gate policy + thresholds

A change may land iff **all three** hold:

1. **No routing regression (hard):** every non-`discriminating` case — the 46 known-good,
   currently-passing routes — must still pass. Any such flip to failing is a regression
   and fails the gate. (This is what the live regression test exercises: force one
   known-good route to misroute → gate FAILs naming the case.)
2. **Discriminating cases** may stay failing — they are tracked (`discriminating fixed:
   X/16`), not gated. When GEPA fixes enough of them, re-freeze the golden set and bump
   the baseline.
3. **Judge (hard):** mean judge score ≥ **0.80** (4/5) **and** no judge case below **0.60**
   (3/5).

Numbers chosen: known-good routes are ground truth, so the regression tolerance is **0**
(anything less invites silent routing rot). 0.80/0.60 on the judge leaves headroom for
benign phrasing variation while catching a genuinely worse prompt (verified: a fabricated-
action / out-of-persona reply scores 1/5).

### Baseline snapshot (frozen 2026-07-10)
* Structural: **46/62** pass (74%); **16 discriminating** open (0 fixed).
* Judge: mean **1.00**, min 1.00 (Jarvis's current persona replies all score 5/5).
* The judge is **deterministic** at temperature 0 (two back-to-back runs → identical scores).

## Judge pinning

Model + rubric are pinned in `judge_rubric.md` (`judge_model: claude-sonnet-4-6`,
`rubric_version: v1`, temperature 0). "Stable judge" for GEPA means: do not change the
model or rubric without bumping `rubric_version`, or scores stop being comparable across
runs.

## Runner choice: custom Python (not promptfoo)

The eval target is the **in-process Python** semantic router + keyword tables. promptfoo's
JS/YAML harness can't load them; a thin custom Python runner imports the real cascade and
judge directly and logs through the Langfuse Python SDK. promptfoo would have fought the
stack for no benefit.

## Langfuse

Each case is logged as a Langfuse trace + NUMERIC score under dataset `jarvis-golden-v1`,
tagged with the run name (`metadata.run`) and dataset item id, so runs are comparable over
time in the Langfuse UI. Logging is **best-effort observability, never the gate** — a
Langfuse outage or ingestion lag never changes the pass/fail decision (`--no-langfuse` to
skip). Note: the self-hosted ingestion pipeline (queue → worker → ClickHouse) can lag a few
seconds before traces/scores appear in the API/UI.
