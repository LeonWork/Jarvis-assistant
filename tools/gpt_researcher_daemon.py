"""
JARVIS GPT-RESEARCHER DAEMON  (runs INSIDE the isolated .venv-gptresearcher)

This process is spawned and owned by agents/self_coder.py (via the facade in
tools/gpt_research_client.py) in the MAIN venv. It exists so GPT-Researcher —
which pulls the whole LangChain 1.0 + litellm stack and pins numpy<2.3.0
(conflicting with the main app's numpy 2.4.6 / numba / whisper) — stays fully
isolated in its own interpreter. The two processes talk over a tiny
newline-delimited JSON protocol on stdin/stdout, exactly like the browser-use
daemon.

Protocol
--------
Parent  -> daemon :  one JSON object per line on stdin, e.g.
    {"cmd": "research", "query": "...", "report_type": "research_report", "tone": "objective"}
    {"cmd": "ping"}

daemon -> parent :  exactly ONE response line per command, prefixed with a
    sentinel so any stray library logging (which we force to stderr) can never
    corrupt the channel:
        <SENTINEL>{"ok": true, "report": "...", "sources": [...], ...}

LLM configuration (set by the parent via env before spawn)
----------------------------------------------------------
    FAST_LLM   = openai:gpt-5.6-terra  (cheap sub-steps)
    SMART_LLM  = openai:gpt-5.6-terra  (report writing)
    STRATEGIC_LLM = openai:gpt-5.6-sol (research planning)
    EMBEDDING  = openai:text-embedding-3-small (vector similarity only)
    RETRIEVER  = duckduckgo                     (no API key needed)
GPT-Researcher reads ANTHROPIC_API_KEY / OPENAI_API_KEY from the environment;
neither key is ever echoed into the protocol or the report.
"""

import asyncio
import json
import logging
import os
import sys
import traceback

SENTINEL = "\x01JARVIS_RPC\x01"

# ── keep stdout pristine: everything noisy goes to stderr ────────────────────
os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
for noisy in ("gpt_researcher", "httpx", "httpcore", "openai", "anthropic",
              "langchain", "urllib3", "primp", "root"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

from gpt_researcher import GPTResearcher            # noqa: E402
from gpt_researcher.utils.enum import Tone          # noqa: E402


def _tone(name: str) -> Tone:
    try:
        return Tone[name.capitalize()]
    except Exception:
        return Tone.Objective


async def _run_research(query: str, report_type: str, tone: str) -> dict:
    """Conduct research + write a report. Returns report text, sources, costs."""
    researcher = GPTResearcher(
        query=query,
        report_type=report_type,
        tone=_tone(tone),
        verbose=False,
    )
    await researcher.conduct_research()
    report = await researcher.write_report()

    # Citations: GPT-Researcher tracks both the raw source dicts and the flat
    # list of URLs it actually visited.
    try:
        source_urls = researcher.get_source_urls() or []
    except Exception:
        source_urls = []
    try:
        raw_sources = researcher.get_research_sources() or []
    except Exception:
        raw_sources = []
    # Normalise sources to {title, url} — enough for a citation list, and small
    # enough to cross the JSON channel without dragging full page bodies.
    sources = []
    seen = set()
    for s in raw_sources:
        url = (s.get("url") if isinstance(s, dict) else None) or ""
        if not url or url in seen:
            continue
        seen.add(url)
        title = (s.get("title") if isinstance(s, dict) else None) or url
        sources.append({"title": title[:200], "url": url})
    for url in source_urls:
        if url and url not in seen:
            seen.add(url)
            sources.append({"title": url, "url": url})

    try:
        costs = float(researcher.get_costs() or 0.0)
    except Exception:
        costs = 0.0

    return {
        "ok": True,
        "report": report or "",
        "sources": sources,
        "cost": costs,
    }


def handle(req: dict) -> dict:
    cmd = req.get("cmd")
    if cmd == "close":
        return {"ok": True}
    if cmd == "ping":
        return {
            "ok": True,
            "fast_llm": os.environ.get("FAST_LLM"),
            "smart_llm": os.environ.get("SMART_LLM"),
            "strategic_llm": os.environ.get("STRATEGIC_LLM"),
            "retriever": os.environ.get("RETRIEVER"),
        }
    if cmd == "research":
        query = req.get("query", "").strip()
        if not query:
            return {"ok": False, "error": "empty query"}
        report_type = req.get("report_type", "research_report")
        tone = req.get("tone", "objective")
        return asyncio.run(_run_research(query, report_type, tone))
    return {"ok": False, "error": f"unknown cmd {cmd!r}"}


def main():
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            out.write(SENTINEL + json.dumps({"ok": False, "error": f"bad json: {e}"}) + "\n")
            out.flush()
            continue
        try:
            resp = handle(req)
        except Exception as e:
            resp = {"ok": False, "error": str(e), "trace": traceback.format_exc()[-1200:]}
        out.write(SENTINEL + json.dumps(resp) + "\n")
        out.flush()
        if req.get("cmd") == "close":
            break


if __name__ == "__main__":
    main()
