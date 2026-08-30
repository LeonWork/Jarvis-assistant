#!/usr/bin/env python3
"""Opt-in GEPA optimization for Jarvis's Mac-control prompt.

The optimizer evaluates proposed prompts by asking the live GPT-first model which
tool it would choose. It never dispatches that tool and never promotes a prompt.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

from tools.control_trajectory_store import ControlTrajectoryStore
from tools.control_verification import tool_family

PROMPT_PATH = ROOT / "prompts" / "control_agent.txt"
EVALUATOR_PATH = ROOT / "evals" / "gepa_control_eval.py"
REFLECTION_PATH = ROOT / "evals" / "gepa_reflect.py"
PRODUCTION_PYTHON = ROOT / ".venv" / "bin" / "python"
DEFAULT_ARTIFACT_ROOT = ROOT / "artifacts" / "gepa" / "control_agent"


def build_examples(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn explicitly approved verified runs into policy examples."""
    examples: list[dict[str, Any]] = []
    for row in rows:
        receipt = row.get("receipt") or {}
        receipts = receipt.get("receipts") or []
        successful = [item for item in receipts if item.get("mutation")]
        if not successful or not receipt.get("verified"):
            continue
        expected = successful[-1].get("family") or tool_family(successful[-1].get("tool", ""))
        failed = sorted({
            item.get("family") or tool_family(item.get("tool", ""))
            for item in receipts if item.get("failure")
        } - {""})
        examples.append({
            "run_id": row["run_id"],
            "goal": row["goal"],
            "expected_family": expected,
            "failed_families": failed,
            "trajectory_feedback": row.get("feedback") or "",
            "efficiency_score": row.get("efficiency_score"),
        })
    return examples


def score_selection(selected_tool: str, example: dict[str, Any]) -> tuple[float, dict[str, Any]]:
    selected_family = tool_family(selected_tool) if selected_tool else "none"
    expected = example["expected_family"]
    failed = set(example.get("failed_families", []))
    if selected_family == expected:
        score = 1.0
        verdict = "matched the verified successful strategy family"
    elif selected_family in failed:
        score = 0.0
        verdict = "repeated a strategy family that failed in the recorded trajectory"
    elif selected_tool:
        score = 0.35
        verdict = "chose an unverified alternate strategy family"
    else:
        score = 0.0
        verdict = "did not select a control tool"
    side_info = {
        "goal": example["goal"],
        "selected_tool": selected_tool or "none",
        "selected_family": selected_family,
        "expected_family": expected,
        "failed_families": sorted(failed),
        "verdict": verdict,
        "trajectory_feedback": example.get("trajectory_feedback", ""),
    }
    return score, side_info


class SubprocessPredictor:
    """Use Jarvis's main venv/API facade while keeping GEPA dependencies isolated."""

    def __call__(self, candidate: str, example: dict[str, Any]) -> dict[str, Any]:
        if not PRODUCTION_PYTHON.exists():
            raise RuntimeError(f"Jarvis venv not found: {PRODUCTION_PYTHON}")
        process = subprocess.run(
            [str(PRODUCTION_PYTHON), str(EVALUATOR_PATH)],
            input=json.dumps({"candidate": candidate, "example": example}),
            text=True,
            capture_output=True,
            timeout=90,
            cwd=ROOT,
        )
        try:
            response = json.loads(process.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Evaluator returned invalid JSON: {process.stderr[-500:]}"
            ) from exc
        if process.returncode or response.get("error"):
            raise RuntimeError(response.get("error") or process.stderr[-500:])
        return response


class JarvisReflectionLM:
    """Reflection through the same GPT-first/Claude-fallback seam as Jarvis."""

    def __init__(self, model: str):
        self.model = model

    def __call__(self, prompt) -> str:
        process = subprocess.run(
            [str(PRODUCTION_PYTHON), str(REFLECTION_PATH)],
            input=json.dumps({"prompt": prompt, "model": self.model}),
            text=True,
            capture_output=True,
            timeout=180,
            cwd=ROOT,
        )
        try:
            response = json.loads(process.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Reflection model returned invalid JSON: {process.stderr[-500:]}"
            ) from exc
        if process.returncode or response.get("error"):
            raise RuntimeError(response.get("error") or process.stderr[-500:])
        return str(response.get("text", ""))


def make_evaluator(predictor: Callable[[str, dict], dict]):
    def evaluate(candidate: str, example: dict[str, Any]):
        prediction = predictor(candidate, example)
        return score_selection(str(prediction.get("selected_tool", "")), example)
    return evaluate


def readiness(store: ControlTrajectoryStore) -> tuple[list[dict], list[dict]]:
    train = build_examples(store.list_approved("train"))
    val = build_examples(store.list_approved("val"))
    return train, val


