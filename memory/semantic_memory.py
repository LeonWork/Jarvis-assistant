"""
JARVIS SEMANTIC MEMORY  (Phase 1 — additive store only)

An embedding-backed associative memory that runs ALONGSIDE the existing SQLite
memory system (memory/memory.py). Nothing in here reads from or writes to
jarvis.db — it is purely additive. The two systems are independent:

  - memory/memory.py  → structured facts/preferences in jarvis.db (unchanged)
  - this module        → fuzzy, semantic recall over past conversation turns

Backed by Mem0 (mem0ai), configured to avoid any new paid dependency:
  - Fact extraction LLM : Claude Sonnet (ANTHROPIC_API_KEY), retried once
  - Embeddings          : fastembed BAAI/bge-small-en-v1.5 (local, 384-dim, no key)
  - Vector store        : Qdrant embedded on local disk (memory/qdrant_semantic/)
  - History DB          : memory/mem0_history.db

Phase 1 = WRITE path: remember_turn() is fire-and-forget on a single background
worker thread, so it never adds latency to the live voice / chat loop.

Phase 2 = READ path: recall_similar() runs a bounded semantic search against the
current turn and returns a small, capped block for injection into the volatile
(non-cached) suffix of the system prompt. It is gated by its OWN flag
(SEMANTIC_RECALL_ENABLED) so retrieval can be killed instantly without touching
the write path, and every injection is written to an audit log
(logs/semantic_recall.log) because this is the one place the memory system feeds
back into live conversation with no human in the loop.
"""

import os

# No phone-home for a personal assistant. Must be set before mem0 is imported.
os.environ.setdefault("MEM0_TELEMETRY", "False")

import logging
import queue
import re
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config.config import (
    ANTHROPIC_API_KEY,
    MODEL_SIMPLE,
    MEMORY_DIR,
    USER_NAME,
    LOGS_DIR,
    SEMANTIC_RECALL_ENABLED,
)

logger = logging.getLogger("jarvis.semantic_memory")

# Single logical operator — a stable id so all memories accrue to one profile.
USER_ID = (USER_NAME or "leon").strip().lower().replace(" ", "_") or "leon"

_QDRANT_PATH = str(MEMORY_DIR / "qdrant_semantic")
_HISTORY_DB = str(MEMORY_DIR / "mem0_history.db")
_COLLECTION = "jarvis_semantic"
_EMBED_MODEL = "BAAI/bge-small-en-v1.5"   # local ONNX via fastembed, 384-dim
_EMBED_DIMS = 384

# Hard off-switch without touching callers (default on).
ENABLED = os.getenv("JARVIS_SEMANTIC_MEMORY", "1").lower() not in ("0", "false", "no", "")

# Write-side salience filter (default on). Drops ephemeral telemetry turns before
# they ever reach Mem0's fact extractor. See the filter section below for why.
SALIENCE_FILTER_ENABLED = (
    os.getenv("JARVIS_MEM0_SALIENCE_FILTER", "1").lower() not in ("0", "false", "no", "")
)

_memory = None
_claude_memory = None
_memory_lock = threading.Lock()
_init_failed = False


def _build_config() -> dict:
    # Claude does the fact extraction, on the simple tier (MODEL_SIMPLE) with the
    # provider pinned to "anthropic". This used to default to OpenAI, which broke
    # silently after the backbone revert: it handed the (Claude) model name to the
    # OpenAI provider, so every write burned a failing OpenAI call before
    # recovering on the retry path below. Embeddings are local (fastembed), so
    # this is the last LLM call the module makes.
    llm_config = {
        "provider": "anthropic",
        "config": {
            "model": MODEL_SIMPLE,
            "temperature": 0.1,
            "max_tokens": 1024,
            "api_key": ANTHROPIC_API_KEY,
        },
    }
    return {
        "llm": llm_config,
        "embedder": {
            "provider": "fastembed",
            "config": {
                "model": _EMBED_MODEL,
                "embedding_dims": _EMBED_DIMS,
            },
        },
        "vector_store": {
            "provider": "qdrant",
            "config": {
                "collection_name": _COLLECTION,
                "path": _QDRANT_PATH,
                "embedding_model_dims": _EMBED_DIMS,
                "on_disk": True,
            },
        },
        "history_db_path": _HISTORY_DB,
    }


