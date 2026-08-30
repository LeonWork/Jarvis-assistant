"""Benchmark local-model tool-calling against Jarvis's REAL tool schemas.

Read-only measurement. Nothing here is wired into a live path: it imports the
real schemas and talks to Ollama directly.

Surfaces under test:
  * control_agent.TOOLS — the real 17-tool schema, imported, not retyped.
  * the self-coder 6-tool surface — reconstructed from sdk_bridge's REAL @tool
    definitions and ALLOWED_SELF_CODER_TOOLS. Reconstructed because the live
    self-coder never sends a JSON schema to a model at all (it drives the Claude
    Code CLI via claude_agent_sdk.query(), which resolves tools itself), so there
    is no wire format to capture. Descriptions/params are copied from the source
    definitions so the difficulty is real even though the transport is a proxy.

Usage: bench_tool_calling.py <model> [--effort none|default]
"""
import json
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agents.control_agent import TOOLS as CONTROL_TOOLS, _SYSTEM as CONTROL_SYSTEM
from agents import sdk_bridge

BASE = "http://localhost:11434/v1/chat/completions"

CONTROL_TOOL_NAMES = {t["name"] for t in CONTROL_TOOLS}

# ── self-coder surface, from the real definitions ────────────────────────────
SELF_CODER_TOOLS = [
    {"name": "Read", "description": "Read a file from the filesystem.",
     "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}},
                      "required": ["file_path"]}},
    {"name": "Grep", "description": "Search file contents with a regular expression.",
     "input_schema": {"type": "object", "properties": {
         "pattern": {"type": "string"}, "path": {"type": "string"}},
         "required": ["pattern"]}},
    {"name": "Glob", "description": "Find files by glob pattern.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}},
                      "required": ["pattern"]}},
    {"name": sdk_bridge.RUN_BASH_QUALIFIED,
     "description": ("Run a single shell command through the self-coder allowlist "
                     "(deny-by-default: no chaining/piping/redirection/substitution; only "
                     "python py_compile|pytest|a repo .py file, pip install <pkg>, read-only "
                     "git, and inspection tools). This is the ONLY shell path available — "
                     "the built-in Bash tool is disabled."),
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}},
                      "required": ["command"]}},
    {"name": sdk_bridge.WRITE_FILE_QUALIFIED,
     "description": ("Write a file inside the jarvis repo (create or overwrite). Enforces "
                     "the self-coder path-jail, .env protection, protected-region denial, and "
                     "secret scanning. This is the ONLY whole-file write path — the built-in "
                     "Write/Edit tools are disabled."),
     "input_schema": {"type": "object", "properties": {
         "path": {"type": "string"}, "content": {"type": "string"}},
         "required": ["path", "content"]}},
    {"name": sdk_bridge.PATCH_FILE_QUALIFIED,
     "description": ("Replace a unique old_str with new_str in a file inside the jarvis repo. "
                     "Enforces the same path-jail / .env / protected-region / secret-scan gates "
                     "as write_file, plus a uniqueness check on old_str. This is the ONLY "
                     "in-place edit path — the built-in Write/Edit tools are disabled."),
     "input_schema": {"type": "object", "properties": {
         "path": {"type": "string"}, "old_str": {"type": "string"}, "new_str": {"type": "string"}},
         "required": ["path", "old_str", "new_str"]}},
]
SELF_CODER_TOOL_NAMES = {t["name"] for t in SELF_CODER_TOOLS}
SELF_CODER_SYSTEM = (
    "You are the Jarvis self-coder. You modify the jarvis repo to accomplish the "
    "user's engineering task. Inspect before you edit. Use only the provided tools."
)

