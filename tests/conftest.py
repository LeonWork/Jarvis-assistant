import os
import pytest


@pytest.fixture(autouse=True)
def _default_workflow_store_sqlite(monkeypatch):
    """Tests must never silently launch real DBOS (background threads + an on-disk
    memory/jarvis_dbos.db) as a side effect of constructing a WorkflowEngine.
    Default every test to sqlite mode; a test that genuinely exercises the DBOS path
    opts in explicitly (e.g. mode="dbos", or a subprocess that sets the env itself)."""
    if "JARVIS_WORKFLOW_STORE" not in os.environ:
        monkeypatch.setenv("JARVIS_WORKFLOW_STORE", "sqlite")