def _get_claude_memory():
    """Second Mem0 instance, built only after a write fails, so a transient
    Anthropic/store error gets exactly one retry on a fresh client. Same config
    as the primary — there is no longer a second provider to fall back to."""
    global _claude_memory
    if _claude_memory is not None:
        return _claude_memory
    with _memory_lock:
        if _claude_memory is None:
            from mem0 import Memory
            _claude_memory = Memory.from_config(_build_config())
            logger.warning("Semantic memory retrying this write on a fresh client")
    return _claude_memory


def get_memory():
    """Lazily construct the Mem0 instance. Returns None if disabled or if init
    fails (init is attempted once; failure disables the feature for the process
    rather than retrying on every turn)."""
    global _memory, _claude_memory, _init_failed
    if not ENABLED or _init_failed:
        return None
    if _memory is not None:
        return _memory
    with _memory_lock:
        if _memory is not None:
            return _memory
        try:
            from mem0 import Memory
            Path(MEMORY_DIR).mkdir(parents=True, exist_ok=True)
            _memory = Memory.from_config(_build_config())
            logger.info("Semantic memory ready (qdrant=%s)", _QDRANT_PATH)
        except Exception:
            logger.exception("Semantic memory init failed; retrying once")
            try:
                from mem0 import Memory
                _claude_memory = Memory.from_config(_build_config())
                _memory = _claude_memory
                logger.warning("Semantic memory initialized on the retry path")
            except Exception:
                logger.exception("Semantic memory fallback init failed — feature disabled")
                _init_failed = True
                _memory = None
    return _memory


# ── Background write worker ───────────────────────────────────
# One daemon thread drains a bounded queue so a slow / synchronous mem0.add()
# (LLM extraction ~1-2s + embedding) never blocks the conversation loop.

_WORKER_MAX_QUEUE = 200
_work_queue: "queue.Queue" = queue.Queue(maxsize=_WORKER_MAX_QUEUE)
_worker_started = False
_worker_lock = threading.Lock()


def _worker_loop():
    while True:
        messages, metadata = _work_queue.get()
        try:
            mem = get_memory()
            if mem is not None:
                mem.add(messages, user_id=USER_ID, metadata=metadata or {})
        except Exception:
            logger.exception("Semantic memory add() failed; retrying once")
            try:
                fallback = _get_claude_memory()
                fallback.add(messages, user_id=USER_ID, metadata=metadata or {})
            except Exception:
                logger.exception("Semantic memory retry add() failed")
        finally:
            _work_queue.task_done()


def _ensure_worker():
    global _worker_started
    if _worker_started:
        return
    with _worker_lock:
        if _worker_started:
            return
        threading.Thread(target=_worker_loop, name="semantic-memory", daemon=True).start()
        _worker_started = True


def is_ready() -> bool:
    """True if the Mem0 instance is already built. Does NOT trigger init — used
    by the live read path to decide whether it can search without blocking."""
    return _memory is not None


_warming = False


def warm_async() -> None:
    """Kick off model + store init on a background thread so the first live
    recall never blocks the conversation loop on a cold fastembed model load."""
    global _warming
    if _memory is not None or _init_failed or _warming:
        return
    _warming = True

    def _run():
        global _warming
        try:
            get_memory()
        finally:
            _warming = False

    threading.Thread(target=_run, name="semantic-warm", daemon=True).start()


# ── Write-side salience filter ────────────────────────────────
# Mem0 has exactly ONE write path (remember_turn), fed by EVERY assistant reply
# via ConversationManager.add_assistant_message(). Many replies are pure
# ephemeral telemetry — point-in-time system stats, foreground-app switches,
# weather snapshots, repeated action confirmations — and Mem0's LLM extractor
# happily promotes them to "durable facts" (verified: CPU/RAM readings, "switched
# active window to VS Code", weather snapshots, and a 10-entry coding-layout dupe
# cluster all landed in the store this way). That pollutes recall.
#
# This gate drops those turns BEFORE extraction. It is deliberately a small,
# AUDITABLE list of concrete observed patterns matched against the turn text —
# NOT a smart classifier. To add or remove a blocked category, edit this one
# dict. It errs conservative: it only lists shapes with no durable value, so a
# rare false drop costs at most one recurring fact (which will recur), never an
# identity/preference fact. Kill-switch: JARVIS_MEM0_SALIENCE_FILTER=0.
_EPHEMERAL_PATTERNS: dict[str, re.Pattern] = {
    # point-in-time hardware telemetry: "CPU at 33.0%", "RAM at 79.6% used", "Battery at 73%"
    "system_stats": re.compile(r"\b(cpu|ram|memory|disk|battery)\b[^.]{0,40}\d+(\.\d+)?\s*%", re.I),
    # foreground / active-window churn: "switched active window to VS Code", "Roblox in the foreground"
    "app_focus": re.compile(r"\b(active window|in the foreground|had .*in the foreground|switched .*window|auto clicker)\b", re.I),
    # weather snapshots: "18°C (feels like 15°C), clear skies, wind 12 km/h"
    "weather": re.compile(r"(\d+\s*°[cf]\b|feels like\s*-?\d|wind \d+\s*km/h|clear skies|partly cloudy|overcast)", re.I),
    # transient dev/system-state readouts: "38 tests passing", "folder structure includes ...", "live-debugging WebSocket"
    "dev_state": re.compile(r"\b(\d+ tests? passing|folder structure|live[ -]debugging)\b", re.I),
    # layout APPLY confirmations — the SAVE is a durable config fact and is NOT
    # matched here; the repeated apply confirmation is the noise (drove the dupe cluster).
    "layout_apply": re.compile(r"\b(applied layout|restored \d+ of \d+ windows)\b", re.I),
}


