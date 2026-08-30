# ============================================================
# JARVIS CONFIGURATION
# The only file you need to change when switching devices
# ============================================================

import os
from pathlib import Path

# ── Brain Location ───────────────────────────────────────────
# Change this when migrating to PC: "mac" | "windows" | "server"
JARVIS_BRAIN = "mac"

# ── Base Paths ───────────────────────────────────────────────
BASE_DIR = Path(__file__).parent.parent
MEMORY_DIR = BASE_DIR / "memory"
LOGS_DIR = BASE_DIR / "logs"
DB_PATH = MEMORY_DIR / "jarvis.db"

# ── Local model cache ────────────────────────────────────────
# fastembed defaults to a $TMPDIR path that macOS periodically purges, which
# silently re-downloads the ~64MB bge-small ONNX model on the next cold start.
# One cache serves BOTH consumers (semantic recall + the intent router's
# HybridRouter), so pin it somewhere stable — and outside the repo, which is
# iCloud-synced and has no business holding a binary model. Must be set before
# fastembed is first constructed; importing this module is what guarantees that.
FASTEMBED_CACHE_DIR = Path.home() / "Library" / "Caches" / "jarvis" / "fastembed"
FASTEMBED_CACHE_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("FASTEMBED_CACHE_PATH", str(FASTEMBED_CACHE_DIR))

# ── Brain providers ──────────────────────────────────────────
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

# Anthropic Claude is the Jarvis backbone. One global provider switch keeps
# conversation, background agents, vision, research, and automation on the same
# brain so they cannot silently drift onto different defaults. (GPT-first was
# reverted in Session A; OpenAI remains only in the isolated research/browser
# micro-sessions and can still be selected per-caller via JARVIS_LLM_PROVIDER.)
LLM_PROVIDER = os.getenv("JARVIS_LLM_PROVIDER", "anthropic").strip().lower()
BRAIN_PROVIDER = os.getenv("JARVIS_BRAIN_PROVIDER", LLM_PROVIDER).strip().lower()

def _model_tier(env_var: str, default: str) -> str:
    """Read a model-tier env var, stripping a vestigial ``provider:`` prefix.

    The GPT-first era used ``provider:model`` in .env for the multi-provider
    gateway. The Session A revert made Claude the sole backbone and changed these
    defaults to bare ids, but the live .env still carries ``anthropic:`` prefixes
    (e.g. ``JARVIS_MODEL_SIMPLE=anthropic:claude-sonnet-5``). Nothing parsed them,
    so they reached the Anthropic client raw and 404'd every call
    (``model: anthropic:claude-sonnet-5``). Normalising here — the single place
    every tier is read — is durable against the recurring "".env overrides win""
    trap: a re-added prefix stays handled. gpt-researcher keeps its own separate
    ``provider:model`` constants and is unaffected.

    A bare id passes through unchanged. A non-anthropic prefix is stripped but
    warned, since the Claude backbone cannot serve it (it will then fail loudly
    as an unknown model id rather than silently on the prefix).
    """
    raw = os.getenv(env_var, default).strip()
    if ":" not in raw:
        return raw
    provider, _, name = raw.partition(":")
    if provider.strip().lower() != "anthropic":
        import sys
        print(
            f"[config] WARNING: {env_var}={raw!r} has a non-anthropic provider "
            f"prefix; the Claude backbone cannot serve it.",
            file=sys.stderr,
        )
    return name.strip()


# Model tier routing. MODEL_* are the live Claude tiers: complex/build → Opus,
# simple → Sonnet, fast → Haiku.
MODEL_COMPLEX = _model_tier("JARVIS_MODEL_COMPLEX", "claude-opus-4-8")
# Default tracks the live .env production value (JARVIS_MODEL_SIMPLE=…sonnet-5),
# so an absent .env no longer silently downgrades the simple tier to Sonnet 4.6.
MODEL_SIMPLE = _model_tier("JARVIS_MODEL_SIMPLE", "claude-sonnet-5")
MODEL_FAST = _model_tier("JARVIS_MODEL_FAST", "claude-haiku-4-5-20251001")

