# Workflow Durability Seam + DBOS Eval — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Introduce a thin, storage-agnostic durability seam under the workflow engine, back it with a durable SQLite store (crash-resumable, taint-preserving), then evaluate DBOS as a drop-in swap behind that seam and adopt-or-reject on live evidence.

**Architecture:** A `WorkflowStore` interface carries per-step progress, recorded results, and accumulated FIDES taint. `run_workflow` calls only the interface; it keeps all domain logic (step ordering, `_run_step`, FIDES). `SqliteWorkflowStore` (via existing `get_connection()`) is the first backing and gives real crash-resume immediately. A gated, isolated DBOS spike decides whether a `DbosWorkflowStore` replaces it behind the same interface.

**Tech Stack:** Python 3, stdlib `sqlite3` via `memory.memory.get_connection()`, `pytest`. DBOS (`dbos-transact-py`) evaluated in an isolated throwaway venv only.

## Global Constraints

- Tables live in the production DB **`memory/jarvis.db`** (what `config.DB_PATH` resolves to), **not** the 0-byte stray `jarvis.db` at repo root.
- **No WAL mode** is set anywhere today (`get_connection()` uses the default rollback journal) — do not assume WAL; do not silently enable it.
- Scoped `pytest` only — e.g. `pytest tests/test_workflow_store.py`, **never** unscoped `pytest tests/`.
- `git add` **touched files only**, never `-A`.
- Exactly-once guarantee is **"committed steps never re-run"**: `record_step` commits *after* a step returns. External side effects are at-least-once at the crash boundary (matches DBOS's real guarantee). Do not claim at-most-once.
- Taint is **fail-safe and monotonic**: a run never un-taints; a resumed run inherits prior taint.
- DBOS is evaluated in an **isolated venv** against a **throwaway SQLite file in the scratchpad** — never `jarvis.db`, never the running server.
- Scratchpad for temp files: `<scratchpad>`
- Decision point (Task 7) is **stop-and-report, not push-through**: if a DBOS claim fails, document evidence and keep `SqliteWorkflowStore`.

## File Structure

- `tools/workflow_store.py` — **Create.** `WorkflowRunState` dataclass, `WorkflowStore` ABC, `SqliteWorkflowStore` backing. Sole owner of persistence.
- `tools/workflows.py` — **Modify.** `WorkflowEngine.__init__` takes a `store`; `run_workflow` sits on the interface (fresh + resume paths); add module-level `_reconstruct_taint`; `WorkflowScheduler.start()` gains a startup resume hook.
- `tests/test_workflow_store.py` — **Create.** Unit tests for the store + engine integration (persist, resume-skips-completed, taint reconstruction, resumed-tainted-holds-send).
- `tests/test_workflow_crash_recovery.py` — **Create.** Real `kill -9` subprocess durability test.
- `tests/fixtures/crash_workflow_runner.py` — **Create.** Child-process runner for the crash test.
- `scratchpad/dbos_eval/` — **Create (scratchpad).** Isolated DBOS spike venv + harness. Not in the repo test suite.
- `docs/superpowers/specs/2026-07-10-dbos-eval-report.md` — **Create.** DBOS eval findings + adopt/reject decision (committed).

---

## Task 1: `WorkflowStore` interface + `SqliteWorkflowStore` (schema, start_run, get_state)

**Files:**
- Create: `tools/workflow_store.py`
- Test: `tests/test_workflow_store.py`

**Interfaces:**
- Produces:
  - `WorkflowRunState` dataclass: `run_id:str, name:str, status:str, steps:list[dict], completed_indexes:set[int], step_results:dict[int,str], tainted:bool, taint_sources:list[str], summary:str|None`.
  - `WorkflowStore` ABC with abstract `start_run(name, steps, input_context) -> str`, `record_step(run_id, step_index, step_type, result, tainted, taint_sources) -> None`, `get_state(run_id) -> WorkflowRunState`, `complete_run(run_id, summary) -> None`, `list_interrupted() -> list[str]`.
  - `SqliteWorkflowStore(WorkflowStore)` implementing them against `memory.memory.get_connection()`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_workflow_store.py
import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    # Isolate the DB: get_connection() reads memory.memory.DB_PATH at call time.
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    from tools.workflow_store import SqliteWorkflowStore
    return SqliteWorkflowStore()


def test_start_run_and_get_state(store):
    steps = [{"type": "notify", "message": "hi"}]
    run_id = store.start_run("wf", steps, {"k": "v"})
    assert isinstance(run_id, str) and run_id
    st = store.get_state(run_id)
    assert st.run_id == run_id
    assert st.name == "wf"
    assert st.status == "running"
    assert st.steps == steps
    assert st.completed_indexes == set()
    assert st.step_results == {}
    assert st.tainted is False
    assert st.taint_sources == []


def test_get_state_unknown_raises(store):
    with pytest.raises(KeyError):
        store.get_state("does-not-exist")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_workflow_store.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'tools.workflow_store'`.

- [ ] **Step 3: Write minimal implementation**

```python
# tools/workflow_store.py
"""Durable persistence seam under the workflow engine.

The WorkflowStore interface lets run_workflow track per-step progress, recorded
results, and accumulated FIDES taint without knowing the storage mechanism.
SqliteWorkflowStore is the first backing (durable via memory/jarvis.db); a
DbosWorkflowStore may replace it behind the same interface if the DBOS evaluation
clears its gate.
"""
from __future__ import annotations

import json
import sys
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))
from memory.memory import get_connection


