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
            "SELECT run_id FROM workflow_runs WHERE status = 'running' ORDER BY created_at, rowid"
        ).fetchall()
        conn.close()
        return [r["run_id"] for r in rows]
