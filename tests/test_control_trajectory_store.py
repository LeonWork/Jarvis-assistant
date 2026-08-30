import sqlite3

from tools.control_trajectory_store import (
    ControlTrajectoryStore,
    prompt_version,
    sanitize_receipt,
)


def _store(tmp_path):
    path = tmp_path / "trajectories.db"
    return ControlTrajectoryStore(lambda: sqlite3.connect(path))


def _receipt(*, verified=True, failures=0):
    return {
        "verified": verified,
        "failed_actions": failures,
        "recovery_exhausted": False,
        "attempted_families": ["scripting", "native_accessibility"],
        "receipts": [
            {
                "tool": "native_ui_action",
                "arguments": '{"handle":"button-1"}',
                "mutation": True,
                "failure": False,
                "family": "native_accessibility",
            },
        ],
    }


def test_records_private_until_explicit_approval(tmp_path):
    store = _store(tmp_path)
    run_id = store.start("open Notes", "control prompt")
    store.finish(
        run_id, status="completed", final_result="Notes is open.", receipt=_receipt(),
    )

    assert store.list_approved("train") == []
    recent = store.recent()
    assert recent[0]["quality_score"] == 1.0
    assert recent[0]["efficiency_score"] == 1.0
    assert recent[0]["prompt_version"] == prompt_version("control prompt")

    store.approve(run_id, "train")
    approved = store.list_approved("train")
    assert approved[0]["run_id"] == run_id
    assert approved[0]["receipt"]["verified"] is True

    store.revoke(run_id)
    assert store.list_approved("train") == []


def test_failed_or_unverified_run_is_not_high_quality(tmp_path):
    store = _store(tmp_path)
    run_id = store.start("impossible task", "prompt")
    store.finish(
        run_id,
        status="step_limit",
        final_result="not confirmed",
        receipt=_receipt(verified=False, failures=3),
    )
    row = store.recent()[0]
    assert row["quality_score"] == 0.0
    assert row["efficiency_score"] == 0.25
    assert "without a verified outcome" in row["feedback"]


def test_receipt_redacts_typed_text_and_credentials():
    clean = sanitize_receipt({
        "receipts": [
            {"tool": "type_text", "arguments": '{"text":"secret words"}'},
            {"tool": "run_shell", "arguments": {"api_key": "sk-1234567890abcdef"}},
        ],
        "result": "authorization: Bearer abcdefghijklmnopqrstuvwxyz",
    })
    assert clean["receipts"][0]["arguments"] == "<redacted typed text>"
    assert clean["receipts"][1]["arguments"]["api_key"] == "<redacted>"
    assert "abcdefghijklmnopqrstuvwxyz" not in clean["result"]


def test_cannot_approve_running_or_invalid_split(tmp_path):
    store = _store(tmp_path)
    run_id = store.start("open Notes", "prompt")
    try:
        store.approve(run_id, "train")
        assert False, "running trajectory should not be approved"
    except KeyError:
        pass
    try:
        store.approve(run_id, "test")
        assert False, "invalid split should be rejected"
    except ValueError:
        pass
