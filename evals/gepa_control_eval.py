#!/usr/bin/env python3
"""Safe model-side evaluator: propose one control tool, never dispatch it."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

from agents.control_agent import TOOLS
from config.config import MODEL_COMPLEX
from core.api_client import call_model


def propose(candidate: str, example: dict) -> dict:
    failed = ", ".join(example.get("failed_families", [])) or "none"
    response = call_model(
        messages=[{
            "role": "user",
            "content": (
                f"GOAL: {example['goal']}\n"
                f"Strategy families already known to have failed: {failed}\n\n"
                "This is an OFFLINE POLICY EVALUATION. Select exactly one best next tool call. "
                "Do not claim the action ran and do not provide a final answer."
            ),
        }],
        system=candidate,
        model=MODEL_COMPLEX,
        tools=TOOLS,
        max_tokens=350,
    )
    for block in response.content:
        if block.type == "tool_use":
            return {"selected_tool": block.name, "arguments": block.input}
    text = " ".join(
        block.text for block in response.content if block.type == "text"
    ).strip()
    return {"selected_tool": "", "text": text[:500]}


def main() -> int:
    try:
        request = json.load(sys.stdin)
        result = propose(str(request["candidate"]), dict(request["example"]))
        json.dump(result, sys.stdout, ensure_ascii=False)
        return 0
    except Exception as exc:
        json.dump({"error": f"{type(exc).__name__}: {exc}"}, sys.stdout)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
