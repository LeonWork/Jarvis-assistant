"""
JARVIS GUARDRAILS ENGINE  (security scanning layer)

A detection-and-logging security wrapper that scans content flowing through
Jarvis for leaked credentials. This session ships the SECRETS scanner only, in
WARN mode: it logs and records every scan but NEVER blocks, redacts, or alters
content. Blocking is a deliberate follow-up once real WARN-mode traffic confirms
a low false-positive rate.

Why not the full "LLM Guard" package
-------------------------------------
llm-guard 0.3.16 declares `requires_python <3.13`; this machine only has Python
3.13 (no ≤3.12 interpreter, no uv/pyenv), and its PII path (Presidio → spaCy →
blis) fails to build on arm64 3.13. So rather than stand up a new interpreter for
the whole package, we use LLM Guard's EXACT secrets engine — `detect-secrets`
(bc-detect-secrets) — directly in-process, which is pure-Python and 3.13-clean.
The PII/Anonymize (Presidio) scanner is deferred to an isolated py3.12 daemon in
a follow-up. See config.GUARDRAILS_* and tools/security_events.py.

What the SecretScanner does
---------------------------
1. detect-secrets under its full default settings (plugins + filters), with the
   two pure-ENTROPY detectors dropped in post-processing. The entropy detectors
   fire on random-looking sub-fragments of normal code/URLs and are the dominant
   false-positive source; the ~20 NAMED credential detectors (AWS, GitHub, Slack,
   Stripe, Azure, Twilio, JWT, "secret keyword", …) carry almost all the signal.
2. A small, HIGH-PRECISION custom-regex layer for gaps detect-secrets' per-line
   scanner misses — private-key blocks, basic-auth URLs, and modern `sk-`/`sk-ant-`
   API keys (the exact key formats THIS app uses). This mirrors how LLM Guard
   layers its own patterns on top of detect-secrets.

Privacy: only METADATA is ever persisted (detector name, line, and a NON-reversible
sha256 fingerprint of the matched token). The raw secret and the raw content are
never stored — see tools/security_events.py.
"""

import hashlib
import logging
import re
import time
from logging.handlers import RotatingFileHandler

from config.config import GUARDRAILS_ENABLED, GUARDRAILS_MODE, LOGS_DIR

SCANNER_SECRETS = "secrets"

# Cap scanned content so a huge self-coder file write can't blow the latency
# budget. detect-secrets is per-line and cheap, but bound the worst case anyway.
MAX_SCAN_CHARS = 60_000

# Pure-entropy detector names to drop (dominant false-positive source).
_ENTROPY_TYPES = {"Base64 High Entropy String", "Hex High Entropy String"}

# High-precision custom patterns for the gaps detect-secrets' scan_line misses.
# Each is deliberately specific to keep the false-positive rate at zero.
_CUSTOM_PATTERNS = [
    ("Private Key Block",
     re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----")),
    ("Basic Auth URL",
     re.compile(r"[a-zA-Z][\w+.\-]*://[^/\s:@]+:[^/\s:@]{3,}@")),
    ("OpenAI/Anthropic Key",
     re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9][A-Za-z0-9_\-]{18,}\b")),
    ("Google API Key",
     re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}")),
    ("Slack Webhook",
     re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]{20,}")),
    ("AWS Secret Access Key (assigned)",
     re.compile(r"(?i)aws.{0,20}?(?:secret|access).{0,20}?['\"][A-Za-z0-9/+=]{40}['\"]")),
]


def _make_logger() -> logging.Logger:
    """Dedicated rotating audit log — human-tailable companion to the SQLite
    table. Every scan is one line; flags are WARNING, passes are INFO."""
    log = logging.getLogger("jarvis.guardrails")
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    log.propagate = False
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(
            LOGS_DIR / "guardrails.log", maxBytes=1_000_000, backupCount=3,
        )
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
    except Exception:
        log.addHandler(logging.NullHandler())
    return log


_logger = _make_logger()


def _fingerprint(value: str) -> str:
    """Non-reversible short fingerprint of a matched secret — lets us correlate
    repeat leaks of the SAME credential without ever storing it."""
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:12]


