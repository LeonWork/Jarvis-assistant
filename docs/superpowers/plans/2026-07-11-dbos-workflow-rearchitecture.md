# DBOS Workflow Re-Architecture Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make DBOS drive workflow execution (so its durable recovery gives exactly-once across crashes) as a selectable engine mode, while the landed `SqliteWorkflowStore` seam stays intact as the fallback mode.

**Architecture:** DBOS owns execution and recovery, so it cannot sit as a passive store behind the 5-method `WorkflowStore` interface (that gains nothing over `SqliteWorkflowStore`). Instead the `WorkflowEngine` selects a **mode** via `JARVIS_WORKFLOW_STORE` (`dbos` default, `sqlite` fallback). In `dbos` mode, `run_workflow` delegates to a single generic `@DBOS.workflow` that loops over the workflow's dynamic steps, each a call to one generic `@DBOS.step`; FIDES taint flows through step **return values** (never shared mutable state) so it survives DBOS's memoize-and-skip on recovery. In `sqlite` mode, the existing passive-loop + `SqliteWorkflowStore` path is byte-for-byte unchanged.

**Tech Stack:** Python 3, `dbos` 2.26.0 (added to the main venv), stdlib `sqlite3` (existing), `pytest`. Reference implementation validated in a spike: `scratchpad/dbos_spike/app.py`.

## Global Constraints