def _ephemeral_category(user_text: str, assistant_text: str) -> str | None:
    """Return the name of the first ephemeral category the turn matches, else
    None. Matched against the combined user+assistant turn text."""
    blob = f"{user_text}\n{assistant_text}"
    for tag, rx in _EPHEMERAL_PATTERNS.items():
        if rx.search(blob):
            return tag
    return None


def remember_turn(user_text: str, assistant_text: str, session_id: str = None) -> None:
    """Fire-and-forget: enqueue one completed conversation turn for background
    fact extraction + storage. Never blocks and never raises into the caller."""
    if not ENABLED:
        return
    user_text = (user_text or "").strip()
    assistant_text = (assistant_text or "").strip()
    if not user_text and not assistant_text:
        return
    # Write-side salience gate: drop known-ephemeral telemetry before it reaches
    # the extractor. Logged (not silent) so drops are auditable.
    if SALIENCE_FILTER_ENABLED:
        category = _ephemeral_category(user_text, assistant_text)
        if category:
            logger.info(
                "Salience filter dropped an ephemeral turn [%s]: %r",
                category, assistant_text[:100] or user_text[:100],
            )
            return
    messages = []
    if user_text:
        messages.append({"role": "user", "content": user_text})
    if assistant_text:
        messages.append({"role": "assistant", "content": assistant_text})
    metadata = {"session_id": session_id} if session_id else {}
    try:
        _ensure_worker()
        _work_queue.put_nowait((messages, metadata))
    except queue.Full:
        logger.warning("Semantic memory queue full — dropping a turn")
    except Exception:
        logger.exception("Semantic memory enqueue failed")


def search(query: str, limit: int = 5, user_id: str = None) -> list:
    """Synchronous semantic search. Used for verification / future Phase-2 —
    NOT wired into any live flow yet. Returns a list of memory dicts."""
    mem = get_memory()
    if mem is None:
        return []
    try:
        res = mem.search(query, filters={"user_id": user_id or USER_ID}, limit=limit)
        if isinstance(res, dict):
            return res.get("results", [])
        return res or []
    except Exception:
        logger.exception("Semantic memory search failed")
        return []


def flush(timeout: float = None) -> None:
    """Block until the write queue is drained. For tests only — the live app
    never calls this."""
    _work_queue.join()


# ── Phase 2: live recall (READ path) ──────────────────────────
# recall_similar() is called synchronously while the system prompt is being
# assembled, so it is bounded on every axis and can never block on a cold model.

RECALL_ENABLED = SEMANTIC_RECALL_ENABLED
RECALL_TOP_K = 3            # hard cap on memories injected per turn
RECALL_MAX_CHARS = 600      # hard cap on injected text (~150 tokens)
_RECALL_MIN_QUERY_LEN = 4   # ignore trivially short queries ("hi", "ok")

# Gating — tuned empirically against bge-small-en-v1.5 (see below). Absolute
# cosine scores from this embedder are NOT separable on their own: unrelated
# queries score 0.44-0.58 while genuinely related ones score 0.40-0.73 — they
# overlap. The discriminating signal is the MARGIN between the top hit and the
# 2nd: a real match is sharply peaked (top-2nd gap >= 0.14 measured), whereas an
# irrelevant query returns a flat cluster (gap <= 0.04). So we gate on a loose
# absolute floor AND a minimum margin. Measured on a 10-fact store: this yields
# 10/10 related recalls with 0/8 false positives.
RECALL_MIN_SCORE = 0.40         # loose absolute floor — rejects pure noise
RECALL_MARGIN_MIN = 0.10        # top must beat the 2nd hit by this (peakedness)
RECALL_CLUSTER_DELTA = 0.08     # extra hits injected only if within this of top
RECALL_SINGLE_HIT_FLOOR = 0.60  # stricter floor when the store has <2 candidates
                                # (no 2nd hit to form a margin against)