# The complex/simple/fast Claude tiers ARE MODEL_COMPLEX / MODEL_SIMPLE /
# MODEL_FAST now that Claude is both primary and fallback — callers use those
# directly as the Claude fallback. There are deliberately no separate
# CLAUDE_MODEL_* constants: a sibling that read JARVIS_CLAUDE_MODEL_* while
# MODEL_* read JARVIS_MODEL_* invited silent drift (the exact bug the simple
# tier hit — guarded by test_config_model_tier.py's per-tier drift tests).

BRAIN_MODEL_COMPLEX = _model_tier("JARVIS_BRAIN_MODEL_COMPLEX", MODEL_COMPLEX)
BRAIN_MODEL_SIMPLE = _model_tier("JARVIS_BRAIN_MODEL_SIMPLE", MODEL_SIMPLE)

# ── Local model backend (Ollama) ─────────────────────────────
# An opt-in zero-cost substitute for the FAST tier only, served by a local
# Ollama daemon over its OpenAI-compatible endpoint. The fast tier is the two
# short JSON-out classifier calls (intent_classifier, commitment_tracker) —
# no tools, no streaming — which is why it is the one tier a 12B local model
# can stand in for. The complex/simple tiers are untouched and always Claude.
#
# NOTE: deliberately NOT named *_MODEL_FAST. test_config_model_tier.py asserts
# every constant ending in MODEL_FAST holds the same value, to catch the drift
# bug the simple tier once hit; a local sibling there would trip that guard.
MODEL_LOCAL = os.getenv("JARVIS_MODEL_LOCAL", "gemma4:12b").strip()
LOCAL_MODEL_BASE_URL = os.getenv(
    "JARVIS_LOCAL_MODEL_BASE_URL", "http://localhost:11434/v1"
).strip().rstrip("/")
# Default OFF: unset means every tier behaves exactly as it did before.
USE_LOCAL_FAST_TIER = os.getenv(
    "JARVIS_USE_LOCAL_FAST_TIER", "0"
).strip().lower() in ("1", "true", "yes", "on")

# Suppress reasoning on the local fast tier. Both local models measured here
# (gemma4:12b, qwen3.5:9b) are REASONING models: on Ollama's OpenAI-compatible
# endpoint their thinking tokens count against max_tokens but never appear in
# `content`, so the fast tier's 100-token cap returned an EMPTY string with
# finish_reason=length — and the callers' validation turned that into a silent
# safe-fallback rather than an error. Measured on gemma4:12b against the real
# classifier prompt (6 cases):
#     default (thinking on),  cap 100   → 0/6, empty content
#     thinking on,  cap 512/1024        → 4/4 correct but 15–27s (blows the
#                                         callers' 15s/8s timeouts)
#     reasoning_effort=none, cap 100    → 6/6 correct, 6.4–7.3s, ~21 tokens used
# So the fix is suppressing the reasoning, NOT raising the cap. Ollama honors
# `reasoning_effort` on /v1 but IGNORES the native `think` flag there (measured:
# think=false still burned 31 completion tokens to say "OK"; reasoning_effort
# =none burned 2). Set to "" to omit the field for a backend that rejects it.
LOCAL_REASONING_EFFORT = os.getenv("JARVIS_LOCAL_REASONING_EFFORT", "none").strip()

