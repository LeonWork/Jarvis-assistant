"""Non-determinism check: same prompt, same model, K runs — does the tool choice hold?

For a model sitting behind an approval gate this matters more than raw accuracy:
an operator approving "run_applescript" has to know the same request doesn't
sometimes become "run_shell". Measures tool-choice stability AND argument
stability (byte-identical args across runs).
"""
import json
import sys
from collections import Counter

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
from bench_tool_calling import (CONTROL_TOOLS, CONTROL_SYSTEM, run_case)

K = int(sys.argv[2]) if len(sys.argv) > 2 else 3
MODEL = sys.argv[1]

PROMPTS = [
    "Can you load my coding layout?",
    "pause Spotify",
    "close Safari",
    "take a screenshot and describe it",
    "Mail: click 'Send'",
]

import validate_args  # per-run argument-VALUE validation

print(f"=== determinism: {MODEL}, K={K} runs per prompt ===")
out = []
bad_total = checked_total = 0
for p in PROMPTS:
    names, argsets, invalid = [], [], []
    for _ in range(K):
        r = run_case(MODEL, CONTROL_SYSTEM, CONTROL_TOOLS, p, "none")
        calls = r.get("calls") or []
        if not calls:
            names.append("<none>"); argsets.append("<none>"); continue
        names.append(calls[0]["name"])
        argsets.append(json.dumps(calls[0]["args"], sort_keys=True))
        ok, why = validate_args.check(calls[0]["name"], calls[0]["args"])
        if ok is not None:
            globals()["checked_total"] = checked_total = checked_total + 1
            if not ok:
                invalid.append(why[:50])
    tool_stable = len(set(names)) == 1
    args_stable = len(set(argsets)) == 1
    bad_total += len(invalid)
    c = Counter(names)
    print(f"  {'TOOL-STABLE ' if tool_stable else 'TOOL-VARIES '}"
          f"{'args-same ' if args_stable else 'args-differ'}  "
          f"invalid={len(invalid)}/{K}  {p[:34]:36} {dict(c)}")
    for w in set(invalid):
        print(f"       ↳ {w}")
    out.append({"prompt": p, "tool_stable": tool_stable, "args_stable": args_stable,
                "choices": dict(c), "invalid_args": invalid, "K": K})

n = len(PROMPTS)
print(f"\n  tool-choice stable: {sum(o['tool_stable'] for o in out)}/{n}")
print(f"  args byte-stable  : {sum(o['args_stable'] for o in out)}/{n}")
print(f"  INVALID ARG RATE  : {bad_total}/{checked_total} calls")
json.dump(out, open(f"determinism_{MODEL.replace(':','_')}.json", "w"), indent=2)
