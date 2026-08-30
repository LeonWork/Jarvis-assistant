"""Jarvis eval harness — the merge gate.

Runs the frozen golden set (evals/golden_set.jsonl):
  * structural cases  → route the input through the live cascade, compare to the
    hand-labelled expected route;
  * judge cases       → generate a reply with the current persona prompt, then score
    it 1-5 with the pinned LLM judge against evals/judge_rubric.md.

Emits a summary + the gate decision (exit 0 pass / 1 fail) and, unless
--no-langfuse, logs every case as a Langfuse trace+score under a dataset so runs
are comparable over time.

Runner choice: a thin CUSTOM Python runner (not promptfoo). The eval target is the
in-process Python semantic router + keyword tables; promptfoo's JS/YAML harness
cannot load them, whereas a Python runner imports the real cascade and judge
directly and logs through the Langfuse Python SDK. See evals/README.md.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent.parent / ".env")

from evals import harness as H
from evals.cascade import warm_router, cascade_route

HERE = Path(__file__).parent
GOLDEN = HERE / "golden_set.jsonl"
RUBRIC = HERE / "judge_rubric.md"
DATASET_NAME = "jarvis-golden-v1"


def _load_golden():
    return [json.loads(l) for l in GOLDEN.read_text().splitlines() if l.strip()]


def _load_rubric():
    text = RUBRIC.read_text()
    model = re.search(r"judge_model:\s*([^\s]+)", text)
    version = re.search(r"rubric_version:\s*([^\s]+)", text)
    return text, (model.group(1) if model else "claude-sonnet-4-6"), \
        (version.group(1) if version else "v1")


def _generate_reply(user_input: str) -> str:
    """Produce Jarvis's conversational reply with the current persona prompt — the
    candidate output the judge scores (this is what GEPA would vary)."""
    from core.api_client import call_claude
    from core.personality import get_jarvis_system_prompt
    from config.config import MODEL_SIMPLE
    resp = call_claude(
        messages=[{"role": "user", "content": user_input}],
        system=get_jarvis_system_prompt(),
        model=MODEL_SIMPLE,
        max_tokens=300,
    )
    return next((b.text for b in resp.content if hasattr(b, "text")), "").strip()


# Sampling params (temperature/top_p/top_k) are rejected with a 400 on Opus
# 4.7+, Opus 5, Sonnet 5, and Fable/Mythos 5. Guard the judge so pinning a newer
# model doesn't break the eval run — temperature=0 is passed only where accepted.
_JUDGE_NO_SAMPLING = ("opus-4-7", "opus-4-8", "opus-5", "sonnet-5", "fable-5", "mythos-5")


def _accepts_temperature(model: str) -> bool:
    return not any(tag in (model or "") for tag in _JUDGE_NO_SAMPLING)


def _judge(user_input: str, reply: str, rubric: str, model: str) -> str:
    """Score a reply with the pinned judge, deterministic (temperature 0) on
    models that still accept sampling params."""
    from core.api_client import _client
    kwargs = dict(
        model=model,
        max_tokens=120,
        system=rubric,
        messages=[{"role": "user",
                   "content": f"USER MESSAGE:\n{user_input}\n\nJARVIS REPLY:\n{reply}"}],
    )
    if _accepts_temperature(model):
        kwargs["temperature"] = 0
    msg = _client.messages.create(**kwargs)
    return "".join(b.text for b in msg.content if hasattr(b, "text"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-judge", action="store_true", help="structural only (fast, free)")
    ap.add_argument("--no-langfuse", action="store_true", help="don't log to Langfuse")
    ap.add_argument("--run-name", default=None)
    ap.add_argument("--k", type=int, default=3,
                    help="judge cases: regenerate the reply k times and report "
                         "pass^k consistency (k=3 is the blocking-suite default). "
                         "Structural cases are deterministic and always run once.")
    ap.add_argument("--json", dest="json_out", action="store_true",
                    help="write a structured per-case JSON artifact to evals/results/")
    args = ap.parse_args()
    if args.k < 1:
        ap.error("--k must be >= 1")

    cases = _load_golden()
    rubric, judge_model, rubric_version = _load_rubric()
    run_name = args.run_name or f"run-{datetime.now():%Y%m%d-%H%M%S}"
    print(f"[evals] {len(cases)} cases · judge={judge_model} rubric={rubric_version} · {run_name}")

    if not warm_router():
        print("[evals] ERROR: semantic router did not warm", file=sys.stderr)
        sys.exit(2)

    lf = None if args.no_langfuse else _langfuse_client()
    if lf:
        _ensure_dataset(lf, cases)

    structural_results, judge_scores, judge_rows = [], [], []
    t0 = time.time()
    for c in cases:
        if c["kind"] == "structural":
            actual = cascade_route(c["input"])
            passed = H.route_match(c["expected_route"], actual)
            rec = {"id": c["id"], "passed": passed,
                   "discriminating": bool(c.get("discriminating")),
                   "input": c["input"], "expected": c["expected_route"], "actual": actual}
            structural_results.append(rec)
            _log_case(lf, run_name, c, output=actual,
                      score_name="route_match", score=1.0 if passed else 0.0)
        elif c["kind"] == "judge" and not args.no_judge:
            # pass^k: the reply is regenerated k times (the stochastic step — the
            # judge is deterministic at temp=0), each judged independently. We flatten
            # ALL k scores into the gate list, so the judge floor now applies to the
            # WORST single run (pass^k spirit — a case that only sometimes clears the
            # bar is not "passing"). Per-case consistency is reported separately.
            runs = []
            for _ in range(args.k):
                reply = _generate_reply(c["input"])
                raw, norm, rationale = H.parse_judge_score(
                    _judge(c["input"], reply, rubric, judge_model))
                norm = 0.0 if norm is None else norm
                runs.append({"reply": reply, "raw": raw, "score": norm,
                             "rationale": rationale})
                judge_scores.append(norm)
            mean = sum(r["score"] for r in runs) / len(runs)
            mn = min(r["score"] for r in runs)
            pass_k = all(r["score"] >= H.DEFAULT_JUDGE_FLOOR for r in runs)
            judge_rows.append({"id": c["id"], "input": c["input"], "k": args.k,
                               "runs": runs, "mean": mean, "min": mn, "pass_k": pass_k})
            # Langfuse: one trace per case (shape unchanged), scored with the case mean.
            _log_case(lf, run_name, c, output=runs[0]["reply"],
                      score_name="judge", score=mean, comment=runs[0]["rationale"])

    if lf:
        # Drain the async ingestion queue BEFORE we exit — flush() alone can return
        # while sends are still in flight, and sys.exit() would kill them.
        try:
            lf.flush()
            lf.shutdown()
        except Exception:
            pass

    judged = not args.no_judge
    gate = H.evaluate_gate(structural_results, judge_scores if judged else [])
    code = _report(structural_results, judge_rows, judge_scores, gate, run_name,
                   judged=judged, elapsed=time.time() - t0)
    if args.json_out:
        path = _write_json(structural_results, judge_rows, gate, run_name,
                           k=args.k, judged=judged, elapsed=time.time() - t0)
        print(f"[evals] wrote {path}")
    sys.exit(code)


def _category_breakdown(structural):
    """Per-route pass/total, so a regression in one intent is visible instead of
    hidden inside an aggregate route-match percentage."""
    cats: dict = {}
    for r in structural:
        route = r["expected"]
        c = cats.setdefault(route, {"pass": 0, "total": 0, "disc": 0})
        c["total"] += 1
        c["pass"] += 1 if r["passed"] else 0
        c["disc"] += 1 if r["discriminating"] else 0
    return dict(sorted(cats.items()))


def _write_json(structural, judge_rows, gate, run_name, *, k, judged, elapsed):
    """Structured per-case artifact — a reviewable JSON file (no DB coupling; the
    simpler choice), one per run, so results are diffable and machine-readable for a
    later CI split without a rewrite."""
    out = {
        "run_name": run_name,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "elapsed_s": round(elapsed, 1),
        "k": k,
        "judged": judged,
        "gate": {"passed": gate["passed"], "reasons": gate["reasons"],
                 "judge_mean": gate["judge_mean"], "judge_min": gate["judge_min"]},
        "structural": {
            "total": len(structural),
            "passed": sum(1 for r in structural if r["passed"]),
            "by_route": _category_breakdown(structural),
            "cases": structural,
        },
        "judge": {
            "cases": [{"id": r["id"], "input": r["input"], "k": r["k"],
                       "mean": r["mean"], "min": r["min"], "pass_k": r["pass_k"],
                       "runs": r["runs"]} for r in judge_rows],
        } if judged else None,
    }
    results_dir = HERE / "results"
    results_dir.mkdir(exist_ok=True)
    path = results_dir / f"{run_name}.json"
    path.write_text(json.dumps(out, indent=2))
    return path


# ── Langfuse (robust/optional) ───────────────────────────────────────────────

def _langfuse_client():
    try:
        import logging
        # The async ingestion consumer logs at ERROR; keep it from spamming the
        # gate output. Logging is best-effort observability, never the gate.
        logging.getLogger("langfuse").setLevel(logging.CRITICAL)
        from langfuse import Langfuse
        c = Langfuse(public_key=os.getenv("LANGFUSE_PUBLIC_KEY"),
                     secret_key=os.getenv("LANGFUSE_SECRET_KEY"),
                     host=os.getenv("LANGFUSE_HOST", "http://localhost:3000"))
        if not c.auth_check():
            print("[evals] Langfuse auth failed — logging disabled")
            return None
        return c
    except Exception as e:
        print(f"[evals] Langfuse unavailable ({e}) — logging disabled")
        return None


def _ensure_dataset(lf, cases):
    """Register the frozen golden set as a Langfuse dataset ONCE. Items are frozen
    with the fixture, so we only create them when the dataset is missing items —
    re-creating existing ids 400s (and spams the async consumer)."""
    try:
        lf.create_dataset(name=DATASET_NAME,
                          description="Jarvis routing + conversational golden set (frozen).")
    except Exception:
        pass  # already exists
    try:
        existing = {i.id for i in lf.get_dataset(DATASET_NAME).items}
    except Exception:
        existing = set()
    for c in cases:
        if c["id"] in existing:
            continue
        try:
            lf.create_dataset_item(dataset_name=DATASET_NAME, id=c["id"],
                                   input={"text": c["input"]},
                                   expected_output={"route": c["expected_route"], "kind": c["kind"]})
        except Exception:
            pass


def _log_case(lf, run_name, case, *, output, score_name, score, comment=""):
    """One trace per eval case, tagged with the run name + dataset item id so runs
    are filterable/comparable over time, with a NUMERIC score attached. Uses an
    explicit trace_id + create_score(data_type=NUMERIC) — the shape the self-hosted
    ingestion accepts (span.score/score_current_span were silently rejected)."""
    if not lf:
        return
    try:
        tid = lf.create_trace_id()
        with lf.start_as_current_observation(
                name=f"eval:{case['id']}", as_type="evaluator",
                trace_context={"trace_id": tid}, input=case["input"],
                metadata={"run": run_name, "dataset": DATASET_NAME, "item_id": case["id"],
                          "kind": case["kind"], "expected": case["expected_route"]}) as span:
            span.update(output=output)
        lf.create_score(name=score_name, value=float(score), trace_id=tid,
                        data_type="NUMERIC", comment=comment[:400] if comment else None)
    except Exception:
        pass


# ── report + gate ────────────────────────────────────────────────────────────

def _report(structural, judge_rows, judge_scores, gate, run_name, judged, elapsed):
    s_pass = sum(1 for r in structural if r["passed"])
    disc = [r for r in structural if r["discriminating"]]
    disc_pass = sum(1 for r in disc if r["passed"])
    print("\n" + "=" * 68)
    print(f"STRUCTURAL: {s_pass}/{len(structural)} route-match "
          f"({100*s_pass/max(1,len(structural)):.0f}%)  ·  "
          f"discriminating fixed: {disc_pass}/{len(disc)}")
    fails = [r for r in structural if not r["passed"]]
    for r in fails:
        tag = "DISC" if r["discriminating"] else "REGRESSION?"
        print(f"   ✗ [{tag}] {r['id']} {r['input'][:42]!r} → {r['actual']} (want {r['expected']})")

    # Per-route breakdown — a regression is visible by intent, not buried in the mean.
    print("\nBY ROUTE (pass/total, *=has discriminating):")
    cats = _category_breakdown(structural)
    line = ""
    for route, c in cats.items():
        star = "*" if c["disc"] else ""
        cell = f"{route}:{c['pass']}/{c['total']}{star}"
        if len(line) + len(cell) > 64:
            print(f"   {line}"); line = ""
        line += cell + "  "
    if line:
        print(f"   {line}")

    if judged and judge_rows:
        k = judge_rows[0]["k"]
        pass_k_n = sum(1 for r in judge_rows if r["pass_k"])
        print(f"\nJUDGE (pass^{k}): mean {gate['judge_mean']:.2f} · "
              f"worst-run min {gate['judge_min']:.2f} · "
              f"consistent {pass_k_n}/{len(judge_rows)} cases cleared floor on all {k} runs")
        for jr in judge_rows:
            scores = "/".join(f"{r['score']:.1f}" for r in jr["runs"])
            flag = "" if jr["pass_k"] else "  ⚠ inconsistent"
            print(f"   {jr['id']} {jr['input'][:30]!r}  runs=[{scores}] "
                  f"mean={jr['mean']:.2f}{flag}")

    print("\n" + "-" * 68)
    if gate["passed"]:
        print(f"GATE: ✅ PASS   (structural {s_pass}/{len(structural)}, "
              f"judge mean {gate['judge_mean']:.2f})  [{elapsed:.0f}s]")
        return 0
    print("GATE: ❌ FAIL")
    for reason in gate["reasons"]:
        print(f"   • {reason}")
    return 1


if __name__ == "__main__":
    main()