@dataclass
class WorkflowRunState:
    run_id: str
    name: str
    status: str                      # 'running' | 'complete'
    steps: list[dict]
    completed_indexes: set[int]
    step_results: dict[int, str]
    tainted: bool
    taint_sources: list[str]
    summary: str | None = None


class WorkflowStore(ABC):
    @abstractmethod
    def start_run(self, name: str, steps: list[dict], input_context: dict) -> str: ...

    @abstractmethod
    def record_step(self, run_id: str, step_index: int, step_type: str,
                    result: str, tainted: bool, taint_sources: list[str]) -> None: ...

    @abstractmethod
    def get_state(self, run_id: str) -> WorkflowRunState: ...

    @abstractmethod
    def complete_run(self, run_id: str, summary: str) -> None: ...

    @abstractmethod
    def list_interrupted(self) -> list[str]: ...


class SqliteWorkflowStore(WorkflowStore):
    def __init__(self):
        self._ensure_tables()

    def _ensure_tables(self):
        conn = get_connection()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS workflow_runs (
                run_id             TEXT PRIMARY KEY,
                name               TEXT NOT NULL,
                status             TEXT NOT NULL,
                input_json         TEXT NOT NULL,
                steps_json         TEXT NOT NULL,
                tainted            INTEGER NOT NULL DEFAULT 0,
                taint_sources_json TEXT NOT NULL DEFAULT '[]',
                summary            TEXT,
                created_at         TEXT DEFAULT (datetime('now')),
                updated_at         TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS workflow_steps (
                run_id     TEXT NOT NULL,
                step_index INTEGER NOT NULL,
                step_type  TEXT,
                result     TEXT,
                tainted    INTEGER NOT NULL DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (run_id, step_index)
            )
        """)
        conn.commit()
        conn.close()

    def start_run(self, name: str, steps: list[dict], input_context: dict) -> str:
        run_id = uuid.uuid4().hex
        conn = get_connection()
        conn.execute(
            "INSERT INTO workflow_runs "
            "(run_id, name, status, input_json, steps_json, tainted, taint_sources_json, updated_at) "
            "VALUES (?, ?, 'running', ?, ?, 0, '[]', ?)",
            (run_id, name, json.dumps(input_context), json.dumps(steps),
             datetime.now().isoformat()),
        )
        conn.commit()
        conn.close()
        return run_id

    def get_state(self, run_id: str) -> WorkflowRunState:
        conn = get_connection()
        run = conn.execute(
            "SELECT * FROM workflow_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if run is None:
            conn.close()
            raise KeyError(f"No workflow run {run_id}")
        step_rows = conn.execute(
            "SELECT step_index, result FROM workflow_steps WHERE run_id = ? ORDER BY step_index",
            (run_id,),
        ).fetchall()
        conn.close()
        completed = {r["step_index"] for r in step_rows}
        results = {r["step_index"]: r["result"] for r in step_rows}
        return WorkflowRunState(
            run_id=run_id,
            name=run["name"],
            status=run["status"],
            steps=json.loads(run["steps_json"]),
            completed_indexes=completed,
            step_results=results,
            tainted=bool(run["tainted"]),
            taint_sources=json.loads(run["taint_sources_json"]),
            summary=run["summary"],
        )

    # record_step / complete_run / list_interrupted added in Task 2.
    def record_step(self, run_id, step_index, step_type, result, tainted, taint_sources):
        raise NotImplementedError

    def complete_run(self, run_id, summary):
        raise NotImplementedError

    def list_interrupted(self):
        raise NotImplementedError
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_workflow_store.py -v`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
git add tools/workflow_store.py tests/test_workflow_store.py
git commit -m "feat: WorkflowStore interface + SqliteWorkflowStore start_run/get_state"
```

---

## Task 2: `record_step`, `complete_run`, `list_interrupted`

**Files:**
- Modify: `tools/workflow_store.py` (replace the three `NotImplementedError` stubs)
- Test: `tests/test_workflow_store.py`

**Interfaces:**
- Consumes: `SqliteWorkflowStore`, `WorkflowRunState` (Task 1).
- Produces: working `record_step(run_id, step_index, step_type, result, tainted, taint_sources)`, `complete_run(run_id, summary)`, `list_interrupted() -> list[str]`. `record_step` is idempotent per `(run_id, step_index)` and merges taint **monotonically** (a run never un-taints; `taint_sources` are unioned, order-preserving).

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_workflow_store.py
def test_record_step_and_complete(store):
    run_id = store.start_run("wf", [{"type": "notify"}, {"type": "notify"}], {})
    store.record_step(run_id, 0, "notify", "did 0", False, [])
    store.record_step(run_id, 1, "notify", "did 1", False, [])
    st = store.get_state(run_id)
    assert st.completed_indexes == {0, 1}
    assert st.step_results == {0: "did 0", 1: "did 1"}
    assert st.tainted is False
    store.complete_run(run_id, "all done")
    done = store.get_state(run_id)
    assert done.status == "complete"
    assert done.summary == "all done"


def test_record_step_idempotent(store):
    run_id = store.start_run("wf", [{"type": "notify"}], {})
    store.record_step(run_id, 0, "notify", "first", False, [])
    store.record_step(run_id, 0, "notify", "second", False, [])  # re-record same index
    st = store.get_state(run_id)
    assert st.completed_indexes == {0}          # no duplicate row
    assert st.step_results[0] == "second"       # last write wins


def test_taint_is_monotonic(store):
    run_id = store.start_run("wf", [{"type": "research"}, {"type": "message"}], {})
    store.record_step(run_id, 0, "research", "r", True, ["research"])
    store.record_step(run_id, 1, "message", "m", False, [])  # clean step must NOT un-taint
    st = store.get_state(run_id)
    assert st.tainted is True
    assert st.taint_sources == ["research"]


def test_list_interrupted(store):
    r1 = store.start_run("a", [{}], {})
    r2 = store.start_run("b", [{}], {})
    store.complete_run(r2, "done")
    assert store.list_interrupted() == [r1]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_workflow_store.py -v`
Expected: FAIL — the four new tests raise `NotImplementedError`.

- [ ] **Step 3: Write minimal implementation**

Replace the three stub methods in `tools/workflow_store.py` with:

```python
    def record_step(self, run_id: str, step_index: int, step_type: str,
                    result: str, tainted: bool, taint_sources: list[str]) -> None:
        conn = get_connection()
        row = conn.execute(
            "SELECT tainted, taint_sources_json FROM workflow_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        existing_tainted = bool(row["tainted"]) if row else False
        existing_sources = json.loads(row["taint_sources_json"]) if row else []
        new_tainted = existing_tainted or bool(tainted)
        # order-preserving union — dict.fromkeys keeps first-seen order, dedupes.
        merged_sources = list(dict.fromkeys(existing_sources + list(taint_sources or [])))
        conn.execute(
            "INSERT INTO workflow_steps (run_id, step_index, step_type, result, tainted) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, step_index) DO UPDATE SET "
            "step_type = excluded.step_type, result = excluded.result, tainted = excluded.tainted",
            (run_id, step_index, step_type, result, 1 if tainted else 0),
        )
        conn.execute(
            "UPDATE workflow_runs SET tainted = ?, taint_sources_json = ?, updated_at = ? "
            "WHERE run_id = ?",
            (1 if new_tainted else 0, json.dumps(merged_sources),
             datetime.now().isoformat(), run_id),
        )
        conn.commit()   # single commit: step row + run taint land atomically
        conn.close()

    def complete_run(self, run_id: str, summary: str) -> None:
        conn = get_connection()
        conn.execute(
            "UPDATE workflow_runs SET status = 'complete', summary = ?, updated_at = ? "
            "WHERE run_id = ?",
            (summary, datetime.now().isoformat(), run_id),
        )
        conn.commit()
        conn.close()

    def list_interrupted(self) -> list[str]:
        conn = get_connection()
        rows = conn.execute(
            "SELECT run_id FROM workflow_runs WHERE status = 'running' ORDER BY created_at"
        ).fetchall()
        conn.close()
        return [r["run_id"] for r in rows]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_workflow_store.py -v`
Expected: PASS (6 passed).

- [ ] **Step 5: Commit**

```bash
git add tools/workflow_store.py tests/test_workflow_store.py
git commit -m "feat: record_step (idempotent, monotonic taint) + complete_run + list_interrupted"
```

---

## Task 3: `_reconstruct_taint` helper

**Files:**
- Modify: `tools/workflows.py` (add module-level function + imports)
- Test: `tests/test_workflow_store.py`

**Interfaces:**
- Consumes: `WorkflowRunState` (Task 1), `TurnTaint` (`core/turn_taint.py`).
- Produces: `_reconstruct_taint(state: WorkflowRunState) -> TurnTaint` — returns a `TurnTaint` that is tainted with `state.taint_sources` iff `state.tainted`, else clean. Fail-safe: never produces a clean turn from a tainted state.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_workflow_store.py
def test_reconstruct_taint_carries_taint():
    from tools.workflows import _reconstruct_taint
    from tools.workflow_store import WorkflowRunState
    state = WorkflowRunState("r", "w", "running", [], set(), {}, True, ["research"])
    turn = _reconstruct_taint(state)
    assert turn.tainted is True
    assert turn.sources == ["research"]


def test_reconstruct_taint_clean_stays_clean():
    from tools.workflows import _reconstruct_taint
    from tools.workflow_store import WorkflowRunState
    state = WorkflowRunState("r", "w", "running", [], set(), {}, False, [])
    turn = _reconstruct_taint(state)
    assert turn.tainted is False
    assert turn.sources == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_workflow_store.py::test_reconstruct_taint_carries_taint tests/test_workflow_store.py::test_reconstruct_taint_clean_stays_clean -v`
Expected: FAIL — `ImportError: cannot import name '_reconstruct_taint'`.

- [ ] **Step 3: Write minimal implementation**

In `tools/workflows.py`, add to the imports near the top (after the existing `from core.turn_taint import TurnTaint, fides_check`):

```python
from tools.workflow_store import SqliteWorkflowStore, WorkflowStore, WorkflowRunState
```

Then add this module-level function (place it above `class WorkflowEngine`):

```python
def _reconstruct_taint(state: WorkflowRunState) -> TurnTaint:
    """Rebuild a TurnTaint from persisted run state on resume. Fail-safe: a run that
    was tainted stays tainted (with its recorded sources); a clean run stays clean. A
    clean turn is never resurrected from a tainted run."""
    turn = TurnTaint()
    if state.tainted:
        turn.tainted = True
        turn.sources = list(state.taint_sources)
    return turn
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_workflow_store.py::test_reconstruct_taint_carries_taint tests/test_workflow_store.py::test_reconstruct_taint_clean_stays_clean -v`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
git add tools/workflows.py tests/test_workflow_store.py
git commit -m "feat: _reconstruct_taint — fail-safe taint rebuild for workflow resume"
```

---

## Task 4: `run_workflow` on the store — fresh-run path

**Files:**
- Modify: `tools/workflows.py` (`WorkflowEngine.__init__` `tools/workflows.py:42`, `run_workflow` `tools/workflows.py:92-129`)
- Test: `tests/test_workflow_store.py`

**Interfaces:**
- Consumes: `SqliteWorkflowStore`, `_reconstruct_taint` (Tasks 1–3).
- Produces: `WorkflowEngine(gmail=None, calendar=None, research=None, notify_fn=None, store=None)` (defaults `store` to `SqliteWorkflowStore()`); `run_workflow(name, context=None, run_id=None)` persisting per-step state on the fresh path (`run_id=None`). Resume path (`run_id` set) added in Task 5.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_workflow_store.py
def test_run_workflow_persists_and_completes(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    from tools.workflows import WorkflowEngine
    from memory.memory import get_connection

    spoken = []
    eng = WorkflowEngine(notify_fn=lambda m: spoken.append(m))
    eng.save_workflow("greet", "d", "manual", None,
                      [{"type": "notify", "message": "one"},
                       {"type": "notify", "message": "two"}])

    summary = eng.run_workflow("greet")

    assert "complete" in summary
    assert spoken == ["one", "two"]              # both steps executed, in order
    assert eng.store.list_interrupted() == []    # run marked complete, not left running

    conn = get_connection()
    n_steps = conn.execute("SELECT COUNT(*) c FROM workflow_steps").fetchone()["c"]
    n_runs = conn.execute(
        "SELECT COUNT(*) c FROM workflow_runs WHERE status='complete'").fetchone()["c"]
    conn.close()
    assert n_steps == 2                          # each step recorded
    assert n_runs == 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_workflow_store.py::test_run_workflow_persists_and_completes -v`
Expected: FAIL — `TypeError: __init__() got an unexpected keyword argument 'store'` (or `run_workflow` not persisting steps → `n_steps == 0`).

- [ ] **Step 3: Write minimal implementation**

Change `WorkflowEngine.__init__` (`tools/workflows.py:42`):

```python
    def __init__(self, gmail=None, calendar=None, research=None, notify_fn=None, store=None):
        _ensure_table()
        self.gmail = gmail
        self.calendar = calendar
        self.research = research
        self.notify_fn = notify_fn  # callback(text) to speak/push notification
        self.store: WorkflowStore = store or SqliteWorkflowStore()
```

Replace `run_workflow` (`tools/workflows.py:92-129`) with:

```python
    def run_workflow(self, name: str, context: dict | None = None,
                     run_id: str | None = None) -> str:
        workflow = self.load_workflow(name)
        if not workflow:
            return f"No workflow named '{name}' found."

        context = context or {}

        # FIDES turn boundary: one workflow run is one turn. Taint accumulates across
        # steps and is persisted, so it survives a crash/resume (see Task 5).
        if run_id is None:
            steps = workflow["steps"]
            run_id = self.store.start_run(workflow["name"], steps, context)
            turn = TurnTaint()
            completed: set[int] = set()
        else:
            state = self.store.get_state(run_id)
            steps = state.steps                      # authoritative snapshot from start_run
            turn = _reconstruct_taint(state)         # fail-safe taint rebuild
            completed = state.completed_indexes
            for idx, res in state.step_results.items():
                context[f"step_{idx + 1}_result"] = res

        results = []
        tag = " [resume]" if completed else ""
        print(f"[Workflow] Running '{name}' ({len(steps)} steps){tag}")

        for i, step in enumerate(steps):
            step_type = step.get("type", "")
            if i in completed:
                print(f"[Workflow] Step {i+1}: {step_type} (already done, skipping)")
                results.append(f"Step {i+1} ({step_type}): {context.get(f'step_{i+1}_result', '')}")
                continue
            print(f"[Workflow] Step {i+1}: {step_type}")
            try:
                result = self._run_step(step, context, turn)
                results.append(f"Step {i+1} ({step_type}): {result}")
            except Exception as e:
                result = f"failed: {e}"
                results.append(f"Step {i+1} ({step_type}) failed: {e}")
            context[f"step_{i+1}_result"] = result
            # Record AFTER the step returns: the commit boundary is what makes a
            # committed step never re-run on resume (exactly-once for recorded state).
            self.store.record_step(run_id, i, step_type, result, turn.tainted, list(turn.sources))

        summary = f"Workflow '{name}' complete. " + " | ".join(results)
        self.store.complete_run(run_id, summary)

        # Keep the definition-level counters (unchanged behavior).
        conn = get_connection()
        conn.execute(
            "UPDATE workflows SET run_count = run_count + 1, last_run = ? WHERE name = ? COLLATE NOCASE",
            (datetime.now().isoformat(), workflow["name"]),
        )
        conn.commit()
        conn.close()
        return summary
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_workflow_store.py::test_run_workflow_persists_and_completes -v`
Expected: PASS.

- [ ] **Step 5: Run the full store suite to confirm no regression**

Run: `pytest tests/test_workflow_store.py -v`
Expected: PASS (all prior tests still green).

- [ ] **Step 6: Commit**

```bash
git add tools/workflows.py tests/test_workflow_store.py
git commit -m "feat: run_workflow persists per-step state via WorkflowStore (fresh path)"
```

---

## Task 5: Resume path + startup resume hook

**Files:**
- Modify: `tools/workflows.py` (`WorkflowScheduler.start` `tools/workflows.py:247-250`; add `_resume_interrupted`)
- Test: `tests/test_workflow_store.py`

**Interfaces:**
- Consumes: `run_workflow(name, run_id=...)` resume path (already implemented in Task 4), `store.list_interrupted`, `store.get_state`.
- Produces: `WorkflowScheduler._resume_interrupted()` called from `WorkflowScheduler.start()` before the schedule loop; resumes each interrupted run, guarded per-run.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_workflow_store.py
def test_resume_skips_completed_step(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    from tools.workflows import WorkflowEngine

    spoken = []
    eng = WorkflowEngine(notify_fn=lambda m: spoken.append(m))
    steps = [{"type": "notify", "message": "one"}, {"type": "notify", "message": "two"}]
    eng.save_workflow("greet", "d", "manual", None, steps)

    # Simulate an interrupted run: step 0 already completed and recorded.
    run_id = eng.store.start_run("greet", steps, {})
    eng.store.record_step(run_id, 0, "notify", "Notified: one", False, [])

    spoken.clear()
    eng.run_workflow("greet", run_id=run_id)

    assert spoken == ["two"]                       # only the uncompleted step runs
    assert eng.store.get_state(run_id).status == "complete"


def test_resumed_tainted_run_holds_gated_send(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    import sys, types
    # Stub tools.imessage so the message branch's top-of-branch import is inert and
    # any actual send would fail loudly (it must NOT be reached).
    stub = types.ModuleType("tools.imessage")
    def _boom(*a, **k):
        raise AssertionError("send_message must not fire on a tainted resumed run")
    stub.send_message = _boom
    stub.draft_reply = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "tools.imessage", stub)

    from tools.workflows import WorkflowEngine
    eng = WorkflowEngine()
    steps = [{"type": "research", "topic": "x"},
             {"type": "message", "to": "Mom", "content": "hi"}]
    eng.save_workflow("rp", "d", "manual", None, steps)

    # Interrupted run: research step done and it TAINTED the run.
    run_id = eng.store.start_run("rp", steps, {})
    eng.store.record_step(run_id, 0, "research", "tainted result", True, ["research"])

    result = eng.run_workflow("rp", run_id=run_id)
    assert "HELD" in result                        # FIDES held the send on the tainted resume


def test_scheduler_resumes_interrupted_on_start(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    from tools.workflows import WorkflowEngine, WorkflowScheduler

    spoken = []
    eng = WorkflowEngine(notify_fn=lambda m: spoken.append(m))
    steps = [{"type": "notify", "message": "one"}, {"type": "notify", "message": "two"}]
    eng.save_workflow("greet", "d", "manual", None, steps)
    run_id = eng.store.start_run("greet", steps, {})
    eng.store.record_step(run_id, 0, "notify", "Notified: one", False, [])

    # Exercise ONLY the resume hook (not the 60s loop / daemon thread).
    WorkflowScheduler(eng)._resume_interrupted()

    assert spoken == ["two"]
    assert eng.store.list_interrupted() == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_workflow_store.py::test_scheduler_resumes_interrupted_on_start -v`
Expected: FAIL — `AttributeError: 'WorkflowScheduler' object has no attribute '_resume_interrupted'`. (The two resume-path tests may already pass from Task 4's resume code; the scheduler test drives the new hook.)

- [ ] **Step 3: Write minimal implementation**

Replace `WorkflowScheduler.start` (`tools/workflows.py:247-250`) and add `_resume_interrupted`:

```python
    def start(self):
        self._resume_interrupted()
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()
        print("✅ Workflow scheduler started")

    def _resume_interrupted(self):
        """On boot, finish any workflow run left 'running' by a crash/restart. Each
        run is resumed independently so one bad run cannot block the others or the
        scheduler."""
        try:
            interrupted = self.engine.store.list_interrupted()
        except Exception as e:
            print(f"[Scheduler] Could not list interrupted runs: {e}")
            return
        for run_id in interrupted:
            try:
                state = self.engine.store.get_state(run_id)
                print(f"[Scheduler] Resuming interrupted workflow '{state.name}' ({run_id})")
                self.engine.run_workflow(state.name, run_id=run_id)
            except Exception as e:
                print(f"[Scheduler] Failed to resume {run_id}: {e}")
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_workflow_store.py -v`
Expected: PASS (all tests, including the three new resume tests).

- [ ] **Step 5: Commit**

```bash
git add tools/workflows.py tests/test_workflow_store.py
git commit -m "feat: workflow resume path + scheduler startup resume of interrupted runs"
```

---

## Task 6: Real `kill -9` crash-recovery test (live durability proof)

**Files:**
- Create: `tests/fixtures/crash_workflow_runner.py`
- Create: `tests/test_workflow_crash_recovery.py`

**Interfaces:**
- Consumes: `WorkflowEngine`, `SqliteWorkflowStore` via a child process pointed at a temp DB.
- Produces: proof that a step **committed** before a forced `kill -9` is **not re-executed** on resume, using a real subprocess (not a mocked crash).

**Design:** The child runs a 2-step workflow. Step 0 (`notify "step0"`) appends one char to a counter file, then is committed by `record_step`. Step 1 (`notify "SLEEP"`) writes a marker file and sleeps 30s. The parent waits for the marker (proving step 0 committed and step 1 in progress), `kill -9`s the child, then relaunches in `resume` mode. On resume, step 0 must be skipped — so the counter file still holds exactly one char. If exactly-once were broken, step 0 would re-run and the counter would grow.

- [ ] **Step 1: Write the child runner**

```python
# tests/fixtures/crash_workflow_runner.py
"""Child process for the crash-recovery test. Usage:
    python crash_workflow_runner.py <db_path> <counter_path> <marker_path> <run|resume>
"""
import sys
import time
from pathlib import Path

# Make the repo importable and point the DB at the test file BEFORE importing engine.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import memory.memory as mm

MODE_SLEEP_SECONDS = 30


def main():
    db_path, counter_path, marker_path, mode = sys.argv[1:5]
    mm.DB_PATH = Path(db_path)                      # get_connection() reads this at call time
    from tools.workflows import WorkflowEngine

    def notify_run(msg):
        if msg == "step0":
            with open(counter_path, "a") as f:
                f.write("x")
        elif msg == "SLEEP":
            Path(marker_path).write_text("started")   # signal parent: step0 committed, step1 live
            time.sleep(MODE_SLEEP_SECONDS)            # parent kill -9 lands here

    def notify_resume(msg):
        # If step0 were wrongly re-run on resume, this would append a second 'x'.
        if msg == "step0":
            with open(counter_path, "a") as f:
                f.write("x")
        # step1 (SLEEP) returns immediately on resume — no sleep.

    steps = [{"type": "notify", "message": "step0"},
             {"type": "notify", "message": "SLEEP"}]

    if mode == "run":
        eng = WorkflowEngine(notify_fn=notify_run)
        eng.save_workflow("crashwf", "d", "manual", None, steps)
        eng.run_workflow("crashwf")                   # hangs in step1 until killed
    elif mode == "resume":
        eng = WorkflowEngine(notify_fn=notify_resume)
        for run_id in eng.store.list_interrupted():
            state = eng.store.get_state(run_id)
            eng.run_workflow(state.name, run_id=run_id)
    else:
        raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Write the failing test**

```python
# tests/test_workflow_crash_recovery.py
import subprocess
import sys
import time
from pathlib import Path

RUNNER = Path(__file__).parent / "fixtures" / "crash_workflow_runner.py"


def test_committed_step_not_reexecuted_after_kill(tmp_path):
    db = tmp_path / "crash.db"
    counter = tmp_path / "counter.txt"
    marker = tmp_path / "marker.txt"

    # Run 1: starts the workflow; step0 commits, step1 writes marker then sleeps.
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(db), str(counter), str(marker), "run"]
    )
    try:
        for _ in range(300):                    # wait up to ~30s for step1 to start
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists(), "child never reached step1"
        proc.kill()                             # SIGKILL mid-step1 (before it commits)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert counter.read_text() == "x"           # step0 ran exactly once pre-crash

    # Run 2: resume. Committed step0 must be skipped; counter must stay at one 'x'.
    result = subprocess.run(
        [sys.executable, str(RUNNER), str(db), str(counter), str(marker), "resume"],
        timeout=30,
    )
    assert result.returncode == 0
    assert counter.read_text() == "x", "committed step0 was re-executed on resume"
```

- [ ] **Step 3: Run test to verify it fails first, for the right reason**

First confirm the test harness is wired by temporarily asserting the wrong thing is impossible — skip that; instead run it directly against the real implementation:

Run: `pytest tests/test_workflow_crash_recovery.py -v`
Expected: PASS if Tasks 1–5 are correct. If it FAILS with `counter == "xx"`, exactly-once is broken (a committed step re-ran) — stop and fix Task 4/5 before proceeding. If it FAILS on `marker never appeared`, the child could not import/point at the DB — debug the runner's `sys.path`/`mm.DB_PATH` order.

- [ ] **Step 4: Confirm pass**

Run: `pytest tests/test_workflow_crash_recovery.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tests/fixtures/crash_workflow_runner.py tests/test_workflow_crash_recovery.py
git commit -m "test: real kill -9 crash-recovery proof — committed step not re-executed"
```

---

## Task 7: DBOS evaluation (SPIKE — decision gate, isolated)

**This task is an evaluation, not TDD.** It deliberately does not follow the red/green cycle: its deliverable is a **decision plus live evidence**, written to `docs/superpowers/specs/2026-07-10-dbos-eval-report.md`. It runs entirely in an isolated venv against a throwaway SQLite file in the scratchpad — it must not import the server, touch `memory/jarvis.db`, or add DBOS to the main venv.

**Files:**
- Create (scratchpad): `scratchpad/dbos_eval/harness.py`, `scratchpad/dbos_eval/child.py`
- Create (committed): `docs/superpowers/specs/2026-07-10-dbos-eval-report.md`

- [ ] **Step 1: Create the isolated venv and install DBOS**

```bash
SCRATCH=<scratchpad>
python3 -m venv "$SCRATCH/dbos_eval/.venv-dbos-eval"
"$SCRATCH/dbos_eval/.venv-dbos-eval/bin/pip" install -q --upgrade pip
"$SCRATCH/dbos_eval/.venv-dbos-eval/bin/pip" install -q dbos
"$SCRATCH/dbos_eval/.venv-dbos-eval/bin/python" -c "import dbos; print('dbos', dbos.__version__)"
```

Expected: prints an installed version. Record it in the report.

- [ ] **Step 2: Load-bearing check — does this DBOS support a SQLite system DB?**

Write `scratchpad/dbos_eval/harness.py` that attempts to initialize DBOS with a SQLite system database (throwaway file in the scratchpad). The exact config API is version-specific — discover it from `help(DBOS)` / the installed package's `DBOSConfig` fields (`database_url` / `system_database_url`). Attempt a `sqlite:///<scratch>/dbos_sys.db` URL.

```python
# scratchpad/dbos_eval/harness.py  (sketch — fill in exact config keys from the installed API)
import os, sys
SCRATCH = os.path.dirname(os.path.abspath(__file__))
SYS_DB = f"sqlite:///{SCRATCH}/dbos_sys.db"
from dbos import DBOS, DBOSConfig  # noqa
try:
    config: DBOSConfig = {"name": "dbos-eval", "system_database_url": SYS_DB}
    DBOS(config=config)
    DBOS.launch()
    print("SQLITE_SYSTEM_DB: SUPPORTED")
except Exception as e:
    print(f"SQLITE_SYSTEM_DB: UNSUPPORTED — {type(e).__name__}: {e}")
    sys.exit(3)
```

Run: `"$SCRATCH/dbos_eval/.venv-dbos-eval/bin/python" "$SCRATCH/dbos_eval/harness.py"`

**GATE:** If this prints `UNSUPPORTED` (e.g. it demands a PostgreSQL URL / tries to connect to Postgres), the core premise fails. **Stop here.** Record the exact error in the report, set the decision to **REJECT**, and skip Steps 3–5 and Task 8. `SqliteWorkflowStore` remains the substrate.

- [ ] **Step 3: Persistence + exactly-once under a real forced crash**

Only if Step 2 is SUPPORTED. Write `scratchpad/dbos_eval/child.py`: a DBOS workflow of two `@DBOS.step`s mirroring Task 6 — step 0 appends to a counter file (a durable side effect), step 1 writes a marker then sleeps 30s. Modes `run` and `resume` (DBOS recovers pending workflows on launch; capture the exact recovery call from the installed API — e.g. `DBOS.recover_pending_workflows()` or automatic on `launch()`).

Parent logic mirrors `tests/test_workflow_crash_recovery.py`: launch `run`, wait for marker, `kill -9`, relaunch `resume`, assert the counter file still holds exactly one char.

```bash
# from harness or a shell block:
"$VENV/bin/python" "$SCRATCH/dbos_eval/child.py" run &   # capture PID
# wait for marker, then: kill -9 <pid>
"$VENV/bin/python" "$SCRATCH/dbos_eval/child.py" resume
# assert counter file == one unit
```

Record: did the committed step re-execute? (counter == 1 → exactly-once holds; counter == 2 → at-least-once, note it explicitly.)

- [ ] **Step 4: Process-model + SQLite-coexistence notes**

In the report, answer with evidence:
- Does DBOS run purely in-process, or does `launch()` spawn/require a separate service or its own event loop that would fight the threaded `WorkflowScheduler` / `jarvis_ctl.sh` / launchd model?
- Does it need its own SQLite file, or could it share `jarvis.db`? Given no WAL today, note journaling/locking implications of a second writer.

- [ ] **Step 5: Write the decision report and commit it**

Write `docs/superpowers/specs/2026-07-10-dbos-eval-report.md` with: installed version; SQLite-support result (verbatim output); persistence-across-restart result; exactly-once-under-kill result (with counter evidence); process-model fit; SQLite coexistence; and a one-line **DECISION: ADOPT** or **DECISION: REJECT** with the reason. If any of persistence / exactly-once / process-fit fails, the decision is REJECT.

```bash
git add docs/superpowers/specs/2026-07-10-dbos-eval-report.md
git commit -m "docs: DBOS evaluation report + adopt/reject decision (queue #3)"
```

- [ ] **Step 6: Clean up the scratchpad venv** (it is throwaway; nothing to commit under scratchpad).

---

## Task 8: (CONDITIONAL) Adopt `DbosWorkflowStore` behind the interface

**Run this task ONLY if Task 7's decision is ADOPT.** If REJECT, skip entirely — the seam with `SqliteWorkflowStore` is the shipped outcome, and the eval report is the deliverable.

**Files:**
- Modify: `tools/workflow_store.py` (add `DbosWorkflowStore(WorkflowStore)`)
- Modify: engine wiring (`voice/voice_assistant.py:674` construction site) to select the backing
- Test: `tests/test_workflow_store.py` (parametrize the store fixture over both backings)

**Interfaces:**
- Consumes: the `WorkflowStore` ABC (Task 1) — `DbosWorkflowStore` must satisfy the **exact** five-method contract with identical semantics (idempotent `record_step`, monotonic taint, `WorkflowRunState` shape, `list_interrupted` returns still-`running` run_ids).
- Produces: `DbosWorkflowStore` mapping the interface onto DBOS workflows/steps + its system DB; a construction-site switch (default remains `SqliteWorkflowStore` unless explicitly opted in) so reverting is a one-line change.

- [ ] **Step 1: Parametrize the store contract tests over both backings**

Refactor the `store` fixture in `tests/test_workflow_store.py` to be parametrized:

```python
@pytest.fixture(params=["sqlite", "dbos"])
def store(request, tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    if request.param == "sqlite":
        from tools.workflow_store import SqliteWorkflowStore
        return SqliteWorkflowStore()
    from tools.workflow_store import DbosWorkflowStore
    return DbosWorkflowStore(system_db_path=tmp_path / "dbos_sys.db")
```

- [ ] **Step 2: Run to verify the dbos params fail**

Run: `pytest tests/test_workflow_store.py -v`
Expected: FAIL on the `dbos` params — `ImportError: cannot import name 'DbosWorkflowStore'`.

- [ ] **Step 3: Implement `DbosWorkflowStore`**

Add `DbosWorkflowStore(WorkflowStore)` to `tools/workflow_store.py`, mapping each interface method onto the DBOS primitives confirmed in Task 7 (fill in the exact API surface discovered there). It must reproduce: `start_run` → new durable run id; `record_step` → idempotent, monotonic-taint step record; `get_state` → the `WorkflowRunState` shape; `complete_run`; `list_interrupted` → pending/`running` runs. Keep DBOS init lazy and its system DB separate from `jarvis.db` per the Task 7 coexistence finding.

- [ ] **Step 4: Run the full contract suite over both backings**

Run: `pytest tests/test_workflow_store.py tests/test_workflow_crash_recovery.py -v`
Expected: PASS for both `sqlite` and `dbos` params.

- [ ] **Step 5: Wire the construction site (revertible)**

At the engine construction site (`voice/voice_assistant.py:674`), select the backing behind an explicit, defaulted switch (default `SqliteWorkflowStore` unless opted into DBOS), so reverting to SQLite is a one-line change.

- [ ] **Step 6: Commit**

```bash
git add tools/workflow_store.py tests/test_workflow_store.py voice/voice_assistant.py
git commit -m "feat: DbosWorkflowStore behind WorkflowStore interface (per DBOS eval ADOPT)"
```

---

## Final integration (both outcomes)

- [ ] **Restart and health check**

```bash
./jarvis_ctl.sh restart
```
Confirm the server comes up and the scheduler logs `✅ Workflow scheduler started` (and any resume lines if an interrupted run existed).

- [ ] **Eval-harness non-regression (only required if Task 8 ran)**

If DBOS was adopted, run the eval harness gate (#2) to confirm routing/judge scores did not regress from touching workflow internals. (Scoped run per `evals/README.md`.)

- [ ] **Live crash proof against the running system** — run the Task 6 test once more against a real start/kill/restart to satisfy the session's "live-verify, not mocked" requirement:

Run: `pytest tests/test_workflow_crash_recovery.py -v`
Expected: PASS.

---

## Self-Review notes (author)

- **Spec coverage:** interface (Tasks 1–2) · SQLite backing (1–2) · run_workflow on interface (4) · taint-survives-resume (3, 5) · startup resume (5) · exactly-once-committed (6) · DBOS eval w/ real kill + Postgres-first gate (7) · adopt-or-reject (7→8) · idempotency-later parked (spec §residual). All present.
- **Exactly-once claim** stated identically in Global Constraints, Task 4 comment, Task 6 design, Task 7 gate — "committed steps never re-run", not at-most-once.
- **DB isolation:** every test monkeypatches `memory.memory.DB_PATH`; the crash runner sets `mm.DB_PATH` before importing the engine. No test touches `memory/jarvis.db`.
- **Type consistency:** `WorkflowRunState` field names and the five `WorkflowStore` method signatures are used identically in Tasks 3–8.
