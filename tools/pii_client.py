"""
JARVIS PII CLIENT  (runs in the MAIN venv)

Parent-side driver for the isolated LLM Guard PII daemon
(tools/llmguard_pii_daemon.py in .venv-llmguard-pii). LLM Guard's Anonymize
scanner pins python<3.13 and pulls Presidio + spaCy + a DeBERTa transformer, so
it is NEVER imported here — it lives in its own py3.12 virtualenv and is driven
as a long-lived warm subprocess over a single-line JSON protocol, the same
isolation pattern as tools/browser_agent.py ↔ tools/browser_use_daemon.py.

Why a long-lived daemon (not one-shot like GPT-Researcher): the NER model takes
~20s to load and each scan runs a transformer (~300ms warm). We load once and
keep it warm.

Why ASYNC dispatch: a ~300ms subprocess round-trip must never sit on the live
voice loop. PII scanning is WARN mode — detection/logging only, nothing inline
depends on the result — so scans are enqueued on a bounded background worker and
recorded to the security_events audit table off the live path. The voice loop
pays effectively zero (the enqueue is a non-blocking put). This mirrors how the
semantic-memory write path is fire-and-forget.
"""

import json
import logging
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from config.config import GUARDRAILS_PII_ENABLED, GUARDRAILS_MODE

_ROOT = Path(__file__).resolve().parent.parent
_VENV_PYTHON = _ROOT / ".venv-llmguard-pii" / "bin" / "python"
_DAEMON = _ROOT / "tools" / "llmguard_pii_daemon.py"
_SENTINEL = "\x01JARVIS_RPC\x01"
_SCANNER_NAME = "pii"

_logger = logging.getLogger("jarvis.guardrails")  # handlers attached by core.guardrails

_QUEUE_MAX = 200
_SCAN_TIMEOUT = 30.0     # per-scan RPC ceiling (warm scans are ~0.3s)
_WARM_TIMEOUT = 90.0     # first ping loads the NER model (~20s cold)


def is_available() -> bool:
    return GUARDRAILS_PII_ENABLED and _VENV_PYTHON.exists() and _DAEMON.exists()


class _PiiDaemon:
    """Warm subprocess facade + background worker. Single-consumer (the worker
    thread), so RPCs are naturally serialized."""

    def __init__(self):
        self._proc: subprocess.Popen | None = None
        self._resp_q: "queue.Queue[dict]" = queue.Queue()
        self._reader: threading.Thread | None = None
        self._work_q: "queue.Queue[dict]" = queue.Queue(maxsize=_QUEUE_MAX)
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()

    # ── subprocess plumbing ──────────────────────────────────────
    def _spawn(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        env = dict(os.environ)
        env.setdefault("ANONYMIZED_TELEMETRY", "false")
        env.setdefault("TOKENIZERS_PARALLELISM", "false")
        try:
            self._proc = subprocess.Popen(
                [str(_VENV_PYTHON), str(_DAEMON)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env,
            )
        except Exception as e:
            _logger.warning("PII daemon spawn failed: %s", e)
            self._proc = None
            return False
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name="pii_reader")
        self._reader.start()
        return True

    def _read_loop(self):
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            idx = line.find(_SENTINEL)
            if idx == -1:
                continue  # stray stdout — ignore
            payload = line[idx + len(_SENTINEL):].strip()
            try:
                self._resp_q.put(json.loads(payload))
            except Exception:
                pass

    def _rpc(self, obj: dict, timeout: float) -> dict:
        if not self._spawn():
            return {"ok": False, "error": "spawn failed"}
        while not self._resp_q.empty():
            try:
                self._resp_q.get_nowait()
            except queue.Empty:
                break
        try:
            self._proc.stdin.write(json.dumps(obj) + "\n")
            self._proc.stdin.flush()
        except Exception as e:
            self._proc = None  # force respawn next time
            return {"ok": False, "error": f"write failed: {e}"}
        try:
            return self._resp_q.get(timeout=timeout)
        except queue.Empty:
            return {"ok": False, "error": "timeout"}

    # ── background worker ────────────────────────────────────────
    def _ensure_worker(self):
        if self._worker is not None and self._worker.is_alive():
            return
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._worker_loop, daemon=True,
                                            name="pii_worker")
            self._worker.start()

    def _worker_loop(self):
        # Warm once up front so the first real scan isn't the one that eats the
        # ~20s model load (still off the live loop either way).
        self._rpc({"cmd": "ping"}, timeout=_WARM_TIMEOUT)
        while True:
            item = self._work_q.get()
            try:
                self._process(item)
            except Exception as e:
                _logger.warning("PII worker error: %s", e)
            finally:
                self._work_q.task_done()

    def _process(self, item: dict):
        t0 = time.perf_counter()
        resp = self._rpc({"cmd": "scan", "text": item["text"]}, timeout=_SCAN_TIMEOUT)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if not resp.get("ok"):
            _logger.warning("PII scan failed [%s/%s]: %s",
                            item["direction"], item["source"], resp.get("error"))
            return
        findings = resp.get("findings") or []
        flagged = bool(findings)
        verdict = "flag" if flagged else "pass"
        text = item["text"] or ""
        import hashlib
        content_sha = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest() if text else ""
        try:
            from tools import security_events
            security_events.record(
                direction=item["direction"], source=item["source"],
                scanner=_SCANNER_NAME, verdict=verdict, mode=GUARDRAILS_MODE,
                finding_count=len(findings), findings=findings,
                content_len=len(text), content_sha256=content_sha,
                session_id=item.get("session_id", ""), latency_ms=latency_ms,
            )
        except Exception as e:
            _logger.warning("security_events.record (pii) failed: %s", e)
        if flagged:
            types = sorted({f["type"] for f in findings})
            _logger.warning(
                "FLAG [%s/%s] scanner=pii mode=%s n=%d types=%s len=%d %.0fms sha=%s",
                item["direction"], item["source"], GUARDRAILS_MODE, len(findings),
                types, len(text), latency_ms, content_sha[:12],
            )
        else:
            _logger.info("pass [%s/%s] scanner=pii len=%d %.0fms",
                         item["direction"], item["source"], len(text), latency_ms)

    def enqueue(self, text: str, direction: str, source: str, session_id: str = ""):
        if not (text or "").strip():
            return
        self._ensure_worker()
        try:
            self._work_q.put_nowait({
                "text": text, "direction": direction, "source": source,
                "session_id": session_id,
            })
        except queue.Full:
            _logger.warning("PII work queue full — dropping scan [%s/%s]",
                            direction, source)

    def warm(self):
        """Kick off the daemon + model load on the worker thread (non-blocking)."""
        self._ensure_worker()


# Module-level singleton.
_daemon: _PiiDaemon | None = None


def _get() -> _PiiDaemon | None:
    global _daemon
    if not is_available():
        return None
    if _daemon is None:
        _daemon = _PiiDaemon()
    return _daemon


def scan_async(text: str, *, direction: str, source: str, session_id: str = "") -> None:
    """Fire-and-forget: enqueue `text` for isolated PII scanning + audit. Fully
    guarded and non-blocking — the live loop pays only a queue put. No-op if the
    PII scanner is disabled or its venv/daemon is missing."""
    try:
        d = _get()
        if d is not None:
            d.enqueue(text, direction, source, session_id)
    except Exception:
        pass


def warm_async() -> None:
    """Best-effort: start the daemon warming so the first real scan is fast."""
    try:
        d = _get()
        if d is not None:
            d.warm()
    except Exception:
        pass
