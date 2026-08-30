# Workflow Durability Seam + DBOS Evaluation — Design

**Date:** 2026-07-10
**Status:** Approved (design), pending implementation
**Foundation queue:** #3 (durability substrate under the workflow engine). Hard
prerequisite for Gmail (#7) resuming — multi-step email workflows
(read → draft → send-with-approval) need durable, exactly-once step execution that
survives a crash/restart mid-workflow.

## Problem

The workflow engine (`tools/workflows.py`) has **no step-state persistence today**.
`run_workflow` (`tools/workflows.py:92`) is a pure in-memory `for` loop:

- Step results accumulate in a local `context` dict (`context[f"step_{i+1}_result"]`).
- The FIDES `turn = TurnTaint()` is created fresh per run, in memory, threaded by
  argument through `_run_step`.
- The **only** persisted state is `run_count` / `last_run`, updated **once, at the
  very end** (`tools/workflows.py:120-126`).
- The `workflows` table stores workflow **definitions** (steps JSON, schedule), not
  execution state.

Consequence: if the process crashes mid-workflow, all progress is lost. On restart
the scheduler re-runs the whole workflow from step 1 — at-least-once, and for a
tainted send-step that is exactly the hazard we care about.

So this work is **not** "extract an existing persistence surface" (that surface is
~empty). It is **introduce a durability seam** and give it a real first backing,
then evaluate DBOS as a drop-in swap behind that seam.

## Scope

**In scope:** a thin, storage-agnostic `WorkflowStore` interface; a durable
`SqliteWorkflowStore` first backing; refactor `run_workflow` to sit entirely on the
interface; startup crash-resume; an isolated DBOS evaluation with a real forced-kill
test; a decision to adopt DBOS behind the interface or reject-and-document.

**Out of scope:** Gmail/Calendar implementation; any workflow domain-logic change
beyond sitting behind the interface (step ordering, branching, mission manager,
proactive monitors); GEPA/#5; firewall/FIDES intake-site follow-ups; Pipecat/voice;
idempotency keys on send-steps (later concern).

## Verified facts (2026-07-10)

- **No step-state persistence** exists (above).
- **No WAL mode anywhere.** `get_connection()` (`memory/memory.py:16`) is plain
  `sqlite3.connect(DB_PATH)` with the default rollback journal. (The session's
  "WAL already in use" assumption was incorrect; relevant to the
  DBOS-shares-SQLite question.)
- **DBOS is not installed.** There is an established pattern of isolated venvs
  (`.venv-gptresearcher`, `.venv-llmguard-pii`, `.venv-browseruse`) for exactly this
  kind of dependency-isolated evaluation.
- `run_workflow` has two callers: `WorkflowScheduler` (`tools/workflows.py:274`) and
  the voice assistant path (`voice/voice_assistant.py:674`). The scheduler daemon
  thread starts on boot (`web/server.py:566`).

## Architecture

Three layers, one seam:

```
run_workflow / WorkflowScheduler   (domain logic — unchanged behavior)
        │  calls only the interface
        ▼
WorkflowStore (abstract interface)  tools/workflow_store.py
        ├─ SqliteWorkflowStore      ← first backing, durable NOW
        └─ DbosWorkflowStore        ← swap-in candidate, only if DBOS clears eval
```

### 1. Interface — `WorkflowStore` (`tools/workflow_store.py`)

Minimal, storage-agnostic, carries no domain logic:

- `start_run(name: str, steps: list[dict], input_context: dict) -> str` — persist a
  new run with `status="running"`, a snapshot of the resolved steps and the input
  context. Returns a `run_id` (uuid4 hex).
- `record_step(run_id, step_index, step_type, result, tainted, taint_sources)` —
  idempotent. Records one completed step **and** the run's accumulated taint under a
  single transaction. Re-recording the same `(run_id, step_index)` is a no-op-ish
  upsert (last write wins; used only on a benign double-call, never to change history).
- `get_state(run_id) -> WorkflowRunState` — returns
  `{run_id, name, status, steps, completed_indexes, step_results, tainted,
  taint_sources, summary}`.
- `complete_run(run_id, summary)` — set `status="complete"`, store summary.
- `list_interrupted() -> list[str]` — run_ids still `status="running"` (i.e. a
  process died mid-run). Used by the startup resume hook.

`WorkflowRunState` is a small dataclass. `step_results` maps completed step index →
recorded result string, so resume can rehydrate `context[f"step_{i+1}_result"]`
without re-running.

### 2. First backing — `SqliteWorkflowStore`

Uses the existing `memory.memory.get_connection()` pattern. Because that helper
connects to `config.config.DB_PATH`, the new tables land in the **production
database at `memory/jarvis.db`** (resolved absolute:
`$JARVIS_DIR/memory/jarvis.db`, ~2 MB, the real DB) —
**not** the 0-byte stray `jarvis.db` at the repo root. Two new tables live there
alongside the `workflows` definitions (per approval):

```sql
CREATE TABLE IF NOT EXISTS workflow_runs (
    run_id           TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    status           TEXT NOT NULL,          -- 'running' | 'complete'
    input_json       TEXT NOT NULL,
    steps_json       TEXT NOT NULL,          -- snapshot of resolved steps
    tainted          INTEGER NOT NULL DEFAULT 0,
    taint_sources_json TEXT NOT NULL DEFAULT '[]',
    summary          TEXT,
    created_at       TEXT DEFAULT (datetime('now')),
    updated_at       TEXT
);

CREATE TABLE IF NOT EXISTS workflow_steps (
    run_id     TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    step_type  TEXT,
    result     TEXT,
    tainted    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (run_id, step_index)
);
```

`record_step` writes the `workflow_steps` row **and** updates the parent
`workflow_runs` taint columns in a single `conn.commit()`. That makes the completion
record atomic: after commit, the step is durably "done" and the run's taint reflects
it. A crash before that commit leaves the step unrecorded → it re-runs on resume.

### 3. Domain refactor — `run_workflow` on the interface

Same step loop and behavior; the store replaces the ad-hoc in-memory bookkeeping.

New signature accepts an optional existing `run_id` for the resume path:
`run_workflow(name, context=None, run_id=None)`.

Fresh run:
1. Resolve workflow → `steps`.
2. `run_id = store.start_run(name, steps, context)`.
3. `turn = TurnTaint()` (clean).
4. Loop steps; run each; `store.record_step(...)` with the post-step taint snapshot;
   accumulate `context`.
5. `store.complete_run(run_id, summary)`; keep the existing `run_count`/`last_run`
   update on the `workflows` definition row.

Resume (`run_id` provided):
1. `state = store.get_state(run_id)`.
2. Rebuild `turn = TurnTaint()`; **if `state.tainted`, set `turn.tainted=True` and
   restore `turn.sources` from `state.taint_sources`** (fail-safe, see below).
3. Rehydrate `context` from `state.step_results` for already-completed indexes.
4. Loop steps: `if index in state.completed_indexes: skip` (result already in
   context) else run + `record_step`.
5. `complete_run`.

The store knows nothing about step types, ordering, branching, or FIDES — those stay
in `run_workflow`.

### 4. Startup crash-resume hook

In `WorkflowScheduler.start()` (smallest domain touch; the scheduler already runs on
boot), before entering the schedule loop: for each `run_id in store.list_interrupted()`,
resolve the workflow name from `store.get_state(run_id).name` and call
`engine.run_workflow(name, run_id=run_id)`. Guarded by try/except per run so one bad
run cannot block the rest or the scheduler.

## Correctness decisions (conservative, by design)

- **Taint survives resume (fail-safe).** A resumed run rebuilds `TurnTaint` from the
  persisted snapshot. If any earlier step tainted the run, the resumed turn stays
  tainted → later gated sends held by FIDES. A clean turn is never resurrected from a
  tainted one. This preserves the taint-accumulation-across-sub-steps invariant wired
  in the previous session, across a crash boundary.
- **Exactly-once boundary, stated honestly.** The guarantee is *"committed steps
  never re-run."* `record_step` commits after the step returns; a crash **after**
  commit skips the step on resume (the claim we test), a crash **during** a step
  re-runs it. External side effects are therefore at-least-once at the crash boundary
  — which is exactly DBOS's real guarantee (exactly-once for recorded workflow state,
  at-least-once for external side effects unless made idempotent). Idempotency keys on
  send-steps are out of scope here.
