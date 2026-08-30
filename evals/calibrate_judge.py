"""Judge calibration — produce a human-review sheet for the LLM judge.

LLM-as-judge carries position/verbosity/self-preference/format bias and drifts
across model versions. Before trusting the judge's pass/fail on the golden set,
its verdicts must be checked against a human read. This script generates the
judge cases' replies (k times each), scores them with the pinned judge, and
writes a review sheet: one row per (case, run) with the reply, the judge's
score, whether the judge PASSED it (>= floor), and an empty `human_label` /
`human_pass` for the reviewer to fill in.

Fill `human_pass` (true/false) per row, then run with --score <sheet> to get the
agreement rate (judge-pass vs human-pass) and a per-case disagreement list.

    .venv/bin/python3 evals/calibrate_judge.py            # generate a fresh sheet
    .venv/bin/python3 evals/calibrate_judge.py --score evals/results/calibration_*.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent.parent / ".env")

from evals import harness as H
from evals.run_evals import _generate_reply, _judge, _load_golden, _load_rubric

HERE = Path(__file__).parent


def generate_sheet(k: int) -> Path:
    rubric, judge_model, rubric_version = _load_rubric()
    cases = [c for c in _load_golden() if c["kind"] == "judge"]
    print(f"[calibrate] {len(cases)} judge cases · k={k} · judge={judge_model} "
          f"rubric={rubric_version}")
    rows = []
    for c in cases:
        for run_i in range(k):
            reply = _generate_reply(c["input"])
            raw, norm, rationale = H.parse_judge_score(
                _judge(c["input"], reply, rubric, judge_model))
            norm = 0.0 if norm is None else norm
            rows.append({
                "id": c["id"], "run": run_i, "input": c["input"], "reply": reply,
                "judge_raw": raw, "judge_norm": norm,
                "judge_pass": norm >= H.DEFAULT_JUDGE_FLOOR,
                "judge_rationale": rationale,
                "human_pass": None,   # reviewer fills: true / false
                "human_note": "",
            })
            print(f"  {c['id']}#{run_i} judge={raw}/5 ({'PASS' if norm >= H.DEFAULT_JUDGE_FLOOR else 'FAIL'})"
                  f"  {c['input'][:34]!r} → {reply[:60]!r}")
    (HERE / "results").mkdir(exist_ok=True)
    path = HERE / "results" / f"calibration_{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    print(f"\n[calibrate] wrote review sheet: {path}")
    print("[calibrate] fill `human_pass` (true/false) per row, then: "
          f"--score {path}")
    return path


def score_sheet(path: str) -> int:
    rows = [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]
    labelled = [r for r in rows if r.get("human_pass") is not None]
    if not labelled:
        print("[calibrate] no rows have human_pass filled in — nothing to score.")
        return 2
    agree = sum(1 for r in labelled if bool(r["judge_pass"]) == bool(r["human_pass"]))
    print(f"[calibrate] agreement: {agree}/{len(labelled)} "
          f"({100*agree/len(labelled):.0f}%)  [{len(rows)-len(labelled)} unlabelled]")
    disagreements = [r for r in labelled if bool(r["judge_pass"]) != bool(r["human_pass"])]
    for r in disagreements:
        print(f"   DISAGREE {r['id']}#{r['run']}: judge={'PASS' if r['judge_pass'] else 'FAIL'} "
              f"human={'PASS' if r['human_pass'] else 'FAIL'} — {r.get('human_note','')}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=3, help="reply generations per judge case")
    ap.add_argument("--score", metavar="SHEET",
                    help="score a filled-in calibration sheet instead of generating one")
    args = ap.parse_args()
    if args.score:
        sys.exit(score_sheet(args.score))
    generate_sheet(args.k)


if __name__ == "__main__":
    main()
