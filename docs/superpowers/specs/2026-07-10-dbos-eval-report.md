# DBOS Evaluation Report — Workflow Durability Substrate

**Date:** 2026-07-10 (run 2026-07-11)
**Branch:** `jarvis/workflow-durability-seam`
**Scope:** Isolated spike (Task 7). Ran in a throwaway venv (`.venv-dbos-eval`) against a
throwaway SQLite file in the scratchpad. Did NOT touch `memory/jarvis.db`, did NOT import
or start the Jarvis server, did NOT add `dbos` to the main venv.

## Installed version

```
dbos version: 2.26.0   (import package exposes no __version__; read via importlib.metadata)
```

## Step 2 — LOAD-BEARING GATE: SQLite system-database support → **SUPPORTED**

The installed `dbos` 2.26.0 accepts a SQLite `system_database_url` and launches against it.
Config API discovered from `DBOSConfig.__annotations__`: relevant keys are `name`,
`system_database_url` (Optional[str]), `application_database_url`, `database_url`,
`application_version`, `run_admin_server`, `use_listen_notify`.

Harness config used:
```python
config: DBOSConfig = {"name": "dbos-eval",
                      "system_database_url": "sqlite:///<scratch>/dbos_sys.db",
                      "run_admin_server": False}
DBOS(config=config); DBOS.launch()
```

Verbatim launch output (abridged; 36 schema migrations elided):
```
Initializing DBOS (v2.26.0)
Executor ID: local
Initializing DBOS system database with URL: sqlite:////.../dbos_eval/dbos_sys.db (schema: dbos)
Using SQLite as a system database. The SQLite system database is for development and testing.
    PostgreSQL is recommended for production use.
Applying DBOS SQLite system database schema migration 1 ... 36
No workflows to recover from application version <hash>
DBOS launched!
SQLITE_SYSTEM_DB: SUPPORTED
sys_db_file_exists: True size: 167936
```

**Result: SUPPORTED.** DBOS applied its own SQLite schema (36 migrations) and created the
`dbos_sys.db` file on disk (167,936 bytes). It did NOT demand Postgres and did NOT attempt a
Postgres connection. **Vendor caveat, verbatim:** *"The SQLite system database is for
development and testing. PostgreSQL is recommended for production use."* — an advisory, not a
functional refusal; SQLite works and cleared every correctness check below.

Gate passed → proceeded to Steps 3–4.

## Step 3 — Persistence + exactly-once under a REAL forced crash → **EXACTLY-ONCE HOLDS**

Workflow `crash_wf` = two `@DBOS.step`s mirroring the Jarvis crash test:
- **step0** (`step0_side_effect`): appends exactly one `"x"` to `counter.txt` (durable side
  effect), fsyncs, returns — DBOS records step completion in the sys db.
- **step1** (`step1_marker_and_sleep`): writes `marker.txt`, fsyncs, then `sleep(30)`.

Pinned `application_version = "eval-fixed-v1"` so recovery matches across restarts (DBOS scopes
recovery to the application version). Fixed workflow ID `crash-test-wf-1`.

**Crash sequence (real `kill -9`, not mocked):**
1. Child launched in `run` mode; `DBOS.start_workflow` + block on `get_result()`.
2. Parent polled for `marker.txt`; it appeared in ~1s. `counter.txt == "x"` (len 1) at that point.
3. Parent `kill -9 <child pid>` while step1 was inside its 30s sleep. Verified: `Killed: 9`.
4. Relaunched child in `resume` mode against the same SQLite sys db.

**Recovery mechanism:** automatic on `DBOS.launch()` — no explicit call needed. Log:
```
Recovering 1 workflows from application version eval-fixed-v1
RESUME: launched, blocking on recovered workflow result
RESUME: workflow result: wf-done status: SUCCESS
RESUME: counter='x' len=1
```

**Observed counter values (the load-bearing evidence):**
| Point in time | counter.txt | length |
|---|---|---|
| after step0, before kill | `x` | 1 |
| after kill -9 (before recovery) | `x` | 1 |
| after auto-recovery re-ran the workflow to SUCCESS | `x` | **1** |

**counter == 1 → exactly-once holds.** The committed step0 was NOT re-executed on recovery;
DBOS skipped it (its result was already recorded in the sys db) and re-ran only the
incomplete step1, driving the workflow to `SUCCESS`. Had it been at-least-once, the counter
would read `xx` (len 2). It did not.