# ── Local CONVERSATIONAL tier ────────────────────────────────
# Deliberately a SEPARATE tier from the fast one, with its own switch, model,
# and timeout. Not a widened fast tier: the two have opposite tool policies and
# an order-of-magnitude difference in generation length, so sharing constants
# would put the fast tier's verified behaviour at risk.
#
#   fast tier  : ~100 tokens of JSON, tools EXCLUDED, 8-15s caller timeouts
#   convo tier : up to 1024 tokens of prose, tools REQUIRED, ~105s generations
#
# Tools are REQUIRED here, which is the inverted policy. Measured on gemma4:12b
# with the live system prompt: asked "What's the NVDA stock price?" with NO
# tools it fabricated a confident answer ("trading at $136.45"); given the real
# SEARCH_TOOL it called search_web 3/3 for NVDA and 3/3 for live weather, while
# still answering "capital of France" directly 3/3. A conversational local tier
# without the search tool is a hallucination generator.
USE_LOCAL_CONVO_TIER = os.getenv(
    "JARVIS_USE_LOCAL_CONVO_TIER", "0"
).strip().lower() in ("1", "true", "yes", "on")

# Separate from MODEL_LOCAL so the chat model can be changed without touching
# the classify tier that was verified against it.
MODEL_LOCAL_CONVO = os.getenv("JARVIS_MODEL_LOCAL_CONVO", MODEL_LOCAL).strip()

# Measured ~9-10 tok/s, so the live max_tokens=1024 is ~105s of generation —
# well past _DEFAULT_TIMEOUT (60s), which would abort every long reply.
LOCAL_CONVO_TIMEOUT = float(os.getenv("JARVIS_LOCAL_CONVO_TIMEOUT", "300"))

# ── Web search backend ───────────────────────────────────────
# Which service tools/research.py uses to actually reach the web.
#
#   "ddgs"   — DuckDuckGo via the `ddgs` package. No API key, no account, no
#              billing relationship: the only backend that works at $0 Anthropic
#              credits, which is the whole point. Returns title/snippet/url,
#              which is all the local convo tier needs — it does its own
#              summarizing (verified: the grounding line in _to_openai_messages
#              makes it answer strictly from tool results).
#   "claude" — the previous behaviour: Anthropic's server-side web_search tool
#              at MODEL_SIMPLE, then a from-training-data Claude fallback.
#              Kept as the kill-switch, not as a fallback from "ddgs" — falling
#              back would mean answering live-data questions from stale training
#              data, which is the fabrication mode this whole path exists to
#              prevent. A ddgs failure returns an honest "unavailable" instead.
#
# Measured on this Mac, 5 live queries: 1.4-1.9s per search. Comfortable inside
# a convo turn already dominated by the ~7s local intent classifier.
SEARCH_BACKEND = os.getenv("JARVIS_SEARCH_BACKEND", "ddgs").strip().lower()
SEARCH_MAX_RESULTS = int(os.getenv("JARVIS_SEARCH_MAX_RESULTS", "5"))
SEARCH_TIMEOUT = float(os.getenv("JARVIS_SEARCH_TIMEOUT", "10"))

# ── Voice ────────────────────────────────────────────────────
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "")  # Set after picking voice

# Measured 2026-07-13 via evals/bench_tts.py (median time-to-first-byte, real
# POSTs from this machine):
#     eleven_turbo_v2_5   333ms      (what Jarvis shipped with)
#     eleven_flash_v2_5   291ms      ← chosen: -42ms, same voice, one-line revert
#     cartesia sonic-3.5  208ms      (rejected: a whole vendor migration and a new
#                                     voice to save 125ms — ~4% of real
#                                     voice-to-voice, which is LLM-dominated)
# Flash trades a little audio quality for latency. If it ever sounds worse than
# it's worth, put eleven_turbo_v2_5 back here and nothing else needs to change.
ELEVENLABS_MODEL = os.getenv("ELEVENLABS_MODEL", "eleven_flash_v2_5")

# Kept only so evals/bench_tts.py can re-run the vendor comparison later. Cartesia
# is NOT wired into the speaker — there is no provider seam and no live switch.
CARTESIA_API_KEY  = os.getenv("CARTESIA_API_KEY", "")
CARTESIA_VOICE_ID = os.getenv("CARTESIA_VOICE_ID", "")   # UUID from the Cartesia voice library
CARTESIA_MODEL    = os.getenv("CARTESIA_MODEL", "sonic-3.5")