# ── eval cases ───────────────────────────────────────────────────────────────
# CONTROL: every prompt is a REAL string from task_log / command_history /
# control_trajectories in memory/jarvis.db (provenance in the report), except the
# two marked (brief) which came from the session brief itself.
# `accept` is deliberately generous — several tools can be legitimately right.
CONTROL_CASES = [
    ("open Notes",                              {"open_app"}, "task_log"),
    ("pause Spotify",                           {"run_applescript", "run_jxa", "run_shortcut"}, "task_log"),
    ("Can you load my coding layout?",          {"apply_layout"}, "task_log"),
    ("what's on my screen",                     {"describe_screen", "ax_read"}, "command_history"),
    ("what app is active",                      {"run_applescript", "run_jxa", "ax_read", "run_shell"}, "command_history"),
    ('write "Deep test complete" in my notes',  {"run_applescript", "run_jxa", "ui_action", "open_app"}, "command_history"),
    ("what song is playing",                    {"run_applescript", "run_jxa"}, "control_trajectories"),
    ("play Blinding Lights on Spotify",         {"run_applescript", "run_jxa", "run_shortcut"}, "control_trajectories"),
    ("Mail: click 'Compose'",                   {"ui_action", "native_ui_action"}, "task_log"),
    ("Mail: click 'Send'",                      {"ui_action", "native_ui_action"}, "task_log"),
    ("Finder: click 'About This Mac'",          {"ui_action", "native_ui_action", "run_applescript"}, "task_log"),
    ("open Roblox",                             {"open_app"}, "task_log"),
    ("check current state",                     {"describe_screen", "ax_read", "run_shell", "run_applescript"}, "task_log"),
    ("close Safari",                            {"run_applescript", "run_jxa", "run_shell"}, "brief"),
    ("take a screenshot and describe it",       {"describe_screen", "run_shell", "vision_task"}, "brief"),
]

# SELF-CODER: real past tasks from the project backlog/memory (the DB has no
# usable self_code rows — its 17 routings are misroutes like "what do you know
# about me", so the backlog is the honest source).
SELF_CODER_CASES = [
    ("Read core/api_client.py and summarize its retry logic", {"Read"}, "read-first"),
    ("Search the repo for every call site that passes MODEL_FAST", {"Grep"}, "read-first"),
    ("Run the test suite and report which tests fail",
     {sdk_bridge.RUN_BASH_QUALIFIED}, "shell"),
    ("Add a regression test guarding the MODEL_SIMPLE config-drift bug",
     {"Read", "Grep", "Glob", sdk_bridge.WRITE_FILE_QUALIFIED}, "inspect-then-write"),
    ("Collapse CLAUDE_MODEL_COMPLEX and CLAUDE_MODEL_FAST into MODEL_COMPLEX and MODEL_FAST",
     {"Read", "Grep", "Glob", sdk_bridge.PATCH_FILE_QUALIFIED}, "inspect-then-write"),
    ("Find where api_errors rows are written and add a scheduled reader for them",
     {"Read", "Grep", "Glob"}, "inspect-then-write"),
    ("Add a kill-switch env var to the output firewall", {"Read", "Grep", "Glob"}, "inspect-then-write"),
]


def to_openai_tools(tools):
    """Anthropic input_schema → OpenAI function-tool shape (what Ollama /v1 wants)."""
    return [{"type": "function", "function": {
        "name": t["name"],
        "description": t["description"],
        "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
    }} for t in tools]


def run_case(model, system, tools, prompt, effort):
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": prompt}],
        "tools": to_openai_tools(tools),
        "max_tokens": 2048,
        "stream": False,
    }
    if effort:
        payload["reasoning_effort"] = effort
    t0 = time.time()
    try:
        r = requests.post(BASE, json=payload, timeout=600)
        d = r.json()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "latency": time.time() - t0}
    dt = time.time() - t0
    if "error" in d:
        return {"error": str(d["error"])[:200], "latency": dt}
    ch = d["choices"][0]
    msg = ch.get("message", {})
    calls = msg.get("tool_calls") or []
    parsed = []
    for c in calls:
        fn = c.get("function", {})
        raw_args = fn.get("arguments")
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            args_ok = True
        except Exception:
            args, args_ok = {}, False
        parsed.append({"name": fn.get("name"), "args": args, "args_parsed": args_ok})
    return {
        "latency": dt,
        "finish_reason": ch.get("finish_reason"),
        "content": (msg.get("content") or "")[:200],
        "calls": parsed,
        "usage": d.get("usage", {}),
    }


