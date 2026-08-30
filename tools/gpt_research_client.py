"""
JARVIS GPT-RESEARCHER CLIENT  (runs in the MAIN venv)

Parent-side driver for the isolated GPT-Researcher daemon
(tools/gpt_researcher_daemon.py in .venv-gptresearcher). GPT-Researcher pulls
the LangChain 1.0 + litellm stack and pins numpy<2.3.0, which conflicts with the
main app (numpy 2.4.6 / numba / whisper), so it is NEVER imported here. It lives
in its own virtualenv and is invoked as a one-shot subprocess over a single-line
JSON protocol — the same isolation pattern as tools/browser_agent.py ↔
tools/browser_use_daemon.py.

A research run is heavy and independent (no session state to keep warm), so the
subprocess is spawned per query and exits on EOF — no long-lived daemon, reader
thread, or stale-state management needed.

LLM routing (cost-tiered, mirrors config.MODEL_SIMPLE / MODEL_COMPLEX):
    FAST_LLM  / SMART_LLM  = gpt-5.6-terra  (sub-steps + report writing)
    STRATEGIC_LLM          = gpt-5.6-sol    (research planning)
    fallback               = matching Claude tiers if the GPT run fails
    EMBEDDING              = openai:text-embedding-3-small (vector similarity)
    RETRIEVER              = duckduckgo            (no extra API key)

Neither ANTHROPIC_API_KEY nor OPENAI_API_KEY is ever passed on the command line
or echoed back through the protocol — both are inherited via the child's
environment only.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_VENV_PYTHON = _ROOT / ".venv-gptresearcher" / "bin" / "python"
_DAEMON = _ROOT / "tools" / "gpt_researcher_daemon.py"
_SENTINEL = "\x01JARVIS_RPC\x01"

# Cost-tiered GPT-primary routing. Kept as module constants (not imported from
# config) so this file has zero main-app import weight beyond stdlib.
_GPT_MODELS = (
    "openai:gpt-5.6-terra",
    "openai:gpt-5.6-terra",
    "openai:gpt-5.6-sol",
)
_CLAUDE_MODELS = (
    "anthropic:claude-sonnet-4-6",
    "anthropic:claude-sonnet-4-6",
    "anthropic:claude-opus-4-8",
)
_EMBEDDING = "openai:text-embedding-3-small"
_RETRIEVER = "duckduckgo"


def is_available() -> bool:
    return _VENV_PYTHON.exists() and _DAEMON.exists()


def _child_env(models: tuple[str, str, str] = _GPT_MODELS) -> dict:
    env = dict(os.environ)
    env["FAST_LLM"], env["SMART_LLM"], env["STRATEGIC_LLM"] = models
    env["EMBEDDING"] = _EMBEDDING
    env["RETRIEVER"] = _RETRIEVER
    env.setdefault("ANONYMIZED_TELEMETRY", "false")
    # opus planning + sonnet writing can run long on a broad topic; give the
    # smart model room without letting sub-steps explode.
    env.setdefault("FAST_TOKEN_LIMIT", "3000")
    env.setdefault("SMART_TOKEN_LIMIT", "6000")
    return env


def _parse_response(stdout: str) -> dict:
    """Pull the single sentinel-prefixed JSON line out of the child's stdout."""
    for line in stdout.splitlines():
        idx = line.find(_SENTINEL)
        if idx == -1:
            continue
        payload = line[idx + len(_SENTINEL):].strip()
        try:
            return json.loads(payload)
        except Exception:
            continue
    return {"ok": False, "error": "no valid response from researcher"}


def run_research(query: str, report_type: str = "research_report",
                 tone: str = "objective", timeout: float = 900) -> dict:
    """
    Run one GPT-Researcher pass in the isolated venv.

    Returns a dict:
        {"ok": True, "report": <markdown str>, "sources": [{"title","url"}...],
         "cost": <float>}
    or {"ok": False, "error": <str>} on failure.
    """
    if not is_available():
        return {
            "ok": False,
            "error": (
                "GPT-Researcher environment missing. Run: "
                "python3 -m venv .venv-gptresearcher && "
                ".venv-gptresearcher/bin/pip install gpt-researcher "
                "langchain-openai langchain-anthropic"
            ),
        }
    req = json.dumps({
        "cmd": "research",
        "query": query,
        "report_type": report_type,
        "tone": tone,
    })
    def _run(models):
        return subprocess.run(
            [str(_VENV_PYTHON), str(_DAEMON)],
            input=req + "\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=_child_env(models),
            timeout=timeout,
        )
    try:
        proc = _run(_GPT_MODELS)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"research timed out after {int(timeout)}s"}
    except Exception as e:
        return {"ok": False, "error": f"subprocess failed: {e}"}

    resp = _parse_response(proc.stdout)
    if resp.get("ok"):
        resp["provider"] = "openai"
        return resp

    # A research run is self-contained, so retrying the whole run is safer than
    # mixing providers mid-report.
    try:
        fallback_proc = _run(_CLAUDE_MODELS)
    except subprocess.TimeoutExpired:
        return resp
    except Exception:
        return resp
    fallback = _parse_response(fallback_proc.stdout)
    fallback["provider"] = "anthropic"
    fallback["primary_error"] = resp.get("error", "GPT research failed")
    return fallback


def ping() -> dict:
    """Quick liveness/config check without running research."""
    if not is_available():
        return {"ok": False, "error": "unavailable"}
    try:
        proc = subprocess.run(
            [str(_VENV_PYTHON), str(_DAEMON)],
            input=json.dumps({"cmd": "ping"}) + "\n",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, env=_child_env(), timeout=60,
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return _parse_response(proc.stdout)


# ── Report → knowledge-base markdown translation ─────────────────────────────

def format_sources(sources: list) -> str:
    """Render the source list as a markdown citation block."""
    if not sources:
        return ""
    lines = ["## Sources"]
    for i, s in enumerate(sources, 1):
        title = (s.get("title") or s.get("url") or "").strip()
        url = (s.get("url") or "").strip()
        if url and title and title != url:
            lines.append(f"{i}. [{title}]({url})")
        elif url:
            lines.append(f"{i}. {url}")
    return "\n".join(lines)


if __name__ == "__main__":
    # Manual smoke test: python3 -m tools.gpt_research_client "your query"
    q = " ".join(sys.argv[1:]) or "What is the Pomodoro technique?"
    print(f"Researching: {q}")
    r = run_research(q)
    if r.get("ok"):
        print(r["report"][:1500])
        print("\n--- SOURCES ---")
        print(format_sources(r.get("sources", [])))
        print(f"\nCost: ${r.get('cost', 0):.4f}")
    else:
        print("ERROR:", r.get("error"))
