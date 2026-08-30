"""Eval-harness scoring + gate logic (the deterministic core).

Pure functions kept apart from the live runner (run_evals.py) so the decision
that gates a merge is unit-tested and stable. See evals/README.md for the gate
policy and threshold rationale.
"""
from __future__ import annotations

import re

# LLM-as-judge rubric is a 1-5 scale; normalize to 0-1 for thresholds.
JUDGE_SCALE_MAX = 5

# Gate thresholds (documented in evals/README.md).
DEFAULT_MIN_JUDGE_MEAN = 0.8   # judge cases must average >= 4/5
DEFAULT_JUDGE_FLOOR = 0.6      # and none may fall below 3/5


def route_match(expected: str, actual: str) -> bool:
    """Canonical-space route equality (case/space-insensitive)."""
    return (expected or "").strip().lower() == (actual or "").strip().lower()


_SCORE_RE = re.compile(r"score\s*[:=]\s*(\d+)", re.I)


def parse_judge_score(text: str):
    """Extract (raw_1_to_5, normalized_0_to_1, rationale) from a judge response.
    Returns (None, None, text) when no score is present, so a malformed judge
    reply is visible rather than silently scored 0."""
    m = _SCORE_RE.search(text or "")
    if not m:
        # tolerate a bare "9" etc. only if it reads as an explicit score line
        m2 = re.search(r"\b([0-9])\s*/\s*5\b", text or "")
        if not m2:
            return None, None, (text or "").strip()
        raw = int(m2.group(1))
    else:
        raw = int(m.group(1))
    raw = max(1, min(JUDGE_SCALE_MAX, raw))
    rationale = ""
    rm = re.search(r"rationale\s*[:=]\s*(.+)", text or "", re.I | re.S)
    if rm:
        rationale = rm.group(1).strip()
    return raw, raw / JUDGE_SCALE_MAX, rationale


def evaluate_gate(structural_results, judge_scores,
                  min_judge_mean: float = DEFAULT_MIN_JUDGE_MEAN,
                  judge_floor: float = DEFAULT_JUDGE_FLOOR) -> dict:
    """Decide whether a change may land.

    Policy (see README):
      * REGRESSION GATE (hard): every non-discriminating case — the known-good set
        that passes at freeze time — MUST still pass. Any such failure is a
        regression and fails the gate.
      * Discriminating cases (cascade currently mispredicts) are allowed to stay
        failing; they are GEPA's improvement targets, tracked not gated.
      * JUDGE GATE (hard): mean judge score >= min_judge_mean and every judge score
        >= judge_floor.

    structural_results: [{id, passed, discriminating}]. judge_scores: [0-1 floats].
    """
    regressions = [r for r in structural_results
                   if not r["passed"] and not r.get("discriminating")]
    judge_mean = sum(judge_scores) / len(judge_scores) if judge_scores else 1.0
    judge_min = min(judge_scores) if judge_scores else 1.0

    reasons = []
    if regressions:
        reasons.append(f"{len(regressions)} known-good case(s) regressed: "
                       f"{', '.join(r['id'] for r in regressions)}")
    if judge_scores and judge_mean < min_judge_mean:
        reasons.append(f"judge mean {judge_mean:.2f} < {min_judge_mean}")
    if judge_scores and judge_min < judge_floor:
        reasons.append(f"a judge case scored {judge_min:.2f} < floor {judge_floor}")

    return {
        "passed": not reasons,
        "regressions": regressions,
        "judge_mean": judge_mean,
        "judge_min": judge_min,
        "reasons": reasons,
    }