**Persistence across a CLEAN restart:** a third launch in `inspect` mode (workflow already
terminal, so no recovery fired) read the status straight back from the persisted SQLite file:
```
INSPECT: status=SUCCESS result-persisted
INSPECT: counter='x' len=1
```
Workflow status and result survive process restart. **Persistence confirmed.**

## Step 4 — Process model & SQLite coexistence

**In-process, no separate service.** Everything ran inside a single Python process. No
subprocess spawned, no Postgres, no external daemon. `run_admin_server=False` disables the
only HTTP surface; the "DBOS Conductor" line is an opt-in cloud console we never call.

**But `launch()` starts background daemon threads in-process.** Thread inventory immediately
after `launch()`:
```
['MainThread', 'Thread-1 (_run_event_loop)', 'dbos-executor-_0',
 'Thread-2 (run_notification_listener)', 'Thread-3 (queue_thread)',
 'Thread-4 (dynamic_scheduler_loop)']
```
DBOS runs **its own asyncio event loop in its own thread** (`Thread-1 (_run_event_loop)`) — it
does NOT commandeer the main thread or the uvicorn/FastAPI loop, so it coexists with Jarvis's
existing threaded `WorkflowScheduler` and the server's event loop rather than fighting them.
It adds ~5 background threads (event loop, executor pool, notification listener, queue worker,
scheduler poll). These are additive and confined to the DBOS instance; they do not require
ownership of the process's main loop. This clears the "must not demand its own event loop that
fights the in-process threaded model" bar: the loop is real but thread-local to DBOS.
Fits the `jarvis_ctl.sh` / launchd single-process model (shutdown is a clean
`DBOS.destroy()` — "DBOS successfully shut down").

**SQLite coexistence.** DBOS created its **own single SQLite file** (`dbos_sys.db`) with its
own tables (`workflow_status`, `operation_outputs`, `notifications`, `workflow_events`,
`queues`, `dbos_migrations`, …) under logical schema `dbos`. Journal mode on that file:
```
PRAGMA journal_mode -> 'delete'   (rollback journal; no -wal file at rest)
```
i.e. the same rollback-journal mode Jarvis uses today. **Recommendation: give DBOS its own
file** (e.g. `jarvis_dbos.db`), which is already the default. Pointing `system_database_url` at
`jarvis.db` to share is technically possible but introduces a **second writer** into a
rollback-journal (non-WAL) database: SQLite takes a database-level exclusive lock per write, so
DBOS's periodic background-thread writes (scheduler poll, queue, notifications) would contend
with Jarvis's writers and risk `SQLITE_BUSY` / "database is locked". A separate DBOS file
sidesteps this entirely and is the intended layout. No change to Jarvis's journaling needed.

## Summary of checks

| Check | Result |
|---|---|
| SQLite system DB supported | PASS (v2.26.0, own schema, file on disk) |
| Persistence across restart | PASS (status=SUCCESS read back after clean restart) |
| Exactly-once under real `kill -9` | PASS (counter=`x` len 1; committed step0 not re-run) |
| In-process / no-daemon process fit | PASS (single process, no subprocess; own event loop is thread-local, not the main loop) |
| SQLite coexistence | PASS with guidance (use its own file; do NOT share `jarvis.db` under rollback journal) |

**Caveats to carry forward (do not block adoption, but record):**
1. DBOS's own advisory recommends PostgreSQL for production; SQLite is labeled dev/test. For a
   single-user, single-node Mac assistant already built on SQLite, this is an acceptable,
   documented tradeoff — the empirical correctness checks (exactly-once, persistence) all held.
2. Recovery is scoped to `application_version`. If the app version string changes between crash
   and restart (DBOS derives one from a code hash by default), pending workflows will NOT be
   auto-recovered. Adoption must **pin a stable `application_version`** (as this eval did).
3. `launch()` adds ~5 background threads; acceptable but a real footprint to account for.

---

**DECISION: ADOPT** — dbos 2.26.0 supports a SQLite system database and, under a real
`kill -9`, delivered exactly-once for the committed step (counter stayed at 1), persisted
workflow state across a clean restart, and runs fully in-process with no separate service —
clearing every gate — provided it is given its own SQLite file and a pinned `application_version`.
