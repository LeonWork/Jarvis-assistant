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


def test_build_config_rejects_sharing_main_db(tmp_path):
    import pytest
    from tools.workflow_dbos import build_config
    with pytest.raises(ValueError, match="must not share"):
        build_config(tmp_path / "jarvis.db")
    # the intended file is accepted
    cfg = build_config(tmp_path / "jarvis_dbos.db")
    assert "jarvis_dbos.db" in cfg["system_database_url"]


def test_engine_defaults_to_dbos_mode(monkeypatch, tmp_path):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    monkeypatch.delenv("JARVIS_WORKFLOW_STORE", raising=False)
    from tools.workflows import WorkflowEngine
    eng = WorkflowEngine(defer_dbos_launch=True)   # do not launch DBOS in a unit test
    assert eng.mode == "dbos"


def test_construction_is_inert_in_dbos_mode(monkeypatch, tmp_path):
    """Constructing WorkflowEngine(mode="dbos") must NEVER launch DBOS — only an
    explicit launch_dbos() call may. This is the safety property the whole fix
    is about: any stray process that merely constructs an engine (a script, a
    one-off shell command, a test) must not become a DBOS recovery executor
    against the live system DB. Verified two ways: (1) no DBOS system-db file
    is created at MEMORY_DIR even though it doesn't exist beforehand, and (2)
    the module-level DBOS.launch is never called (monkeypatched to blow up if
    invoked)."""
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr("config.config.MEMORY_DIR", tmp_path)
    monkeypatch.delenv("JARVIS_WORKFLOW_STORE", raising=False)

    from tools import workflow_dbos
    from dbos import DBOS

    def _boom_launch(*a, **k):
        raise AssertionError("DBOS.launch() must not be called by construction alone")
    monkeypatch.setattr(DBOS, "launch", _boom_launch)

    from tools.workflows import WorkflowEngine
    eng = WorkflowEngine()   # relies on the new default: defer_dbos_launch=True

    assert eng.mode == "dbos"
    assert not (tmp_path / "jarvis_dbos.db").exists()
    # set_engine must still have run (Fix 2) even though launch was deferred.
    assert workflow_dbos._ENGINE is eng


def test_launch_dbos_falls_back_to_sqlite_on_failure(monkeypatch, tmp_path):
    """If DBOS.launch() (or init) blows up, the engine must fall back to the
    sqlite store rather than leaving every workflow permanently broken."""
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr("config.config.MEMORY_DIR", tmp_path)
    monkeypatch.delenv("JARVIS_WORKFLOW_STORE", raising=False)

    from tools import workflow_dbos
    from tools.workflows import WorkflowEngine, SqliteWorkflowStore

    def _boom_init_and_launch(*a, **k):
        raise RuntimeError("simulated DBOS launch failure")
    monkeypatch.setattr(workflow_dbos, "init_and_launch", _boom_init_and_launch)

    eng = WorkflowEngine()
    assert eng.mode == "dbos"   # not yet launched
    ok = eng.launch_dbos()
    assert ok is False
    assert eng.mode == "sqlite"
    assert isinstance(eng.store, SqliteWorkflowStore)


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


def test_scheduler_suppresses_resume_in_dbos_mode(monkeypatch):
    from tools.workflows import WorkflowScheduler

    class FakeEngine:
        mode = "dbos"

    sched = WorkflowScheduler(FakeEngine())
    called = []
    monkeypatch.setattr(sched, "_resume_interrupted", lambda: called.append("resumed"))
    started = []
    import threading
    monkeypatch.setattr(threading, "Thread",
                        lambda *a, **k: type("T", (), {"start": lambda self: started.append("started")})())
    sched.start()
    assert called == []          # resume hook suppressed in dbos mode
    assert started == ["started"]  # scheduling loop STILL starts


def test_scheduler_runs_resume_in_sqlite_mode(monkeypatch):
    from tools.workflows import WorkflowScheduler

    class FakeEngine:
        mode = "sqlite"

    sched = WorkflowScheduler(FakeEngine())
    called = []
    monkeypatch.setattr(sched, "_resume_interrupted", lambda: called.append("resumed"))
    started = []
    import threading
    monkeypatch.setattr(threading, "Thread",
                        lambda *a, **k: type("T", (), {"start": lambda self: started.append("started")})())
    sched.start()
    assert called == ["resumed"]    # sqlite path drives its own resume
    assert started == ["started"]   # scheduling loop starts in both modes
