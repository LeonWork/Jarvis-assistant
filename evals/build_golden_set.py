"""Build a stratified golden regression set from command_history.

Provenance / re-runnable curation step — NOT part of the merge gate. Emits a
candidate JSONL that is then hand-reviewed and frozen as golden_set.jsonl.

Strategy:
  * Read the 992 command_history rows (all recorded was_correct=1 → the routed_to
    label IS ground truth).
  * Normalize routed_to into the canonical route space; drop internal/meta routes.
  * Warm the live cascade and predict each candidate's route, flagging DIFFER
    (cascade disagrees with the ground-truth route) — the discriminating cases.
  * Stratify: take EVERY DIFFER case (they are rare and precious), then fill each
    route up to a cap with AGREE cases so rare intents aren't drowned out.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from evals.route_space import normalize_routed_to, CANONICAL_ROUTES, CHITCHAT
from evals.cascade import warm_router, cascade_route

DB = Path(__file__).parent.parent / "memory" / "jarvis.db"
OUT = Path(__file__).parent / "golden_candidates.jsonl"
PER_ROUTE_CAP = 6          # max AGREE cases per route (DIFFER cases are always kept)


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, raw_input, routed_to FROM command_history "
        "WHERE raw_input IS NOT NULL AND length(trim(raw_input)) > 0"
    ).fetchall()
    conn.close()

    print(f"[build] {len(rows)} command_history rows; warming router…")
    if not warm_router():
        print("[build] ERROR: semantic router did not warm; aborting.")
        sys.exit(1)

    # Dedup identical inputs (keep first), normalize, predict.
    seen = set()
    cands = defaultdict(list)   # canonical route -> list of candidate dicts
    for r in rows:
        text = r["raw_input"].strip()
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        exp = normalize_routed_to(r["routed_to"])
        if exp is None:
            continue
        pred = cascade_route(text)
        cands[exp].append({
            "input": text,
            "expected_route": exp,
            "cascade_pred": pred,
            "differ": pred != exp,
            "source_rowid": int(r["id"]),
        })

    golden = []
    for route in CANONICAL_ROUTES:
        items = cands.get(route, [])
        differ = [c for c in items if c["differ"]]
        agree = [c for c in items if not c["differ"]]
        picked = differ + agree[:max(0, PER_ROUTE_CAP - len(differ) if len(differ) < PER_ROUTE_CAP else 2)]
        golden.extend(picked)
        print(f"[build] {route:<14} candidates={len(items):<3} differ={len(differ):<2} picked={len(picked)}")

    for i, c in enumerate(golden, 1):
        c["id"] = f"g{i:03d}"
    with open(OUT, "w") as f:
        for c in golden:
            f.write(json.dumps(c) + "\n")
    n_differ = sum(1 for c in golden if c["differ"])
    print(f"\n[build] wrote {len(golden)} candidates ({n_differ} DIFFER) → {OUT}")


if __name__ == "__main__":
    main()