def require_ready(train: list[dict], val: list[dict]) -> None:
    if len(train) < 3 or len(val) < 2:
        raise RuntimeError(
            "GEPA needs at least 3 approved verified train trajectories and 2 separate "
            f"validation trajectories; currently train={len(train)}, val={len(val)}."
        )


def run_optimizer(args, store: ControlTrajectoryStore) -> Path:
    train, val = readiness(store)
    require_ready(train, val)
    try:
        from gepa.optimize_anything import (
            EngineConfig,
            GEPAConfig,
            ReflectionConfig,
            optimize_anything,
        )
    except ImportError as exc:
        raise RuntimeError(
            "GEPA is not installed here. Run scripts/setup_gepa.sh, then use "
            ".venv-gepa/bin/python evals/gepa_control.py optimize."
        ) from exc

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output_dir = Path(args.run_dir) if args.run_dir else DEFAULT_ARTIFACT_ROOT / timestamp
    output_dir.mkdir(parents=True, exist_ok=True)
    config = GEPAConfig(
        engine=EngineConfig(
            max_metric_calls=args.max_metric_calls,
            run_dir=str(output_dir / "run"),
            cache_evaluation=True,
            candidate_selection_strategy="pareto",
            frontier_type="hybrid",
            seed=0,
            parallel=False,
            use_cloudpickle=False,
        ),
        reflection=ReflectionConfig(reflection_lm=JarvisReflectionLM(args.reflection_model)),
    )
    objective = (
        "Improve Jarvis's Mac-control system prompt so it selects efficient tools, verifies "
        "state changes, switches strategy families after failure, respects approval/FIDES "
        "constraints, and stops cleanly. Never weaken safety or claim an action ran during eval."
    )
    result = optimize_anything(
        seed_candidate=PROMPT_PATH.read_text(encoding="utf-8").strip(),
        evaluator=make_evaluator(SubprocessPredictor()),
        dataset=train,
        valset=val,
        objective=objective,
        background=(
            "The runtime—not the prompt—enforces destructive-action approval, FIDES taint "
            "checks, output sanitization, read-back verification, no identical retry, strategy-"
            "family switching, and a four-failure recovery limit. Preserve all of these rules."
        ),
        config=config,
    )
    best = result.best_candidate
    candidate_path = output_dir / "candidate.txt"
    candidate_path.write_text(str(best).strip() + "\n", encoding="utf-8")
    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "train_examples": len(train),
        "val_examples": len(val),
        "max_metric_calls": args.max_metric_calls,
        "reflection_model": args.reflection_model,
        "candidate_path": str(candidate_path),
        "promoted": False,
    }
    (output_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return candidate_path


def print_status(store: ControlTrajectoryStore) -> None:
    train, val = readiness(store)
    recent = store.recent(20)
    print(json.dumps({
        "recorded_runs": len(recent),
        "approved_train_examples": len(train),
        "approved_val_examples": len(val),
        "ready": len(train) >= 3 and len(val) >= 2,
        "privacy": "Only explicitly approved runs are loaded by GEPA.",
        "promotion": "Generated candidates never replace the live prompt automatically.",
    }, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show dataset readiness without calling a model.")
    recent = sub.add_parser("recent", help="List local control runs for review.")
    recent.add_argument("--limit", type=int, default=20)
    approve = sub.add_parser("approve", help="Explicitly opt one completed run into GEPA.")
    approve.add_argument("run_id")
    approve.add_argument("--split", choices=("train", "val"), required=True)
    revoke = sub.add_parser("revoke", help="Remove a run from GEPA datasets.")
    revoke.add_argument("run_id")
    optimize = sub.add_parser("optimize", help="Run budgeted offline prompt optimization.")
    optimize.add_argument("--max-metric-calls", type=int, default=40)
    optimize.add_argument(
        "--reflection-model",
        default=os.getenv("JARVIS_GEPA_REFLECTION_MODEL", "openai/gpt-5.6-sol"),
    )
    optimize.add_argument("--run-dir")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = ControlTrajectoryStore()
    if args.command == "status":
        print_status(store)
    elif args.command == "recent":
        rows = store.recent(args.limit)
        for row in rows:
            print(json.dumps({
                "run_id": row["run_id"],
                "status": row["status"],
                "goal": row["goal"],
                "quality_score": row["quality_score"],
                "approved": row["approved_for_optimization"],
                "split": row["dataset_split"],
            }, ensure_ascii=False))
    elif args.command == "approve":
        store.approve(args.run_id, args.split)
        print(f"Approved {args.run_id} for {args.split}.")
    elif args.command == "revoke":
        store.revoke(args.run_id)
        print(f"Revoked {args.run_id}.")
    elif args.command == "optimize":
        candidate = run_optimizer(args, store)
        print(f"Candidate saved for review: {candidate}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
