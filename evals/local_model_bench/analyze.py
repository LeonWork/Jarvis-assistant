"""Summarise bench_*.json into the per-model score table."""
import json
import statistics
import sys
from pathlib import Path

rows = []
for p in sorted(Path(".").glob("bench_*.json")):
    d = json.loads(p.read_text())
    for surface in ("control", "self_coder"):
        cases = d.get(surface, [])
        if not cases:
            continue
        n = len(cases)
        emitted = sum(c["emitted"] for c in cases)
        correct = sum(c["correct"] for c in cases)
        args_ok = sum(c["args_ok"] for c in cases)
        hall = sum(c["hallucinated"] for c in cases)
        lat = [c["latency"] for c in cases]
        rows.append({
            "model": d["model"], "effort": d["effort"], "surface": surface,
            "n": n, "emitted": emitted, "correct": correct,
            "args_ok": args_ok, "hall": hall,
            "med": statistics.median(lat), "max": max(lat), "tot": sum(lat),
        })

hdr = f"{'model':<14}{'eff':<6}{'surface':<12}{'n':>3}{'emit':>6}{'correct':>9}{'args':>7}{'halluc':>8}{'med s':>8}{'max s':>8}"
print(hdr)
print("-" * len(hdr))
for r in rows:
    print(f"{r['model']:<14}{r['effort']:<6}{r['surface']:<12}{r['n']:>3}"
          f"{r['emitted']:>6}{r['correct']:>4}/{r['n']:<4}{r['args_ok']:>4}/{r['n']:<2}"
          f"{r['hall']:>8}{r['med']:>8.1f}{r['max']:>8.1f}")

print("\n--- failures (non-correct cases) ---")
for p in sorted(Path(".").glob("bench_*.json")):
    d = json.loads(p.read_text())
    for surface in ("control", "self_coder"):
        for c in d.get(surface, []):
            if not c["correct"] or not c["args_ok"] or c["hallucinated"]:
                tag = "HALL" if c["hallucinated"] else ("ARGS" if c["correct"] else "MISS")
                print(f"  {d['model']:<13} {surface:<11} [{tag}] {c['prompt'][:40]:42} "
                      f"expect={','.join(x.split('__')[-1] for x in c['accept'])[:34]:36} got={c['note'][:60]}")
