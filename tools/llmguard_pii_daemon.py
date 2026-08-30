"""
JARVIS LLM-GUARD PII DAEMON  (runs INSIDE the isolated .venv-llmguard-pii)

This process is spawned and owned by tools/pii_client.py in the MAIN venv. It
exists so LLM Guard's Anonymize/PII scanner — which pins `python<3.13` and pulls
Presidio + spaCy + a DeBERTa transformer (torch/transformers), none of which
build/run on the main app's arm64 Python 3.13 — stays fully isolated in its own
Python 3.12 interpreter. The two processes talk over the same tiny
newline-delimited JSON protocol on stdin/stdout used by the browser-use and
GPT-Researcher daemons.

Protocol
--------
Parent  -> daemon :  one JSON object per line on stdin, e.g.
    {"cmd": "scan", "text": "..."}
    {"cmd": "ping"}                # triggers/awaits model warm-up
    {"cmd": "close"}               # exit

daemon -> parent :  exactly ONE response line per command, prefixed with a
    sentinel so Presidio/structlog logging (which we force to stderr, but
    belt-and-braces) can never corrupt the channel:
        <SENTINEL>{"ok": true, "findings": [{"type","score","start","end"}], "n": N}
        <SENTINEL>{"ok": true, "ready": true}                 # ping
        <SENTINEL>{"ok": false, "error": "..."}

Detection is LLM Guard's Anonymize scanner with its DEFAULT configuration
(default entity types, threshold 0.5). We do NOT redact — this is WARN mode. We
read structured entities straight from the scanner's fully-configured Presidio
analyzer (`analyze(..., score_threshold=threshold)`, exactly what Anonymize.scan
runs internally) so the parent can log entity-type METADATA to the audit table.
The raw text and the raw matched values are never emitted — only entity type,
score, and character span.
"""

import json
import logging
import os
import sys
import traceback

SENTINEL = "\x01JARVIS_RPC\x01"

# ── keep stdout pristine: everything noisy goes to stderr ────────────────────
os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
for noisy in ("presidio-analyzer", "transformers", "urllib3", "root"):
    logging.getLogger(noisy).setLevel(logging.ERROR)

# Route structlog (LLM Guard's logger) to stderr so it can never hit stdout.
try:
    import structlog
    structlog.configure(
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
    )
except Exception:
    pass


def _emit(obj: dict) -> None:
    """Write exactly one sentinel-prefixed response line to stdout."""
    sys.stdout.write(SENTINEL + json.dumps(obj) + "\n")
    sys.stdout.flush()


_scanner = None
_language = "en"
_threshold = 0.5


def _get_scanner():
    """Build LLM Guard's Anonymize scanner once (loads Presidio + the DeBERTa NER
    model — the slow part, ~20s cold; kept warm for the process lifetime)."""
    global _scanner, _language, _threshold
    if _scanner is not None:
        return _scanner
    from llm_guard.input_scanners import Anonymize
    from llm_guard.vault import Vault

    # Optional env override of the entity set; default = LLM Guard's own default.
    entity_env = os.getenv("JARVIS_PII_ENTITIES", "").strip()
    kwargs = {}
    if entity_env:
        kwargs["entity_types"] = [e.strip() for e in entity_env.split(",") if e.strip()]
    _scanner = Anonymize(Vault(), **kwargs)
    _language = getattr(_scanner, "_language", "en") or "en"
    _threshold = float(getattr(_scanner, "_threshold", 0.5) or 0.5)
    return _scanner


def _scan(text: str) -> list[dict]:
    """Return de-duplicated entity findings (metadata only) for `text`."""
    scanner = _get_scanner()
    if not text:
        return []
    results = scanner._analyzer.analyze(
        text=text, language=_language, score_threshold=_threshold,
    )
    # Keep the highest-scoring hit per entity type; normalize LLM Guard's regex
    # "_RE" variants onto their canonical type so the audit isn't double-counted.
    best: dict[str, dict] = {}
    for r in results:
        etype = r.entity_type
        canonical = etype[:-3] if etype.endswith("_RE") else etype
        score = round(float(r.score), 3)
        cur = best.get(canonical)
        if cur is None or score > cur["score"]:
            best[canonical] = {
                "type": canonical, "score": score,
                "start": int(r.start), "end": int(r.end),
            }
    return sorted(best.values(), key=lambda f: f["score"], reverse=True)


def main() -> None:
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except Exception:
            _emit({"ok": False, "error": "bad json"})
            continue
        cmd = req.get("cmd", "")
        try:
            if cmd == "ping":
                _get_scanner()  # force warm
                _emit({"ok": True, "ready": True})
            elif cmd == "scan":
                findings = _scan(req.get("text", "") or "")
                _emit({"ok": True, "findings": findings, "n": len(findings)})
            elif cmd in ("close", "exit"):
                _emit({"ok": True, "bye": True})
                break
            else:
                _emit({"ok": False, "error": f"unknown cmd: {cmd}"})
        except Exception as e:
            sys.stderr.write("PII daemon error: " + traceback.format_exc())
            _emit({"ok": False, "error": str(e)})


if __name__ == "__main__":
    main()