# The same OpenAI key also serves Whisper STT for iPhone /api/transcribe.
WHISPER_MODEL = "base.en"                           # still used by voice/wake_word.py + voice/listener.py

# ── Deepgram streaming STT (always-listening pipeline) ───────
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY", "")

# Flux (listen v2) — conversational STT with model-native end-of-turn detection.
# Nova-2 endpointed on a fixed silence timer (utterance_end_ms=1600), so Jarvis
# sat mute for 1.6s after Leon stopped talking before the turn could even begin.
# Flux reads the end of the turn from the speech itself. Measured on Leon's real
# voice 2026-07-13: EndOfTurn at 311 / 251 / 885ms (median 311ms) — ~1.3s off
# every turn, and by far the largest single win in the voice pipeline.
# NOTE: v2 has no utterance_end_ms / endpointing / smart_format / interim_results.
DEEPGRAM_MODEL   = "flux-general-en"
DEEPGRAM_LANGUAGE = "en-US"   # unused by Flux (the model is English); kept for legacy callers

# Voice settings
VOICE_ENABLED = True
WAKE_WORD = "jarvis"
VOICE_SPEED = 1.0

# ── Always-listening pipeline (Deepgram streaming) ───────────
ALWAYS_LISTENING            = True
CONVERSATIONAL_WINDOW_SECONDS = 10   # no wake word needed within this window after Jarvis speaks
BARGE_IN_RMS               = 150.0   # mic RMS above this while Jarvis speaks = barge-in (open-speaker setups need this low)

# ── VAD tuning ───────────────────────────────────────────────
# LEGACY (webrtcvad) — never wired into the running pipeline; kept only so any
# old references don't break. The live speech detector is RMS (BARGE_IN_RMS /
# PROXIMITY_THRESHOLD) confirmed by Silero VAD (voice/silero_vad.py) on the
# barge-in path.
VAD_AGGRESSIVENESS    = 3    # 0-3; 3 = most aggressive (rejects more background noise)
VAD_PRE_ROLL_FRAMES   = 20   # raw audio pre-roll buffer — 20 frames = 600ms
VAD_SPEECH_END_FRAMES = 20   # silence frames required to end utterance — 600ms
PROXIMITY_THRESHOLD   = 600  # minimum utterance RMS; below = background voice, discard

# Silero VAD (barge-in speech confirmation). Configured via env in
# voice/silero_vad.py:  JARVIS_SILERO_VAD (kill-switch, default on),
# SILERO_VAD_THRESHOLD (0.0–1.0, default 0.5 — higher = stricter, closer to the
# old aggressiveness=3 "reject more noise" bias).