- **`application_version` MUST be a pinned constant** (`APPLICATION_VERSION` in `tools/workflow_dbos.py`), NOT DBOS's default code-hash. The self-coder changes code and restarts mid-workflow; DBOS's default version is an MD5 over `@DBOS.workflow` source only (not `@DBOS.step` source), so it both (a) silently orphans pending workflows across a code change and (b) is inconsistent (misses `_run_step` edits). Pinning is non-negotiable; changing it is a deliberate, documented bump.
- DBOS uses its **own** SQLite system database file **`memory/jarvis_dbos.db`** — NEVER `memory/jarvis.db`. (Second writer into the non-WAL `jarvis.db` risks `SQLITE_BUSY`.)
- **Terminal-failure semantics preserved:** a step that raises is recorded as a terminal failure (skipped on resume, not retried) — matching the `sqlite` path. The DBOS `@DBOS.step` MUST catch exceptions INSIDE the step and return a `"failed: …"` result, so DBOS never sees a raise (a raised `@DBOS.step` would re-run on recovery, diverging from `sqlite`). See design spec §Correctness decisions.
- **Recovery ownership:** in `dbos` mode, DBOS auto-recovers pending workflows on `launch()`. The scheduler's `_resume_interrupted()` hook MUST be suppressed in `dbos` mode (only the `sqlite` path uses it) — otherwise the two fight over the same run.
- Step inputs and outputs crossing the DBOS boundary must be JSON/serializer-safe plain data (dicts of str/bool/list). Live non-serializable dependencies (the engine's `self`, gmail/research/notify_fn) are reached via a **module global**, never passed as a workflow/step argument.
- Scoped `pytest` only (name the file), never unscoped `pytest tests/`. `git add` touched files only, never `-A`. Branch: `jarvis/dbos-workflow-rearch`.
- Scratchpad for temp files: `<scratchpad>`.
- Reference API (verified working in the spike, use these exact calls): `from dbos import DBOS, DBOSConfig, SetWorkflowID`; `DBOS(config=cfg); DBOS.launch()`; `with SetWorkflowID(wfid): _dbos_workflow(...)`; await/inspect via `DBOS.retrieve_workflow(wfid).get_result()` and `DBOS.list_workflows(workflow_ids=[wfid])` (rows expose `.workflow_id`, `.status`, `.app_version`); shutdown `DBOS.destroy()`.

## File Structure

- `tools/workflow_dbos.py` — **Create.** All DBOS-specific code: `APPLICATION_VERSION` constant, config/init/launch/shutdown helpers, module-global engine ref + setter, taint↔dict helpers, the generic `@DBOS.step` and `@DBOS.workflow`, and a thin `dbos_list_pending()` / `dbos_get_status()` for introspection. Isolated so `dbos` is imported only here.
- `tools/workflows.py` — **Modify.** `WorkflowEngine` gains a `mode`; `run_workflow` delegates to a `_run_dbos` path in `dbos` mode (existing `sqlite` loop untouched); `WorkflowScheduler` suppresses `_resume_interrupted` in `dbos` mode.
- `web/server.py` — **Modify.** In the lifespan startup, when `dbos` mode is active, initialize + launch DBOS (which auto-recovers) after the engine exists and before/with the scheduler start; register `DBOS.destroy()` on shutdown.
- `tests/test_workflow_dbos.py` — **Create.** Unit tests for the pure helpers (taint↔dict, pinned-version constant, failed-step-caught-inside).
- `tests/test_workflow_dbos_recovery.py` — **Create.** Subprocess crash + code-change-restart recovery tests.
- `tests/fixtures/dbos_workflow_runner.py` — **Create.** Child-process runner for the DBOS crash/recovery tests.
- `requirements.txt` (or equivalent) — **Modify.** Add `dbos`.

---

## Task D1: DBOS scaffolding module — constant, config, taint helpers, engine ref

**Files:**
- Create: `tools/workflow_dbos.py`
- Test: `tests/test_workflow_dbos.py`

**Interfaces:**
- Produces: `APPLICATION_VERSION: str` (pinned constant); `set_engine(engine)` / module global `_ENGINE`; `taint_to_dict(turn) -> dict`, `dict_to_turn(d) -> TurnTaint`; `build_config(system_db_path) -> DBOSConfig`. (The `@DBOS.step`/`@DBOS.workflow` and launch helpers land in D2.)

- [ ] **Step 1: Write the failing test**

```python
# tests/test_workflow_dbos.py
def test_application_version_is_pinned_constant():
    from tools.workflow_dbos import APPLICATION_VERSION
    # Must be a hardcoded, stable string — NOT derived from a code hash at runtime.
    assert isinstance(APPLICATION_VERSION, str) and APPLICATION_VERSION
    assert APPLICATION_VERSION == "jarvis-workflow-v1"


def test_taint_roundtrip():
    from tools.workflow_dbos import taint_to_dict, dict_to_turn
    from core.turn_taint import TurnTaint
    turn = TurnTaint()
    turn.mark_untrusted("research", None)
    d = taint_to_dict(turn)
    assert d == {"tainted": True, "sources": ["research"]}
    turn2 = dict_to_turn(d)
    assert turn2.tainted is True
    assert turn2.sources == ["research"]
    # clean roundtrip
    assert taint_to_dict(dict_to_turn({"tainted": False, "sources": []})) == {"tainted": False, "sources": []}


def test_build_config_uses_own_sqlite_and_pinned_version(tmp_path):
    from tools.workflow_dbos import build_config, APPLICATION_VERSION
    cfg = build_config(tmp_path / "jarvis_dbos.db")
    assert cfg["system_database_url"].startswith("sqlite:///")
    assert "jarvis_dbos.db" in cfg["system_database_url"]
    assert "jarvis.db" not in cfg["system_database_url"].replace("jarvis_dbos.db", "")
    assert cfg["application_version"] == APPLICATION_VERSION
    assert cfg["run_admin_server"] is False
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_workflow_dbos.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'tools.workflow_dbos'` (and `dbos` may be uninstalled — install it in Step 3).

- [ ] **Step 3: Install dbos and write the module**

```bash
.venv/bin/pip install dbos && .venv/bin/python -c "import dbos, importlib.metadata as m; print('dbos', m.version('dbos'))"
```
Add `dbos` to `requirements.txt`.

```python
# tools/workflow_dbos.py
"""DBOS-driven execution layer for the workflow engine (dbos mode only).

DBOS owns execution + durable recovery, so this is an engine-level execution
strategy, not a passive WorkflowStore. `dbos` is imported ONLY in this module.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))
from core.turn_taint import TurnTaint

# PINNED application version — see plan Global Constraints. DBOS scopes recovery
# to this string; the self-coder changes code + restarts, and DBOS's default
# (code-hash) version would silently orphan pending workflows across a change and
# only hashes @DBOS.workflow source (not @DBOS.step). Bump DELIBERATELY, never
# derive at runtime.
APPLICATION_VERSION = "jarvis-workflow-v1"

_ENGINE = None  # set via set_engine() before DBOS.launch(); reached by the step.


def set_engine(engine) -> None:
    global _ENGINE
    _ENGINE = engine


def taint_to_dict(turn: TurnTaint) -> dict:
    return {"tainted": bool(turn.tainted), "sources": list(turn.sources)}


def dict_to_turn(d: dict) -> TurnTaint:
    turn = TurnTaint()
    if d.get("tainted"):
        turn.tainted = True
        turn.sources = list(d.get("sources", []))
    return turn


def build_config(system_db_path):
    from dbos import DBOSConfig  # local import: dbos only loaded in dbos mode
    cfg: DBOSConfig = {
        "name": "jarvis-workflows",
        "system_database_url": f"sqlite:///{system_db_path}",
        "run_admin_server": False,
        "application_version": APPLICATION_VERSION,
    }
    return cfg
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_workflow_dbos.py -v`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit**

```bash
git add tools/workflow_dbos.py tests/test_workflow_dbos.py requirements.txt
git commit -m "feat: DBOS scaffolding — pinned APPLICATION_VERSION, config, taint<->dict helpers"
```

---

## Task D2: Generic `@DBOS.step` + `@DBOS.workflow` + launch/shutdown

**Files:**
- Modify: `tools/workflow_dbos.py`
- Test: covered by the subprocess recovery tests in D5 (DBOS-decorated functions require a launched DBOS instance; they are exercised end-to-end there, not unit-mocked).

**Interfaces:**
- Consumes: `_ENGINE`, `dict_to_turn`/`taint_to_dict`, `build_config`, `APPLICATION_VERSION` (D1). The engine must expose `_run_step(step, context, turn) -> str` (it already does).
- Produces: `dbos_step(step, context, taint) -> dict` (the `@DBOS.step`); `dbos_workflow(name, steps, input_context) -> str` (the `@DBOS.workflow`); `init_and_launch(system_db_path)`; `shutdown()`; `list_pending_ids() -> list[str]`.

- [ ] **Step 1: Add the DBOS execution layer**

```python
# append to tools/workflow_dbos.py
from dbos import DBOS  # module-level: this module is imported only in dbos mode


@DBOS.step()
def dbos_step(step: dict, context: dict, taint: dict) -> dict:
    """One workflow step under DBOS. Inputs/outputs are plain JSON-safe data;
    the live engine is reached via the module global. Exceptions are caught
    INSIDE the step and returned as a failed-result so DBOS records the step as
    terminal (never re-run on recovery) — matching the sqlite path. A raised
    @DBOS.step would re-run on recovery; that divergence is forbidden."""
    turn = dict_to_turn(taint)
    try:
        result = _ENGINE._run_step(step, context, turn)
    except Exception as e:
        result = f"failed: {e}"
    return {"result": result, "taint": taint_to_dict(turn)}


@DBOS.workflow()
def dbos_workflow(name: str, steps: list, input_context: dict) -> str:
    """Drives a dynamic workflow. DBOS memoizes each dbos_step call positionally,
    so on recovery completed steps are skipped and only the uncompleted tail runs.
    Taint is threaded through step RETURN values (never shared state), so it
    survives the memoize-and-skip boundary."""
    context = dict(input_context)
    taint = {"tainted": False, "sources": []}
    results = []
    for i, step in enumerate(steps):
        step_type = step.get("type", "")
        out = dbos_step(step, context, taint)
        result = out["result"]
        taint = out["taint"]
        context[f"step_{i + 1}_result"] = result
        results.append(f"Step {i + 1} ({step_type}): {result}")
    return f"Workflow '{name}' complete. " + " | ".join(results)


def init_and_launch(system_db_path) -> None:
    """Initialize DBOS against its own SQLite file and launch (auto-recovers
    pending workflows for APPLICATION_VERSION). Call once, after set_engine()."""
    DBOS(config=build_config(system_db_path))
    DBOS.launch()


def shutdown() -> None:
    DBOS.destroy()


def list_pending_ids() -> list[str]:
    rows = DBOS.list_workflows(status="PENDING")
    return [r.workflow_id for r in rows]
```

Note for the implementer: confirm the exact `DBOS.list_workflows` filter kwarg against the installed API (the spike used `workflow_ids=[...]`; for a status filter verify `status=` vs `status_filter=` via `help(DBOS.list_workflows)`), and adjust `list_pending_ids` accordingly. This function is introspection-only (not on the exactly-once path).

- [ ] **Step 2: Import-safety check (no launch at import)**

Run: `.venv/bin/python -c "import tools.workflow_dbos as w; print('import OK', w.APPLICATION_VERSION)"`
Expected: prints `import OK jarvis-workflow-v1` with NO DBOS launch/threads started (decorators register lazily; `DBOS(...)`/`launch()` run only in `init_and_launch`). If importing spawns threads or connects a DB, stop and fix — import must be inert.

- [ ] **Step 3: Commit**

```bash
git add tools/workflow_dbos.py
git commit -m "feat: generic DBOS @workflow/@step (taint-through-returns, catch-inside) + launch/shutdown"
```

---

## Task D3: Engine mode switch + scheduler + server lifespan wiring

**Files:**
- Modify: `tools/workflows.py` (`WorkflowEngine.__init__`, `run_workflow`, `WorkflowScheduler.start`/`_resume_interrupted`)
- Modify: `web/server.py` (lifespan startup/shutdown)
- Test: `tests/test_workflow_dbos.py` (mode-selection unit tests that do NOT launch DBOS)

**Interfaces:**
- Consumes: `tools.workflow_dbos` (`set_engine`, `init_and_launch`, `shutdown`, `dbos_workflow`, `APPLICATION_VERSION`), `SetWorkflowID`.
- Produces: `WorkflowEngine(..., mode=None)` where mode resolves from `JARVIS_WORKFLOW_STORE` env (`"dbos"` default, `"sqlite"` fallback); `run_workflow` routes to `_run_dbos` in dbos mode; `WorkflowScheduler` skips `_resume_interrupted` in dbos mode; server lifespan launches/destroys DBOS in dbos mode.

- [ ] **Step 1: Write the failing test (mode selection only — no DBOS launch)**

```python
# append to tests/test_workflow_dbos.py
import os


def test_engine_defaults_to_dbos_mode(monkeypatch, tmp_path):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    monkeypatch.delenv("JARVIS_WORKFLOW_STORE", raising=False)
    from tools.workflows import WorkflowEngine
    eng = WorkflowEngine(defer_dbos_launch=True)   # do not launch DBOS in a unit test
    assert eng.mode == "dbos"


def test_engine_sqlite_mode_when_env_set(monkeypatch, tmp_path):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    monkeypatch.setenv("JARVIS_WORKFLOW_STORE", "sqlite")
    from tools.workflows import WorkflowEngine
    eng = WorkflowEngine()
    assert eng.mode == "sqlite"
    # sqlite mode still has a working store + passive loop (regression guard)
    eng.save_workflow("g", "d", "manual", None, [{"type": "notify", "message": "hi"}])
    captured = []
    eng.notify_fn = lambda m: captured.append(m)
    eng.run_workflow("g")
    assert captured == ["hi"]
```

- [ ] **Step 2: Run to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_workflow_dbos.py -k "mode" -v`
Expected: FAIL — `WorkflowEngine` has no `mode` / no `defer_dbos_launch` kwarg.

- [ ] **Step 3: Wire the engine**

In `tools/workflows.py`, `WorkflowEngine.__init__` — add mode resolution (keep `store` for sqlite mode):

```python
    def __init__(self, gmail=None, calendar=None, research=None, notify_fn=None,
                 store=None, mode=None, defer_dbos_launch=False):
        _ensure_table()
        self.gmail = gmail
        self.calendar = calendar
        self.research = research
        self.notify_fn = notify_fn
        self.mode = (mode or os.getenv("JARVIS_WORKFLOW_STORE", "dbos")).strip().lower()
        if self.mode == "dbos":
            from tools import workflow_dbos
            workflow_dbos.set_engine(self)
            self.store = None
            self._dbos = workflow_dbos
            if not defer_dbos_launch:
                from config.config import MEMORY_DIR
                workflow_dbos.init_and_launch(MEMORY_DIR / "jarvis_dbos.db")
        else:
            self.store: WorkflowStore = store or SqliteWorkflowStore()
            self._dbos = None
```

(Add `import os` at top if not present.) Route `run_workflow`:

```python
    def run_workflow(self, name: str, context: dict | None = None,
                     run_id: str | None = None) -> str:
        if self.mode == "dbos":
            return self._run_dbos(name, context)
        # ---- existing sqlite passive-loop path, byte-for-byte unchanged ----
        context = context or {}
        # (unchanged fresh/resume logic from the landed baseline)
        ...
```

Add the DBOS path:

```python
    def _run_dbos(self, name: str, context: dict | None = None) -> str:
        import uuid
        from dbos import SetWorkflowID
        workflow = self.load_workflow(name)
        if not workflow:
            return f"No workflow named '{name}' found."
        steps = workflow["steps"]
        context = context or {}
        wfid = uuid.uuid4().hex
        print(f"[Workflow] Running '{workflow['name']}' via DBOS ({len(steps)} steps) id={wfid}")
        with SetWorkflowID(wfid):
            summary = self._dbos.dbos_workflow(workflow["name"], steps, context)
        # definition-level counters (unchanged behavior)
        conn = get_connection()
        conn.execute(
            "UPDATE workflows SET run_count = run_count + 1, last_run = ? WHERE name = ? COLLATE NOCASE",
            (datetime.now().isoformat(), workflow["name"]),
        )
        conn.commit()
        conn.close()
        return summary
```

Suppress the resume hook in dbos mode — `WorkflowScheduler.start`:

```python
    def start(self):
        if getattr(self.engine, "mode", "sqlite") != "dbos":
            self._resume_interrupted()   # sqlite path drives its own resume
        # dbos mode: DBOS auto-recovers pending workflows on launch()
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()
        print("✅ Workflow scheduler started")
```

- [ ] **Step 4: Run to verify the mode tests pass, and the sqlite regression still passes**

Run: `.venv/bin/python -m pytest tests/test_workflow_dbos.py -k "mode" tests/test_workflow_store.py -v`
Expected: PASS (mode tests + all 15 landed store tests still green — the sqlite path is unchanged).

- [ ] **Step 5: Wire server lifespan (dbos mode launches DBOS)**

In `web/server.py` lifespan startup, where the `WorkflowEngine`/`WorkflowScheduler` are set up (around the existing `WorkflowScheduler(va.workflow_engine)` at line ~566): the engine construction now launches DBOS itself in dbos mode (via `init_and_launch` in `__init__`). Add a shutdown hook so DBOS is destroyed cleanly on server stop:

```python
        # in the lifespan shutdown section:
        try:
            eng = getattr(va, "workflow_engine", None)
            if eng is not None and getattr(eng, "mode", None) == "dbos" and eng._dbos:
                eng._dbos.shutdown()
        except Exception as e:
            print(f"[DBOS] shutdown error: {e}")
```

Confirm the engine is constructed once (not per-request) so DBOS launches once. If `voice/voice_assistant.py:674` constructs the engine, that single construction is the launch site — verify there is exactly one.

- [ ] **Step 6: Commit**

```bash
git add tools/workflows.py web/server.py tests/test_workflow_dbos.py
git commit -m "feat: engine dbos/sqlite mode switch + DBOS-driven run path + lifespan launch/shutdown"
```

---

## Task D4: DBOS crash-recovery test — committed step not re-run + taint-held send survives

**Files:**
- Create: `tests/fixtures/dbos_workflow_runner.py`
- Create: `tests/test_workflow_dbos_recovery.py`

**Interfaces:**
- Consumes: the DBOS execution layer (D2) + engine dbos mode (D3) via a child process pointed at a temp `jarvis_dbos.db` and temp `jarvis.db`, mirroring the sqlite crash test.
- Produces: proof that under a real `kill -9`, a committed DBOS step is not re-executed on recovery, and that a FIDES-gated send stays HELD on a tainted recovered run.

**Design:** The child builds a `WorkflowEngine(mode="dbos")` against temp DBs, defines a 3-step workflow whose step 0 (`notify "step0"`) appends to a counter, step 1 (`notify "SLEEP"`) writes a marker and sleeps 30s. Uses a fixed `SetWorkflowID`. Parent waits for the marker, `kill -9`, relaunches (DBOS auto-recovers on launch), awaits the recovered result, asserts counter still 1. A second scenario seeds a workflow whose step 0 is a `research` step that taints and a later `message` step, crash+recover, assert the send is HELD.

- [ ] **Step 1: Write the child runner**

```python
# tests/fixtures/dbos_workflow_runner.py
"""Child process for DBOS crash-recovery tests. Usage:
    python dbos_workflow_runner.py <jarvis_db> <dbos_db> <statedir> <wfid> <run|recover>
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import memory.memory as mm

SLEEP = 30


def main():
    jarvis_db, dbos_db, statedir, wfid, mode = sys.argv[1:6]
    mm.DB_PATH = Path(jarvis_db)
    os.environ["JARVIS_WORKFLOW_STORE"] = "dbos"
    Path(statedir).mkdir(parents=True, exist_ok=True)
    counter = Path(statedir) / "counter.txt"
    marker = Path(statedir) / "marker.txt"

    def notify(msg):
        if msg == "step0":
            with open(counter, "a") as f:
                f.write("x"); f.flush(); os.fsync(f.fileno())
        elif msg == "SLEEP" and mode == "run":
            marker.write_text("started")
            time.sleep(SLEEP)   # parent kill -9 lands here

    # Build the engine in dbos mode against the temp DBOS file.
    from tools import workflow_dbos
    from tools.workflows import WorkflowEngine
    eng = WorkflowEngine(notify_fn=notify, defer_dbos_launch=True)
    workflow_dbos.set_engine(eng)
    workflow_dbos.init_and_launch(Path(dbos_db))   # launch() auto-recovers on 'recover'

    steps = [{"type": "notify", "message": "step0"},
             {"type": "notify", "message": "SLEEP"}]
    eng.save_workflow("crashwf", "d", "manual", None, steps)

    from dbos import DBOS, SetWorkflowID
    if mode == "run":
        with SetWorkflowID(wfid):
            workflow_dbos.dbos_workflow("crashwf", steps, {})
    elif mode == "recover":
        DBOS.retrieve_workflow(wfid).get_result()   # block until recovery finishes


if __name__ == "__main__":
    main()
```

Note: the implementer must confirm `WorkflowEngine(defer_dbos_launch=True)` then explicit `init_and_launch` is the correct single-launch sequence (avoid double `DBOS(...)`); if the engine already launches, drop the explicit call. The engine's `notify_fn` is set via constructor; ensure `set_engine` points DBOS at THIS engine instance.

- [ ] **Step 2: Write the crash test**

```python
# tests/test_workflow_dbos_recovery.py
import subprocess
import sys
import time
from pathlib import Path

RUNNER = Path(__file__).parent / "fixtures" / "dbos_workflow_runner.py"


def test_dbos_committed_step_not_reexecuted_after_kill(tmp_path):
    jarvis_db = tmp_path / "jarvis.db"
    dbos_db = tmp_path / "jarvis_dbos.db"
    statedir = tmp_path / "state"
    wfid = "dbos-crash-test-1"
    counter = statedir / "counter.txt"
    marker = statedir / "marker.txt"

    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "run"]
    )
    try:
        for _ in range(400):
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists(), "child never reached step1"
        proc.kill()
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert counter.read_text() == "x"   # step0 ran once pre-crash

    r = subprocess.run(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "recover"],
        timeout=60,
    )
    assert r.returncode == 0
    assert counter.read_text() == "x", "committed DBOS step0 was re-executed on recovery"
```

- [ ] **Step 3: Run**

Run: `.venv/bin/python -m pytest tests/test_workflow_dbos_recovery.py::test_dbos_committed_step_not_reexecuted_after_kill -v`
Expected: PASS (counter stays `x`). If FAIL with `counter == "xx"` → DBOS is re-running a committed step: stop, investigate memoization / SetWorkflowID correlation. If recovery hangs → verify `get_result()` and that `init_and_launch` recovers the pinned version.

- [ ] **Step 4: Add the taint-held-send recovery scenario**

Extend the runner to support a second workflow (`research` step 0 that taints, `message` step 1), and add a test asserting the message is HELD after crash+recovery (stub `tools.imessage` in the child so a real send raises). Mirror `test_resumed_tainted_run_holds_gated_send` from the sqlite suite. Assert the recovered result contains `"HELD"`.

Run: `.venv/bin/python -m pytest tests/test_workflow_dbos_recovery.py -v`
Expected: PASS (both scenarios).

- [ ] **Step 5: Commit**

```bash
git add tests/fixtures/dbos_workflow_runner.py tests/test_workflow_dbos_recovery.py
git commit -m "test: DBOS kill -9 recovery — committed step not re-run + tainted send held on recovery"
```

---

## Task D5: Code-change + restart recovery test (the pinned-version guarantee)

**Files:**
- Modify: `tests/test_workflow_dbos_recovery.py`
- Test fixture: reuse/extend `tests/fixtures/dbos_workflow_runner.py`

**Interfaces:**
- Consumes: the DBOS runner + `APPLICATION_VERSION`.
- Produces: proof that a workflow interrupted by a crash still recovers after the code changes between crash and restart — because the version is a pinned constant, not the default code-hash. This is the guarantee the plain `kill -9` test cannot cover (code is identical across its two runs).

**Design:** The runner already reads a stable pinned `APPLICATION_VERSION`. To simulate a self-coder edit between crash and restart, the recover-phase process runs with a modified copy of the step/workflow source whose *default* DBOS version would differ, but the pinned version is unchanged. Two ways to realize this; use the one that is robust in-repo:
- (a) The runner's workflow body reads an env flag `DBOS_EXTRA=1` on the recover run that executes an extra no-op line (as the spike's `dynamic_workflow` did), so the *source that DBOS would hash by default* differs between run and recover, while the pinned `application_version` is identical. Assert recovery still completes.
- Plus a unit assertion (already in D1) that `APPLICATION_VERSION` is a hardcoded constant, so the pin cannot silently become derived.

- [ ] **Step 1: Add the env-gated no-op to the runner**

In `dbos_workflow_runner.py`, inside the recover branch (or in a small wrapper workflow), gate an extra statement on `os.environ.get("DBOS_CODECHANGE") == "1"` so the recover-phase process's workflow source differs from the run-phase (simulating a code edit). Confirm the pinned `application_version` is passed identically in both phases.

- [ ] **Step 2: Write the test**

```python
# append to tests/test_workflow_dbos_recovery.py
import os


def test_pinned_version_recovers_across_code_change(tmp_path):
    jarvis_db = tmp_path / "jarvis.db"
    dbos_db = tmp_path / "jarvis_dbos.db"
    statedir = tmp_path / "state"
    wfid = "dbos-codechange-1"
    counter = statedir / "counter.txt"
    marker = statedir / "marker.txt"

    # run phase — normal code, crash mid-step
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "run"]
    )
    try:
        for _ in range(400):
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists()
        proc.kill(); proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert counter.read_text() == "x"

    # recover phase — SIMULATED CODE CHANGE (DBOS_CODECHANGE=1), same pinned version
    env = dict(os.environ, DBOS_CODECHANGE="1")
    r = subprocess.run(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "recover"],
        timeout=60, env=env,
    )
    assert r.returncode == 0
    # recovery still happened despite the code change → pinned version worked;
    # committed step0 still not re-run.
    assert counter.read_text() == "x"
```

- [ ] **Step 3: Run**

Run: `.venv/bin/python -m pytest tests/test_workflow_dbos_recovery.py::test_pinned_version_recovers_across_code_change -v`
Expected: PASS — the pending workflow recovers to completion even though the recover-phase source differs, because `application_version` is pinned. (If it FAILS by hanging / not recovering, the pin is not taking effect — verify `build_config` sets `application_version` and that both phases pass it identically.)

- [ ] **Step 4: Commit**

```bash
git add tests/test_workflow_dbos_recovery.py tests/fixtures/dbos_workflow_runner.py
git commit -m "test: pinned application_version recovers a pending workflow across a code change"
```

---

## Task D6: Live server verification + eval-gate non-regression + restart

**Files:** none (verification only), plus any small fix surfaced.

- [ ] **Step 1: Restart the server in dbos mode and confirm health + DBOS launch**

```bash
./jarvis_ctl.sh restart
sleep 8
curl -s -o /dev/null -w "HTTP %{http_code}\n" http://127.0.0.1:8000/
```
Confirm in the log: DBOS launched (its startup line), `✅ Workflow scheduler started`, and NO `_resume_interrupted` activity (suppressed in dbos mode). Confirm `memory/jarvis_dbos.db` was created and `memory/jarvis.db` was NOT used by DBOS.

- [ ] **Step 2: Drive one workflow end-to-end against the running server**

Trigger a simple existing workflow (e.g. via the workflow command route or a direct engine call in a `.venv/bin/python` one-liner against a throwaway engine in dbos mode) and confirm it completes and its status is recorded in `jarvis_dbos.db`.

- [ ] **Step 3: Eval-harness (#2) non-regression**

Run the eval harness gate per `evals/README.md` (scoped) and confirm zero known-good regression + judge mean ≥ 0.80 — proving the workflow-internals change didn't perturb routing/judge.

- [ ] **Step 4: Full DBOS + sqlite suite green**

Run: `.venv/bin/python -m pytest tests/test_workflow_dbos.py tests/test_workflow_dbos_recovery.py tests/test_workflow_store.py tests/test_workflow_crash_recovery.py -v`
Expected: all pass (dbos path + untouched sqlite path).

- [ ] **Step 5: Commit any fix; otherwise done.**

---

## Self-Review notes (author)

- **Spec coverage:** taint-through-returns (D2) · dynamic generic step/workflow (D2) · pinned version constant + mandatory (D1, D5) · own DBOS file not jarvis.db (D1, D4) · terminal-failure catch-inside (D2) · recovery-hook suppression in dbos mode (D3) · env switch default dbos (D3) · server lifespan launch/shutdown (D3) · real kill -9 exactly-once (D4) · **code-change+restart pinned-version recovery (D5, user-emphasized)** · eval-gate non-regression + live restart (D6). All present.
- **Grounded in the spike:** all DBOS API calls (`DBOSConfig`, `SetWorkflowID`, `retrieve_workflow().get_result()`, `list_workflows`, dict-in/out steps, module-global engine) are copied from `scratchpad/dbos_spike/app.py`, which ran under real SIGKILL. Two API details flagged for the implementer to confirm against the installed package: the `list_workflows` status-filter kwarg (D2) and the single-launch sequence with `defer_dbos_launch` (D3/D4).
- **Isolation:** every test points DBOS at a temp `jarvis_dbos.db` and `memory.memory.DB_PATH` at a temp file; no test touches `memory/jarvis.db` or `memory/jarvis_dbos.db`.
- **Fallback intact:** sqlite mode and the landed `SqliteWorkflowStore` + passive loop are unchanged; D3 Step 4 re-runs the 15 landed store tests as a regression guard.