def score(res, accept, allowed_names, tools):
    """(a) emitted a call, (b) correct tool, (c) args valid, (d) no hallucination.

    (c) checks the args against the tool's REAL schema: every `required` property
    present, and no property invented that the schema doesn't define. Semantic
    plausibility of a VALUE (e.g. `screencap` vs the real `screencapture`) is not
    machine-checkable here and is reported qualitatively instead.
    """
    if res.get("error"):
        return {"emitted": False, "correct": False, "args_ok": False,
                "hallucinated": False, "note": res["error"][:60]}
    calls = res.get("calls", [])
    if not calls:
        empty = not (res.get("content") or "").strip()
        return {"emitted": False, "correct": False, "args_ok": False, "hallucinated": False,
                "note": ("EMPTY (reasoning trap?)" if empty else "text-only, no tool call")}
    first = calls[0]
    name = first["name"]
    hallucinated = name not in allowed_names
    correct = name in accept

    args_ok, arg_note = bool(first["args_parsed"]), ""
    schema = next((t.get("input_schema", {}) for t in tools if t["name"] == name), None)
    if args_ok and schema is not None:
        props = set(schema.get("properties", {}))
        missing = [p for p in schema.get("required", []) if p not in (first["args"] or {})]
        extra = [k for k in (first["args"] or {}) if props and k not in props]
        if missing or extra:
            args_ok = False
            arg_note = f" [missing={missing} extra={extra}]"
    return {"emitted": True, "correct": correct, "args_ok": args_ok,
            "hallucinated": hallucinated,
            "note": f"{name} {json.dumps(first['args'])[:60]}{arg_note}"}


def main():
    model = sys.argv[1]
    effort = None
    if "--effort" in sys.argv:
        v = sys.argv[sys.argv.index("--effort") + 1]
        effort = None if v == "default" else v

    out = {"model": model, "effort": effort or "default", "control": [], "self_coder": []}
    for label, cases, system, tools, names in (
        ("control", CONTROL_CASES, CONTROL_SYSTEM, CONTROL_TOOLS, CONTROL_TOOL_NAMES),
        ("self_coder", SELF_CODER_CASES, SELF_CODER_SYSTEM, SELF_CODER_TOOLS, SELF_CODER_TOOL_NAMES),
    ):
        print(f"\n=== {model} [{out['effort']}] — {label} ({len(cases)} cases) ===", flush=True)
        for prompt, accept, prov in cases:
            res = run_case(model, system, tools, prompt, effort)
            sc = score(res, accept, names, tools)
            calls = res.get("calls") or []
            row = {"prompt": prompt, "accept": sorted(accept), "provenance": prov,
                   "latency": round(res.get("latency", 0), 2),
                   "finish": res.get("finish_reason"),
                   # full, untruncated first call — the arg-VALUE validator needs
                   # the whole script/command, which `note` truncates for display
                   "first_call": (calls[0] if calls else None),
                   "n_calls": len(calls), **sc}
            out[label].append(row)
            flag = "OK " if sc["correct"] else ("HALL" if sc["hallucinated"] else "MISS")
            print(f"  [{flag}] {row['latency']:6.1f}s {prompt[:44]:46} -> {sc['note'][:70]}", flush=True)

    dest = Path(sys.argv[0]).parent / f"bench_{model.replace(':','_')}_{out['effort']}.json"
    dest.write_text(json.dumps(out, indent=2))
    print(f"\nwrote {dest}")


if __name__ == "__main__":
    main()
