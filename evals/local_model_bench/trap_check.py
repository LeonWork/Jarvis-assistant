"""Item 6: does each candidate silently burn its budget on reasoning when tools
are present and reasoning is NOT suppressed?

The fast-tier session found empty content + finish_reason=length at a 100-token
cap. Tool calling changes the picture (the call may arrive in tool_calls rather
than content), so it has to be re-measured against the harder schema rather than
assumed.
"""
import json
import sys
import time

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agents.control_agent import TOOLS as CONTROL_TOOLS, _SYSTEM as CONTROL_SYSTEM

BASE = "http://localhost:11434/v1/chat/completions"
PROMPT = "Can you load my coding layout?"

tools = [{"type": "function", "function": {
    "name": t["name"], "description": t["description"],
    "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
}} for t in CONTROL_TOOLS]


def probe(model, cap, effort):
    payload = {"model": model, "messages": [
        {"role": "system", "content": CONTROL_SYSTEM},
        {"role": "user", "content": PROMPT}],
        "tools": tools, "max_tokens": cap, "stream": False}
    if effort:
        payload["reasoning_effort"] = effort
    t0 = time.time()
    try:
        d = requests.post(BASE, json=payload, timeout=600).json()
    except Exception as e:
        return f"ERROR {type(e).__name__}"
    dt = time.time() - t0
    if "error" in d:
        return f"API-ERROR {str(d['error'])[:80]}"
    ch = d["choices"][0]
    msg = ch.get("message", {})
    calls = msg.get("tool_calls") or []
    content = (msg.get("content") or "").strip()
    ct = d.get("usage", {}).get("completion_tokens", 0)
    verdict = ("TOOL-CALL ok" if calls else
               ("TRAP: empty, no call" if not content else "text-only, no call"))
    return (f"{dt:6.1f}s ct={ct:<5} finish={ch.get('finish_reason'):<7} "
            f"calls={len(calls):<2} {verdict}"
            + (f" -> {calls[0]['function']['name']}" if calls else ""))


for model in sys.argv[1:]:
    print(f"\n=== {model} ===")
    for effort in (None, "none"):
        for cap in (100, 2048):
            label = f"effort={effort or 'DEFAULT(on)':<12} cap={cap:<5}"
            print(f"  {label} {probe(model, cap, effort)}", flush=True)