- **Failed steps are terminal (recorded, not retried).** A step that raises is caught,
  recorded via `record_step` with a `"failed: …"` result, and therefore *skipped* on
  resume — it does not retry. This matches the workflow engine's original domain
  behavior (a failed step is logged and the run continues to the next step). **DBOS
  divergence (load-bearing for the re-architecture):** a `@DBOS.step` that raises is
  NOT recorded and WILL re-run on recovery. To keep the two backings semantically
  identical behind the interface, the DBOS-driven path must **catch inside the step**
  and return a failed-result string rather than let the exception propagate to DBOS.

## DBOS evaluation (isolated, gated)

Stand DBOS up as an isolated in-process library in a throwaway `.venv-dbos-eval`
against a throwaway SQLite file **in the scratchpad** — never `jarvis.db`, never the
server. A standalone harness validates, in order:

1. **Load-bearing first check: does the installed `dbos` actually support a SQLite
   system database?** DBOS Transact historically required Postgres; the entire
   "pure in-process SQLite library" premise depends on this. If it requires Postgres
   or a separate service, the eval **fails here** and DBOS is rejected for this
   use case.
2. **Persistence across restart:** a multi-step workflow's state survives a clean
   process restart.
3. **Exactly-once under forced crash:** run a 3-step workflow, `kill -9` the process
   mid-step-2, restart, assert step-1 did **not** re-execute and the workflow resumes
   — not a mocked crash, a real forced kill.
