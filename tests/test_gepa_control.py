import sqlite3
from types import SimpleNamespace

import pytest

from evals.gepa_control import (
    build_examples,
    make_evaluator,
    readiness,
    require_ready,
    score_selection,
)
from tools.control_trajectory_store import ControlTrajectoryStore


def _row(run_id="run-1"):
    return {
        "run_id": run_id,
        "goal": "open Notes",
        "feedback": "Verified after native bridge.",
        "efficiency_score": 0.5,
        "receipt": {
            "verified": True,
            "receipts": [
                {"tool": "run_applescript", "family": "scripting", "failure": True, "mutation": False},
                {"tool": "native_ui_action", "family": "native_accessibility", "failure": False, "mutation": True},
                {"tool": "native_ui_snapshot", "family": "native_ui_snapshot", "failure": False, "mutation": False},
            ],
        },
    }


def test_build_examples_preserves_success_and_failed_families():
    example = build_examples([_row()])[0]
    assert example["expected_family"] == "native_accessibility"
    assert example["failed_families"] == ["scripting"]


def test_scoring_rewards_verified_family_and_rejects_failed_family():
    example = build_examples([_row()])[0]
    best, best_info = score_selection("native_ui_action", example)
    repeated, repeated_info = score_selection("run_jxa", example)
    alternate, _ = score_selection("vision_task", example)
    assert best == 1.0
    assert best_info["selected_family"] == "native_accessibility"
    assert repeated == 0.0
    assert "repeated" in repeated_info["verdict"]
    assert alternate == 0.35


def test_evaluator_returns_rich_side_information():
    example = build_examples([_row()])[0]
    evaluator = make_evaluator(lambda _candidate, _example: {"selected_tool": "native_ui_action"})
    score, side_info = evaluator("candidate", example)
    assert score == 1.0
    assert side_info["goal"] == "open Notes"
    assert side_info["expected_family"] == "native_accessibility"


def test_readiness_requires_separate_train_and_validation(tmp_path):
    path = tmp_path / "gepa.db"
    store = ControlTrajectoryStore(lambda: sqlite3.connect(path))
    train, val = readiness(store)
    assert train == []
    assert val == []
    with pytest.raises(RuntimeError, match="3 approved verified train"):
        require_ready(train, val)


def test_unverified_rows_are_excluded():
    row = _row()
    row["receipt"]["verified"] = False
    assert build_examples([row]) == []