# ── Server ───────────────────────────────────────────────────
# Loopback by default. Binding to 0.0.0.0 publishes the whole API — including
# the unauthenticated-from-localhost surface — to every device on the network,
# so it has to be an explicit act, never what a plain install does. Set
# JARVIS_HOST to opt in (or run `./jarvis_ctl.sh lan on`, which sets it in the
# LaunchAgent plist — the plist is what the launchd-managed process actually
# reads; a .env value does not reach it).
HOST = os.getenv("JARVIS_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.getenv("JARVIS_PORT", "8000"))
DEBUG = False

# ── Security ─────────────────────────────────────────────────
SECRET_KEY = os.getenv("JARVIS_SECRET_KEY", "change-this-in-production")
SESSION_TIMEOUT = 3600  # 1 hour

# ── Integrations ─────────────────────────────────────────────
# Gmail + Google Calendar (already connected)
GOOGLE_CREDENTIALS_PATH = BASE_DIR / "config" / "google_credentials.json"
GOOGLE_TOKEN_PATH = BASE_DIR / "config" / "google_token.json"

# Instagram DM (Meta Instagram Graph API)
INSTAGRAM_ACCESS_TOKEN = os.getenv("INSTAGRAM_ACCESS_TOKEN", "")
INSTAGRAM_ACCOUNT_ID = os.getenv("INSTAGRAM_ACCOUNT_ID", "")

# Phase flags — enable as you build each phase
ENABLE_GMAIL    = True   # was False
ENABLE_CALENDAR = True   # was False
ENABLE_RESEARCH     = True    # Phase 3
ENABLE_MAC_CONTROL  = True    # Phase 4
ENABLE_IPHONE       = False   # Phase 5
ENABLE_CARPLAY      = False   # Phase 6
ENABLE_NETWORTH     = False   # Phase 8
ENABLE_PC_CONTROL   = False   # Phase 9
ENABLE_FINANCIAL    = False   # Phase 10 — locked

# ── Memory Settings ──────────────────────────────────────────
MAX_CONVERSATION_HISTORY = 50   # Messages to keep in active context
MEMORY_SUMMARY_THRESHOLD = 20   # Summarize older memories beyond this

# Semantic memory (Mem0) — two independent switches:
#   JARVIS_SEMANTIC_MEMORY (read in memory/semantic_memory.py) gates the whole
#     subsystem, including the Phase-1 WRITE path.
#   SEMANTIC_RECALL_ENABLED (below) gates ONLY Phase-2 retrieval/injection —
#     turn it off to instantly stop surfacing memories into live conversation
#     while the underlying store keeps accumulating untouched. Fast kill-switch
#     for when injected memories prove noisy or wrong.
SEMANTIC_RECALL_ENABLED = os.getenv("JARVIS_SEMANTIC_RECALL", "1").lower() not in ("0", "false", "no", "")

# ── Guardrails / security scanning (LLM Guard-derived) ───────
# Detection-and-logging security layer. Scans conversation input, the assistant
# reply, self-coder-generated code, and outbound email for leaked secrets, using
# LLM Guard's exact Secrets engine (bc-detect-secrets) in-process.
#   JARVIS_GUARDRAILS gates the whole subsystem (off → no scanning at all).
#   JARVIS_GUARDRAILS_MODE is 'warn' this session — log + surface only, NEVER
#     block or redact. BLOCK/REDACT is a deliberate follow-up once real WARN-mode
#     traffic confirms a low false-positive rate.
GUARDRAILS_ENABLED = os.getenv("JARVIS_GUARDRAILS", "1").lower() not in ("0", "false", "no", "")
GUARDRAILS_MODE = os.getenv("JARVIS_GUARDRAILS_MODE", "warn").strip().lower() or "warn"

# PII/Anonymize scanner (LLM Guard's Anonymize, Presidio+spaCy) runs in an
# ISOLATED py3.12 daemon (.venv-llmguard-pii) — llm-guard pins python<3.13, so it
# cannot live in the main 3.13 venv. Dispatched ASYNC on a background worker from
# the same guard_scan() interception points as Secrets, so the subprocess
# round-trip never touches the live voice loop. Records to the same
# security_events table with scanner='pii'. WARN mode only — detection/logging.
#   JARVIS_GUARDRAILS_PII gates ONLY the PII scanner (independent of Secrets);
#     off → the daemon is never spawned and no PII scans run.
GUARDRAILS_PII_ENABLED = os.getenv("JARVIS_GUARDRAILS_PII", "1").lower() not in ("0", "false", "no", "")

# ── Personality ──────────────────────────────────────────────
JARVIS_NAME = "Jarvis"
USER_NAME = os.getenv("USER_NAME", "")  # Set your name in .env

# ── Local LLM (future) ───────────────────────────────────────
USE_LOCAL_LLM = False                   # Flip when RTX 4090 is ready
LOCAL_LLM_MODEL = "llama3.3-70b"
LOCAL_LLM_HOST  = "http://localhost:11434"

# ── Morning Briefing ─────────────────────────────────────────
MORNING_BRIEFING_TIME = '08:00'
MORNING_BRIEFING_ENABLED = True
