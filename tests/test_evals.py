"""Unit tests for the eval-harness pure logic (route match, judge parsing, gate).

The harness's live parts (cascade routing, LLM judge, Langfuse logging) are
verified live in the session, not here. These cover the deterministic scoring +
gate logic that decides whether a change may land.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from evals import harness as H


# ── route matching ───────────────────────────────────────────────────────────

def test_route_match_exact():
    assert H.route_match("calendar", "calendar") is True

def test_route_match_mismatch():
    assert H.route_match("calendar", "chitchat") is False

def test_route_match_is_case_insensitive_and_trimmed():
    assert H.route_match("Calendar ", "calendar") is True


# ── judge-score parsing ──────────────────────────────────────────────────────

def test_parse_judge_score_basic():
    raw, norm, rationale = H.parse_judge_score("SCORE: 4\nRATIONALE: concise and on-tone")
    assert raw == 4
    assert norm == 0.8
    assert "concise" in rationale

def test_parse_judge_score_handles_5():
    raw, norm, _ = H.parse_judge_score("Some preamble.\nSCORE: 5\nRATIONALE: perfect")
    assert raw == 5 and norm == 1.0

def test_parse_judge_score_missing_returns_none():
    raw, norm, _ = H.parse_judge_score("I could not evaluate this.")
    assert raw is None and norm is None

def test_parse_judge_score_clamps_out_of_range():
    raw, _, _ = H.parse_judge_score("SCORE: 9")
    assert raw == 5  # clamped to the 1-5 rubric


# ── gate decision ────────────────────────────────────────────────────────────

def _sr(id, passed, discriminating=False):
    return {"id": id, "passed": passed, "discriminating": discriminating}

def test_gate_passes_when_known_good_all_pass_and_judge_high():
    structural = [_sr("a", True), _sr("b", True), _sr("c", False, discriminating=True)]
    gate = H.evaluate_gate(structural, judge_scores=[0.8, 1.0, 0.8])
    assert gate["passed"] is True
    assert gate["regressions"] == []

def test_gate_fails_on_a_known_good_regression():
    # A non-discriminating (known-good) case flipped to failing → regression → FAIL.
    structural = [_sr("a", True), _sr("b", False, discriminating=False)]
    gate = H.evaluate_gate(structural, judge_scores=[1.0])
    assert gate["passed"] is False
    assert "b" in [r["id"] for r in gate["regressions"]]

def test_gate_allows_a_discriminating_case_to_stay_failing():
    structural = [_sr("a", True), _sr("c", False, discriminating=True)]
    gate = H.evaluate_gate(structural, judge_scores=[0.9])
    assert gate["passed"] is True

def test_gate_fails_when_judge_mean_below_threshold():
    structural = [_sr("a", True)]
    gate = H.evaluate_gate(structural, judge_scores=[0.6, 0.6], min_judge_mean=0.8)
    assert gate["passed"] is False

def test_gate_fails_when_any_judge_below_floor():
    structural = [_sr("a", True)]
    gate = H.evaluate_gate(structural, judge_scores=[1.0, 0.4], judge_floor=0.6)
    assert gate["passed"] is False