def _make_recall_logger() -> logging.Logger:
    """Dedicated audit logger → logs/semantic_recall.log. Every turn that reaches
    the recall path is recorded (hit OR miss), because this is the only part of
    the memory system that feeds live conversation with no human review."""
    lg = logging.getLogger("jarvis.semantic_recall")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        try:
            Path(LOGS_DIR).mkdir(parents=True, exist_ok=True)
            h = RotatingFileHandler(
                Path(LOGS_DIR) / "semantic_recall.log",
                maxBytes=1_000_000, backupCount=3, encoding="utf-8",
            )
            h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            lg.addHandler(h)
        except Exception:
            logger.exception("Could not attach semantic_recall file handler")
    return lg


_recall_logger = _make_recall_logger()


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def recall_similar(
    query: str,
    top_k: int = RECALL_TOP_K,
    min_score: float = RECALL_MIN_SCORE,
    max_chars: int = RECALL_MAX_CHARS,
):
    """Semantic recall for the volatile system-prompt suffix.

    Returns (block, injected) where `block` is either '' or a ready-to-append
    '## RELEVANT MEMORIES' section, and `injected` is the list of chosen
    (score, memory) tuples. Gated by a loose absolute floor plus a top-vs-2nd
    margin test (the actual false-positive guard — see the constants above), then
    bounded by top_k and max_chars. Never blocks on a cold model (warms in the
    background and skips the turn) and never raises into the caller. Every call
    is written to the audit log.
    """
    if not RECALL_ENABLED or not ENABLED:
        return "", []
    query = (query or "").strip()
    if len(query) < _RECALL_MIN_QUERY_LEN:
        return "", []

    # Never block the live loop on a cold fastembed model — warm and skip.
    if not is_ready():
        warm_async()
        _recall_logger.info("SKIP (warming) q=%r", query[:120])
        return "", []

    # Pull a few extra candidates so the margin/cluster logic has context.
    hits = search(query, limit=max(top_k * 2, top_k))
    scored = [
        (float(h.get("score", 0) or 0), (h.get("memory") or "").strip())
        for h in hits
        if (h.get("memory") or "").strip()
    ]
    scored.sort(key=lambda x: x[0], reverse=True)

    kept, used = [], 0
    if scored:
        top_score = scored[0][0]
        second_score = scored[1][0] if len(scored) > 1 else 0.0
        margin = top_score - second_score

        # Decide whether the TOP hit is a confident, peaked match.
        if len(scored) < 2:
            # No competitor to form a margin — demand a strong absolute score.
            accept_top = top_score >= RECALL_SINGLE_HIT_FLOOR
        else:
            accept_top = top_score >= min_score and margin >= RECALL_MARGIN_MIN

        if accept_top:
            for i, (score, mem) in enumerate(scored):
                if score < min_score:
                    break
                # Beyond the top hit, only include memories that cluster tightly
                # with it — the 2nd hit is usually noise at this embedder's scale.
                if i > 0 and (top_score - score) > RECALL_CLUSTER_DELTA:
                    break
                line = f"- {mem}"
                if used + len(line) + 1 > max_chars and kept:
                    break
                kept.append((score, mem))
                used += len(line) + 1
                if len(kept) >= top_k:
                    break

    # Audit trail — log hits AND misses (misses record the best rejected score
    # and the margin so threshold tuning has real numbers to look at).
    if kept:
        summary = " | ".join(f"[{s:.3f}] {m}" for s, m in kept)
        _recall_logger.info(
            "INJECT n=%d ~%dtok q=%r :: %s",
            len(kept), _approx_tokens("\n".join(m for _, m in kept)), query[:120], summary,
        )
    else:
        best = scored[0][0] if scored else 0.0
        second = scored[1][0] if len(scored) > 1 else 0.0
        _recall_logger.info(
            "NONE (best=%.3f margin=%.3f) q=%r", best, best - second, query[:120]
        )
        return "", []

    lines = [
        "\n\n## RELEVANT MEMORIES (from past conversations — use silently if "
        "helpful, never announce that you're recalling)"
    ]
    lines.extend(f"- {m}" for _, m in kept)
    return "\n".join(lines), kept