4. **Process-model fit:** in-process library, no separate daemon/service, no event
   loop that fights the threaded `WorkflowScheduler` / `jarvis_ctl.sh` / launchd model.
5. **SQLite coexistence:** whether DBOS needs its own SQLite file or can share; given
   there is no WAL today, note any journaling/locking implications.

**Decision gate.** If DBOS clears all checks: add `DbosWorkflowStore` behind the same
`WorkflowStore` interface as the concrete backing for the workflow engine only (no
reach into other subsystems). If DBOS fails any check: **stop, document exactly which
claim failed with live evidence, do not force it in.** The `SqliteWorkflowStore`
stays as the durable substrate, and the interface stays ready for a different
substrate later. This is a "stop and report rather than weaken a guarantee"
situation, not a push-through.

## Testing

Scoped pytest only (`pytest tests/test_workflow_store.py`, never unscoped).

- Unit: `start_run`/`record_step`/`get_state`/`complete_run`/`list_interrupted`;
  idempotent re-record; taint reconstruction from state; interrupted-run detection.
- Integration: `run_workflow` fresh run persists per-step state; resume skips
  completed steps and rehydrates context; resumed tainted run holds a later gated send.
- **Real subprocess crash test:** launch a workflow in a child process, `kill -9`
  mid-run, restart, assert resume + committed step not re-executed. Proves the SQLite
  backing durable **before** DBOS enters. Uses a temp DB in the scratchpad, not
  `jarvis.db`.
- DBOS harness lives under the eval venv / scratchpad, standalone (not in the main
  test suite while DBOS is unadopted).

## Verification requirements

- Live-verify the crash-mid-step exactly-once claim with a real forced kill/restart,
  not a mocked one (both for the SQLite backing and, if it gets that far, DBOS).
- `./jarvis_ctl.sh restart` after changes land; confirm server health unchanged.
- If DBOS is adopted: confirm the eval harness (#2) golden set / gate still passes
  unchanged — do not regress routing or judge scores as a side effect of touching
  workflow internals.

## Rollout / kill-switch

The refactor changes how `run_workflow` tracks state but not its observable behavior
on the happy path. No new env kill-switch is required for the SQLite backing (it is
the default and only path). If `DbosWorkflowStore` is adopted, selecting the backing
is a single construction-site choice in the engine wiring, trivially revertible to
`SqliteWorkflowStore`.

## Residual follow-ups (tracked, not this session)

- **Idempotency keys on send-steps for true at-most-once external effects.** This
  design provides at-least-once at the crash boundary, which is a duplicate-send
  hazard for real sends. **The session that adds Gmail (#7) send-steps MUST revisit
  idempotency keys before any real email can go out unattended** — that is exactly
  where the at-least-once gap turns into a duplicate-send bug. This seam is a
  prerequisite for Gmail, but not sufficient on its own for unattended sends.
- Firewall/FIDES intake-site coverage (gmail/research/browser/VA gate).
- Gmail (#7) resumption builds on this seam.
