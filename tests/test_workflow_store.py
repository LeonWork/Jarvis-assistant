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


def test_record_step_taint_sources_union_across_steps(store):
    run_id = store.start_run("wf", [{"type": "research"}, {"type": "research"}], {})
    store.record_step(run_id, 0, "research", "r0", True, ["web"])
    store.record_step(run_id, 1, "research", "r1", True, ["docs"])
    st = store.get_state(run_id)
    assert st.tainted is True
    assert st.taint_sources == ["web", "docs"]      # order-preserving union, two distinct non-empty lists


def test_taint_is_monotonic(store):
    run_id = store.start_run("wf", [{"type": "research"}, {"type": "message"}], {})
    store.record_step(run_id, 0, "research", "r", True, ["research"])
    store.record_step(run_id, 1, "message", "m", False, [])  # clean step must NOT un-taint
    st = store.get_state(run_id)
    assert st.tainted is True
    assert st.taint_sources == ["research"]


def test_list_interrupted(store):
    # Test with multiple running runs created back-to-back (same second)
    # to verify stable ordering via (created_at, rowid) tiebreaker
    r1 = store.start_run("a", [{}], {})
    r2 = store.start_run("b", [{}], {})
    r3 = store.start_run("c", [{}], {})

    # Complete r2 to show filtering works
    store.complete_run(r2, "done")

    # Verify r1 and r3 (still running) appear in insertion order
    assert store.list_interrupted() == [r1, r3]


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


def test_run_workflow_persists_and_completes(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    from tools.workflows import WorkflowEngine
    from memory.memory import get_connection

    spoken = []
    eng = WorkflowEngine(notify_fn=lambda m: spoken.append(m), mode="sqlite")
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


def test_resume_skips_completed_step(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    from tools.workflows import WorkflowEngine

    spoken = []
    eng = WorkflowEngine(notify_fn=lambda m: spoken.append(m), mode="sqlite")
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
    eng = WorkflowEngine(mode="sqlite")
    steps = [{"type": "research", "topic": "x"},
             {"type": "message", "to": "Mom", "content": "hi"}]
    eng.save_workflow("rp", "d", "manual", None, steps)

    # Interrupted run: research step done and it TAINTED the run.
    run_id = eng.store.start_run("rp", steps, {})
    eng.store.record_step(run_id, 0, "research", "tainted result", True, ["research"])

    result = eng.run_workflow("rp", run_id=run_id)
    assert "HELD" in result                        # FIDES held the send on the tainted resume


def test_resume_survives_deleted_definition(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    from tools.workflows import WorkflowEngine
    spoken = []
    eng = WorkflowEngine(notify_fn=lambda m: spoken.append(m), mode="sqlite")
    steps = [{"type": "notify", "message": "one"}, {"type": "notify", "message": "two"}]
    # A run exists in the store, but no matching workflow DEFINITION row exists
    # (as if it were deleted between crash and restart).
    run_id = eng.store.start_run("ghost", steps, {})
    result = eng.run_workflow("ghost", run_id=run_id)
    assert "complete" in result
    assert spoken == ["one", "two"]                 # both steps ran from the snapshot
    assert eng.store.list_interrupted() == []       # run finalized, not stranded


def test_scheduler_resumes_interrupted_on_start(tmp_path, monkeypatch):
    monkeypatch.setattr("memory.memory.DB_PATH", tmp_path / "test.db")
    from tools.workflows import WorkflowEngine, WorkflowScheduler

    spoken = []
    eng = WorkflowEngine(notify_fn=lambda m: spoken.append(m), mode="sqlite")
    steps = [{"type": "notify", "message": "one"}, {"type": "notify", "message": "two"}]
    eng.save_workflow("greet", "d", "manual", None, steps)
    run_id = eng.store.start_run("greet", steps, {})
    eng.store.record_step(run_id, 0, "notify", "Notified: one", False, [])

    # Exercise ONLY the resume hook (not the 60s loop / daemon thread).
    WorkflowScheduler(eng)._resume_interrupted()

    assert spoken == ["two"]
    assert eng.store.list_interrupted() == []
