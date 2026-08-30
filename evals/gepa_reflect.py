#!/usr/bin/env python3
"""Run GEPA reflection through Jarvis's GPT-first, Claude-fallback model seam."""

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

from config.config import MODEL_COMPLEX
from core.api_client import call_model


def reflect(prompt, model: str) -> str:
    messages = prompt if isinstance(prompt, list) else [{"role": "user", "content": str(prompt)}]
    response = call_model(
        messages=messages,
        system=(
            "You are the reflection model inside a bounded GEPA optimization run. "
            "Follow the supplied optimization instructions exactly, preserve Jarvis safety "
            "constraints, and return only the requested candidate content."
        ),
        model=model,
        max_tokens=5000,
    )
    return "\n".join(
        block.text for block in response.content if block.type == "text"
    ).strip()


def main() -> int:
    try:
        request = json.load(sys.stdin)
        result = reflect(request["prompt"], request.get("model") or MODEL_COMPLEX)
        json.dump({"text": result}, sys.stdout, ensure_ascii=False)
        return 0
    except Exception as exc:
        json.dump({"error": f"{type(exc).__name__}: {exc}"}, sys.stdout)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