class SecretScanner:
    """LLM Guard-derived secrets detection: detect-secrets (named detectors) +
    a high-precision custom-regex layer. Returns findings as metadata only."""

    name = SCANNER_SECRETS

    def scan(self, content: str) -> list[dict]:
        findings: list[dict] = []
        if not content:
            return findings
        content = content[:MAX_SCAN_CHARS]

        # 1) detect-secrets, entropy types dropped.
        try:
            from detect_secrets.core import scan as ds_scan
            from detect_secrets.settings import default_settings
            with default_settings():
                for lineno, line in enumerate(content.splitlines() or [content]):
                    for s in ds_scan.scan_line(line):
                        if s.type in _ENTROPY_TYPES:
                            continue
                        findings.append({
                            "type": s.type,
                            "line": lineno,
                            "fingerprint": _fingerprint(getattr(s, "secret_value", "") or ""),
                            "engine": "detect-secrets",
                        })
        except Exception as e:  # engine failure must never break the caller
            _logger.warning("detect-secrets scan error: %s", e)

        # 2) High-precision custom regexes for the known gaps.
        for lineno, line in enumerate(content.splitlines() or [content]):
            for label, pat in _CUSTOM_PATTERNS:
                for m in pat.finditer(line):
                    findings.append({
                        "type": label,
                        "line": lineno,
                        "fingerprint": _fingerprint(m.group(0)),
                        "engine": "custom-regex",
                    })
        return findings


class GuardResult:
    __slots__ = ("flagged", "findings", "verdict", "latency_ms", "scanner")

    def __init__(self, flagged, findings, verdict, latency_ms, scanner):
        self.flagged = flagged
        self.findings = findings
        self.verdict = verdict
        self.latency_ms = latency_ms
        self.scanner = scanner


class GuardrailsEngine:
    """Runs the configured scanners over content, records the result to the
    security_events audit table, and logs it. WARN mode only: it returns a
    result but NEVER changes the content or raises to the caller."""

    def __init__(self):
        self._secrets = SecretScanner()

    def scan(self, content: str, *, direction: str, source: str,
             session_id: str = "") -> GuardResult | None:
        if not GUARDRAILS_ENABLED:
            return None
        t0 = time.perf_counter()
        try:
            findings = self._secrets.scan(content or "")
        except Exception as e:
            _logger.warning("guardrails scan error [%s/%s]: %s", direction, source, e)
            findings = []
        latency_ms = (time.perf_counter() - t0) * 1000.0

        flagged = bool(findings)
        verdict = "flag" if flagged else "pass"
        content_len = len(content or "")
        content_sha = hashlib.sha256((content or "").encode("utf-8", "replace")).hexdigest() \
            if content else ""

        # Persist metadata (never the raw secret / raw content).
        try:
            from tools import security_events
            security_events.record(
                direction=direction, source=source, scanner=self._secrets.name,
                verdict=verdict, mode=GUARDRAILS_MODE,
                finding_count=len(findings), findings=findings,
                content_len=content_len, content_sha256=content_sha,
                session_id=session_id, latency_ms=latency_ms,
            )
        except Exception as e:
            _logger.warning("security_events.record failed: %s", e)

        # Human-tailable log line.
        if flagged:
            types = sorted({f["type"] for f in findings})
            _logger.warning(
                "FLAG [%s/%s] scanner=secrets mode=%s n=%d types=%s len=%d %.2fms sha=%s",
                direction, source, GUARDRAILS_MODE, len(findings), types,
                content_len, latency_ms, content_sha[:12],
            )
        else:
            _logger.info(
                "pass [%s/%s] scanner=secrets len=%d %.2fms",
                direction, source, content_len, latency_ms,
            )

        # Also dispatch the isolated PII/Anonymize scan (async, off the live
        # loop). Records to the SAME security_events table with scanner='pii'.
        self._dispatch_pii(content or "", direction, source, session_id)

        return GuardResult(flagged, findings, verdict, latency_ms, self._secrets.name)

    @staticmethod
    def _dispatch_pii(content: str, direction: str, source: str, session_id: str) -> None:
        """Fire-and-forget hand-off to the isolated py3.12 LLM Guard PII daemon.
        Fully guarded and non-blocking — never touches the live loop's latency."""
        try:
            from tools import pii_client
            pii_client.scan_async(
                content, direction=direction, source=source, session_id=session_id,
            )
        except Exception:
            pass


# Lazy singleton — one engine per process.
_engine: GuardrailsEngine | None = None


def get_engine() -> GuardrailsEngine:
    global _engine
    if _engine is None:
        _engine = GuardrailsEngine()
    return _engine


def guard_scan(content: str, *, direction: str, source: str,
               session_id: str = "") -> GuardResult | None:
    """Fire-and-forget entry point for interception sites. Fully guarded: any
    failure is swallowed so a scan can NEVER break the flow it audits. In WARN
    mode this only logs/records — it does not change `content`."""
    try:
        return get_engine().scan(
            content, direction=direction, source=source, session_id=session_id,
        )
    except Exception:
        return None
