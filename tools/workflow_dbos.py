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
# BUMP PROCEDURE: bumping this string orphans every currently in-flight (PENDING)
# workflow — recovery only matches workflows recorded under the SAME version. Drain
# (let finish or explicitly resume/cancel) all pending workflows before changing it.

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


def build_config(system_db_path: "str | Path"):
    from dbos import DBOSConfig  # local import: dbos only loaded in dbos mode
    if Path(system_db_path).name == "jarvis.db":
        raise ValueError(
            "DBOS must not share memory/jarvis.db — it needs its own system database "
            "file (e.g. memory/jarvis_dbos.db). A second writer into the non-WAL "
            "jarvis.db risks SQLITE_BUSY."
        )
    cfg: DBOSConfig = {
        "name": "jarvis-workflows",
        "system_database_url": f"sqlite:///{system_db_path}",
        "run_admin_server": False,
        "application_version": APPLICATION_VERSION,
    }
    return cfg


from dbos import DBOS  # module-level: this module is imported only in dbos mode


@DBOS.step()
def dbos_step(step: dict, context: dict, taint: dict) -> dict:
    """One workflow step under DBOS. Inputs/outputs are plain JSON-safe data;
    the live engine is reached via the module global. Exceptions are caught
    INSIDE the step and returned as a failed-result so DBOS records the step as
    terminal (never re-run on recovery) — matching the sqlite path. A raised
    @DBOS.step would re-run on recovery; that divergence is forbidden."""
    if _ENGINE is None:
        raise RuntimeError(
            "workflow_dbos._ENGINE is not set — set_engine() must run before any "
            "workflow executes. Raising (not returning a failed-result) on purpose: a "
            "raised @DBOS.step is NOT recorded and will re-run on recovery, which is "
            "correct for an infrastructure misconfiguration. The catch-inside rule "
            "applies only to _run_step's own exceptions."
        )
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
