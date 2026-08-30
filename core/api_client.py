"""Jarvis model client — the Anthropic Claude backbone.

``call_claude`` is the Anthropic-native entry point (prompt caching, retries,
token accounting). ``call_model`` / ``call_brain`` are the repo-wide seam every
subsystem calls; they route to Claude and keep a stable signature so callers
need no provider branches. (GPT-first was reverted in Session A. The
OpenAI-backed deep-research and browser daemons run in their own isolated venvs
and never go through this module; the main app no longer holds an OpenAI client.)

``call_local`` is an opt-in zero-cost backend for the FAST tier only, served by
a local Ollama daemon (JARVIS_USE_LOCAL_FAST_TIER, default off). ``call_model``
is where that divert happens, so the tier boundary lives in one place and the
complex/simple tiers stay on Claude unconditionally.
"""

import json
import time
import anthropic
import requests
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import sys

sys.path.append(str(Path(__file__).parent.parent))

from config.config import (
    ANTHROPIC_API_KEY,
    BRAIN_MODEL_COMPLEX,
    BRAIN_MODEL_SIMPLE,
    BRAIN_PROVIDER,
    LLM_PROVIDER,
    LOCAL_CONVO_TIMEOUT,
    LOCAL_MODEL_BASE_URL,
    LOCAL_REASONING_EFFORT,
    MODEL_COMPLEX,
    MODEL_FAST,
    MODEL_LOCAL,
    MODEL_LOCAL_CONVO,
    MODEL_SIMPLE,
    USE_LOCAL_CONVO_TIER,
    USE_LOCAL_FAST_TIER,
)
from memory.memory import get_connection

_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

# GPT-first was reverted in Session A: the main app holds no OpenAI client. The
# accessor is kept (returning None) so the few callers that still probe for an
# OpenAI path — e.g. computer_use_control's guarded branch — safely fall through
# to their Claude path instead of raising on a missing import.
_openai_client = None

_MAX_RETRIES = 5
_BASE_DELAY = 1.0      # seconds; doubles each retry
_DEFAULT_TIMEOUT = 60.0

# Boundary sentinel marking where the STABLE (cacheable) system-prompt prefix
# ends and the VOLATILE (per-call) suffix begins. conversation_manager joins its
# two halves with this; call_claude() splits on it and places the single
# cache_control breakpoint on the stable block. Chosen to never collide with
# real prompt text (NULs + an unambiguous tag).
SYSTEM_CACHE_SPLIT = "\x00<<<JARVIS_SYSTEM_CACHE_BREAKPOINT>>>\x00"

_global_tokens: dict = {
    "input": 0, "output": 0, "cost": 0.0, "last_call": 0,
    "cache_read": 0,   # cumulative tokens served from cache (~0.1x input price)
    "cache_write": 0,  # cumulative tokens written to cache (~1.25x input price)
}

# Current provider pricing in USD per 1M tokens: (input, output).
# Matched by substring against the model id passed to either client.
_PRICING: dict = {
    "opus":   (5.00, 25.00),    # claude-opus-4-8
    "sonnet": (3.00, 15.00),    # claude-sonnet-4-6
    "haiku":  (1.00,  5.00),    # claude-haiku-4-5
}
_DEFAULT_PRICE = (3.00, 15.00)  # fall back to Sonnet rates for unknown models
_LOCAL_PRICE = (0.00, 0.00)     # locally-served tokens cost nothing


def _price_for(model: str) -> tuple[float, float]:
    # The local model id is checked FIRST and by exact match: it matches none of
    # the _PRICING substrings, so without this it would bill at _DEFAULT_PRICE
    # (Sonnet rates) and quietly inflate /api/stats with spend that never
    # happened — the opposite of the point of running it.
    if model and model == MODEL_LOCAL:
        return _LOCAL_PRICE
    for key, rate in _PRICING.items():
        if key in (model or ""):
            return rate
    return _DEFAULT_PRICE


def get_token_stats() -> dict:
    return dict(_global_tokens)


def reset_token_stats():
    _global_tokens["input"] = 0
    _global_tokens["output"] = 0
    _global_tokens["cost"] = 0.0
    _global_tokens["last_call"] = 0
    _global_tokens["cache_read"] = 0
    _global_tokens["cache_write"] = 0


def _log_error(error_type: str, model: str, detail: str = "") -> None:
    try:
        conn = get_connection()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_errors (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp  TEXT NOT NULL,
                error_type TEXT NOT NULL,
                model      TEXT NOT NULL,
                detail     TEXT DEFAULT ''
            )
        """)
        conn.execute(
            "INSERT INTO api_errors (timestamp, error_type, model, detail) VALUES (?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), error_type, model, detail[:500]),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass  # never let logging break the caller


def _record_usage(usage, model: str) -> None:
    """Fold one response's token usage into the global counters.

    Shared by the streaming and non-streaming paths so that voice turns show up
    in /api/stats instead of silently vanishing.
    """
    if usage is None:
        return
    # Anthropic and OpenAI use different names. OpenAI's prompt_tokens includes
    # cached tokens, while Anthropic reports cached tokens separately.
    _openai_prompt = getattr(usage, "prompt_tokens", None)
    _cache_details = getattr(usage, "prompt_tokens_details", None)
    _cache_read = getattr(_cache_details, "cached_tokens", 0) or 0
    if _openai_prompt is not None:
        _inp = max(0, (_openai_prompt or 0) - _cache_read)
        _out = getattr(usage, "completion_tokens", 0) or 0
    else:
        _inp = getattr(usage, "input_tokens", 0) or 0
        _out = getattr(usage, "output_tokens", 0) or 0
    # input_tokens is the UNCACHED remainder only — cache reads/writes
    # are reported separately. Total prompt = inp + read + write.
    if _openai_prompt is None:
        _cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    _cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    _in_rate, _out_rate = _price_for(model)
    # Cache reads bill ~0.1x input; cache writes ~1.25x (5-min TTL).
    _cost = (
        (_inp / 1_000_000) * _in_rate
        + (_out / 1_000_000) * _out_rate
        + (_cache_read / 1_000_000) * _in_rate * 0.1
        + (_cache_write / 1_000_000) * _in_rate * 1.25
    )
    _global_tokens["input"] += _inp
    _global_tokens["output"] += _out
    _global_tokens["cost"] += _cost
    _global_tokens["last_call"] = _inp + _out + _cache_read + _cache_write
    _global_tokens["cache_read"] += _cache_read
    _global_tokens["cache_write"] += _cache_write
    if _cache_read > 0 or _cache_write > 0:
        print(f"[DBG API] Cache read={_cache_read} write={_cache_write} "
              f"(uncached input={_inp})")


class _AccountedStream:
    """Wraps the SDK's stream context manager purely to account token usage.

    The streaming path used to return the SDK manager untouched, so every voice
    turn — the highest-volume caller — contributed nothing to the token/cache
    counters and never printed a cache line. Caching WAS working there; it was
    simply invisible.

    Usage is read from `current_message_snapshot`, which is populated from the
    `message_start` event (where the cache read/write counts arrive) and never
    blocks. That matters: the voice path abandons streams mid-flight on barge-in,
    and calling get_final_message() here would block on the rest of the response.
    """

    def __init__(self, manager, model: str):
        self._manager = manager
        self._model = model
        self._stream = None

    def __enter__(self):
        self._stream = self._manager.__enter__()
        return self._stream

    def __exit__(self, *exc):
        try:
            _record_usage(self._stream.current_message_snapshot.usage, self._model)
        except Exception:
            pass  # never let accounting break a live response
        return self._manager.__exit__(*exc)


# Thinking is ADAPTIVE-ON BY DEFAULT on Sonnet 5 (and Opus 5 / Fable 5) — omitting
# the parameter does NOT mean "no thinking", which is the trap. Thinking tokens
# are billed against the SAME `max_tokens` ceiling as the answer, and with
# `display` defaulting to "omitted" they stream as EMPTY TEXT. A route with a
# tight `max_tokens` therefore spends its whole budget reasoning invisibly and
# returns a truncated answer — or nothing at all — with stop_reason "max_tokens".
#
# Measured on the voice path (max_tokens=180, the real ~8.5k-char persona
# prompt): 180 output tokens billed, 18 visible characters one run and 0 the
# next. With a minimal system prompt and the same question the model still
# thought, but cheaply — 76 output tokens, stop_reason "end_turn", answer intact.
# So the amount of thinking scales with the prompt and task; there is no
# `max_tokens` value that is safely "enough". Raising the cap would also buy
# seconds of invisible latency, which the voice path cannot afford.
#
# Sonnet 5 accepts {"type": "disabled"} with no effort restriction. (Opus 5 does
# too, but only at effort "high" or below — if a route here ever moves to Opus 5,
# re-check that before reusing this constant.)
THINKING_OFF = {"type": "disabled"}


def call_claude(
    messages: list,
    system: str,
    model: str,
    stream: bool = False,
    max_tokens: int = 1024,
    tools: list | None = None,
    timeout: float = _DEFAULT_TIMEOUT,
    thinking: dict | None = None,
):
    """
    Call Claude with automatic retry on rate-limit errors.

    Non-streaming: returns a `Message` object.
    Streaming:     returns an `anthropic.MessageStream` context manager.
                   Use as: `with call_claude(..., stream=True) as s: ...`

    ``thinking`` is forwarded verbatim to the API. Pass ``THINKING_OFF`` on any
    route whose ``max_tokens`` is too small to hold reasoning AND an answer —
    see THINKING_OFF for why that is not merely an optimisation.

    Retries up to _MAX_RETRIES times on RateLimitError and TimeoutError,
    with exponential backoff starting at _BASE_DELAY seconds.
    All errors are logged to the api_errors table in jarvis.db.
    """
    # Prompt caching: the breakpoint must sit AFTER the stable prefix and BEFORE
    # the volatile suffix, so the cached block is byte-identical across calls and
    # reads actually hit. conversation_manager marks that boundary with
    # SYSTEM_CACHE_SPLIT; here we split on it into two content blocks — the
    # stable one carries the lone cache_control breakpoint, the volatile one does
    # not (so per-call time / ambient / editor context never busts the cache).
    #
    # CRITICAL — the minimum cacheable prefix is measured in TOKENS, not chars.
    # The settled floor is 1,024 tokens on both Opus 4.8 and Sonnet 5 (the tiers
    # this path runs on); the real production cached prefix is ~3,691 tokens WITH
    # TOOLS, so it clears the floor comfortably. Below the floor the API SILENTLY
    # ignores cache_control (cache_creation=0, no error). Splitting still produces
    # correct content either way; caching simply engages once the stable block
    # clears the floor.
    #
    # Callers that already know they want caching (e.g. the self-coder loop
    # marking message blocks) pass a list with their own cache_control, which we
    # forward untouched.
    if isinstance(system, str):
        if SYSTEM_CACHE_SPLIT in system:
            stable, volatile = system.split(SYSTEM_CACHE_SPLIT, 1)
            blocks = [{
                "type": "text",
                "text": stable,
                "cache_control": {"type": "ephemeral"},
            }]
            if volatile:  # omit an empty trailing block (API rejects empty text)
                blocks.append({"type": "text", "text": volatile})
            system = blocks
        elif len(system) > 8000:
            # No explicit split point (a different large caller) — fall back to
            # caching the whole string, as before.
            system = [{
                "type": "text",
                "text": system,
                "cache_control": {"type": "ephemeral"},
            }]

    kwargs = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": messages,
    }
    if tools:
        kwargs["tools"] = tools
    if thinking:
        kwargs["thinking"] = thinking

    # Streaming: return the context manager directly; retries not applicable
    # because the connection isn't opened until the caller enters the `with` block.
    if stream:
        return _AccountedStream(
            _client.messages.stream(**kwargs, timeout=timeout), model
        )

    delay = _BASE_DELAY
    for attempt in range(_MAX_RETRIES + 1):
        try:
            response = _client.messages.create(**kwargs, timeout=timeout)
            if hasattr(response, "usage"):
                _record_usage(response.usage, model)
            return response

        except anthropic.RateLimitError as e:
            _log_error("RateLimitError", model, str(e))
            if attempt == _MAX_RETRIES:
                raise
            time.sleep(delay)
            delay *= 2

        except anthropic.APITimeoutError as e:
            _log_error("TimeoutError", model, str(e))
            if attempt == _MAX_RETRIES:
                raise
            time.sleep(delay)
            delay *= 2

        except anthropic.AuthenticationError as e:
            _log_error("AuthenticationError", model, str(e))
            raise  # no point retrying a bad key

        except anthropic.APIError as e:
            _log_error("APIError", model, str(e))
            raise


# ── Local model backend (Ollama, fast tier only) ─────────────

def _flatten_content(content) -> str:
    """Anthropic content (str or block list) → a plain string for the OpenAI shape.

    Fast-tier callers pass plain strings today, but conversation history is
    replayed into classify_intent(), so a block list can turn up. Non-text
    blocks (images, tool results) are dropped rather than stringified.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
            elif getattr(block, "type", None) == "text":
                parts.append(getattr(block, "text", ""))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _to_openai_messages(messages: list, system: str) -> list:
    """Anthropic message list (+ out-of-band system) → OpenAI chat messages.

    The search-tool round trip is rendered as PLAIN TEXT rather than as OpenAI's
    native tool_calls / role:"tool" pairing. That is deliberate: the native form
    requires every tool_call_id to match a prior assistant tool_call exactly, and
    a mismatch is a hard 400 that would surface as "the local tier is broken".
    Text carries the same information to a 12B model with no id bookkeeping to
    get wrong. Without this conversion the search RESULTS are dropped entirely
    (the old flattener kept only text blocks), so the model would answer a
    live-data question having never seen the answer.
    """
    out = []
    if system:
        out.append({"role": "system", "content": _flatten_content(system)})
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content")
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            out.append({"role": role, "content": str(content or "")})
            continue
        texts, tool_uses, tool_results = [], [], []
        for block in content:
            get = block.get if isinstance(block, dict) else (
                lambda k, d=None, _b=block: getattr(_b, k, d))
            btype = get("type")
            if btype == "text":
                texts.append(get("text", "") or "")
            elif btype == "tool_use":
                name = get("name", "a tool")
                inp = get("input", {}) or {}
                tool_uses.append(f"(used {name} with {json.dumps(inp, default=str)})")
            elif btype == "tool_result":
                tool_results.append(_flatten_content(get("content", "")) or "")
        parts = [p for p in (*texts, *tool_uses) if p]
        if parts:
            out.append({"role": role, "content": "\n".join(parts)})
        for r in tool_results:
            # Results arrive on a "user" turn in Anthropic's shape; keep them on
            # the user side so the model reads them as supplied information.
            #
            # The grounding instruction is NOT decoration. Measured on gemma4:12b
            # with the real Jarvis persona and a tool result that said "I do not
            # have access to real-time financial data": 1 of 3 runs answered with
            # an invented share price anyway, and a live turn did the same
            # ("trading at approximately $126.92"). The persona's confident tone
            # pushes it to answer rather than concede. With this line appended,
            # 0 of 3 fabricated. A tool result that says "no data" must produce
            # "I couldn't get it", never a number from stale weights.
            out.append({"role": "user", "content": (
                f"TOOL RESULT:\n{r}\n\n"
                "Answer ONLY from the tool result above. If it does not contain "
                "the requested information, say plainly that you could not "
                "retrieve it. Never supply a figure from memory — your training "
                "data is stale and would be wrong."
            )})
    return out


def _to_openai_tools(tools: list | None) -> list | None:
    """Anthropic tool schemas → OpenAI function-tool shape."""
    if not tools:
        return None
    return [{"type": "function", "function": {
        "name": t["name"],
        "description": t.get("description", ""),
        "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
    }} for t in tools]


def _local_response(text: str, tool_calls: list, model: str, usage) -> SimpleNamespace:
    """Build an Anthropic-``Message``-shaped result, including tool_use blocks.

    jarvis.py branches on ``response.stop_reason == "tool_use"`` and then reads
    ``block.id`` / ``.name`` / ``.input``, so the local path has to produce that
    exact shape or the search tool silently never fires.
    """
    blocks = []
    if text:
        blocks.append(SimpleNamespace(type="text", text=text))
    for c in tool_calls or []:
        fn = c.get("function", {}) if isinstance(c, dict) else {}
        raw = fn.get("arguments")
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            parsed = {}
        blocks.append(SimpleNamespace(
            type="tool_use",
            id=(c.get("id") if isinstance(c, dict) else None) or f"local_{len(blocks)}",
            name=fn.get("name", ""),
            input=parsed,
        ))
    return SimpleNamespace(
        content=blocks,
        model=model,
        role="assistant",
        stop_reason=("tool_use" if tool_calls else "end_turn"),
        usage=usage,
    )


def call_local(
    messages: list,
    system: str,
    model: str | None = None,
    max_tokens: int = 1024,
    timeout: float = _DEFAULT_TIMEOUT,
    tools: list | None = None,
):
    """Call the local Ollama daemon over its OpenAI-compatible endpoint.

    Returns an object shaped like an Anthropic ``Message`` — ``.content`` is a
    list of text blocks with ``.text`` — because that is what every caller of
    this seam already unpacks. Keeping the shape here means no call site needs
    a backend branch.

    FAILS CLOSED. If the daemon is down or the model is not pulled, this raises;
    it does NOT silently fall back to Claude. Both fast-tier callers already wrap
    their call in ``except Exception`` and return a safe default (``convo`` /
    "no commitment"), so a dead daemon degrades to prior-to-classifier behavior
    instead of spending Anthropic credits the operator opted out of.
    """
    model = model or MODEL_LOCAL
    payload = {
        "model": model,
        "messages": _to_openai_messages(messages, system),
        "max_tokens": max_tokens,
        "stream": False,
    }
    openai_tools = _to_openai_tools(tools)
    if openai_tools:
        payload["tools"] = openai_tools
    # Reasoning suppression is REQUIRED for correctness here, not a tuning knob:
    # a reasoning model spends the whole max_tokens budget on thinking that this
    # endpoint never returns, yielding empty content that the callers silently
    # turn into a safe fallback. See config.LOCAL_REASONING_EFFORT for measurements.
    if LOCAL_REASONING_EFFORT:
        payload["reasoning_effort"] = LOCAL_REASONING_EFFORT

    try:
        resp = requests.post(
            f"{LOCAL_MODEL_BASE_URL}/chat/completions",
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        _log_error("LocalModelError", model, str(e))
        raise

    try:
        choice = data["choices"][0]
        message = choice["message"]
        text = message.get("content") or ""
        tool_calls = message.get("tool_calls") or []
    except (KeyError, IndexError, TypeError) as e:
        _log_error("LocalModelError", model, f"unexpected response shape: {data!r}")
        raise ValueError(f"local model returned an unusable response: {e}") from e

    # An empty completion is the reasoning trap's signature (all tokens spent on
    # thinking this endpoint never returns, finish_reason=length). Left alone it
    # is INVISIBLE: callers parse "" to nothing and return their safe fallback,
    # so classification silently stops working. Raise so it lands in api_errors
    # and the operator finds out from a log rather than from odd behavior.
    #
    # A TOOL CALL legitimately carries empty content, so it must not trip this —
    # otherwise enabling tools on the convo tier would make every search request
    # look like the reasoning trap.
    if not text.strip() and not tool_calls:
        finish = choice.get("finish_reason")
        detail = (
            f"empty completion (finish_reason={finish}); if 'length', the model "
            f"is spending max_tokens on hidden reasoning — check "
            f"JARVIS_LOCAL_REASONING_EFFORT"
        )
        _log_error("LocalModelError", model, detail)
        raise ValueError(f"local model returned no content: {detail}")

    # Ollama reports OpenAI-style usage. _record_usage already understands that
    # shape (prompt_tokens present → OpenAI branch); pricing is $0 for this id.
    raw_usage = data.get("usage") or {}
    usage = SimpleNamespace(
        prompt_tokens=raw_usage.get("prompt_tokens", 0) or 0,
        completion_tokens=raw_usage.get("completion_tokens", 0) or 0,
        prompt_tokens_details=None,
    )
    _record_usage(usage, model)

    return _local_response(text, tool_calls, model, usage)


class _LocalStream:
    """Context manager mimicking the Anthropic SDK's streaming object.

    Exposes ``.text_stream`` (an iterator of text chunks) and ``.model``, because
    that is exactly what the voice path already consumes:
    ``with call_brain(..., stream=True) as s: speaker.speak_stream(s.text_stream)``.
    Matching the shape means the voice call site needs no backend branch.

    Streaming is what makes a slow local reply usable: measured time-to-first-
    token is ~1.0s even when the full generation runs 60s+, so speech (and the
    HUD) start almost immediately instead of waiting on the whole completion.
    """

    def __init__(self, response, model: str):
        self._response = response
        self._model = model
        self.model = model
        self.text = ""
        # Tool calls arrive as deltas too. They are accumulated rather than
        # yielded because a tool call has no text to speak or display: the
        # caller inspects .tool_calls after the stream drains and, if set, runs
        # the tool and streams a SECOND call carrying the result. That keeps the
        # HUD streaming for plain answers AND grounded for live-data questions,
        # instead of trading one away for the other.
        self.tool_calls: list = []
        self._usage_recorded = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        try:
            self._response.close()
        except Exception:
            pass

    @property
    def text_stream(self):
        """Yield text chunks as they arrive, accumulating the full reply."""
        for raw in self._response.iter_lines():
            if not raw:
                continue
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            if not line.startswith("data: "):
                continue
            payload = line[6:].strip()
            if payload == "[DONE]":
                break
            try:
                event = json.loads(payload)
            except Exception:
                continue
            choices = event.get("choices") or []
            if not choices:
                # Some builds put usage on a choice-less trailing event.
                self._record(event.get("usage"))
                continue
            delta = choices[0].get("delta") or {}
            chunk = delta.get("content")
            if chunk:
                self.text += chunk
                yield chunk
            for tc in (delta.get("tool_calls") or []):
                self._merge_tool_call(tc)
            self._record(event.get("usage"))

    def _merge_tool_call(self, tc: dict):
        """Accumulate a streamed tool-call fragment.

        Providers may split one call across events, with `arguments` arriving in
        pieces and only the first fragment carrying the name — so fragments are
        merged by index rather than treated as separate calls.
        """
        idx = tc.get("index", 0) or 0
        while len(self.tool_calls) <= idx:
            self.tool_calls.append({"id": None, "function": {"name": "", "arguments": ""}})
        slot = self.tool_calls[idx]
        if tc.get("id"):
            slot["id"] = tc["id"]
        fn = tc.get("function") or {}
        if fn.get("name"):
            slot["function"]["name"] = fn["name"]
        if fn.get("arguments"):
            slot["function"]["arguments"] += fn["arguments"]

    def _record(self, raw_usage):
        if not raw_usage or self._usage_recorded:
            return
        self._usage_recorded = True
        _record_usage(SimpleNamespace(
            prompt_tokens=raw_usage.get("prompt_tokens", 0) or 0,
            completion_tokens=raw_usage.get("completion_tokens", 0) or 0,
            prompt_tokens_details=None,
        ), self._model)


def call_local_stream(
    messages: list,
    system: str,
    model: str | None = None,
    max_tokens: int = 1024,
    timeout: float = LOCAL_CONVO_TIMEOUT,
    tools: list | None = None,
):
    """Stream a local conversational reply. Returns a ``_LocalStream`` manager.

    ``tools`` may be passed: the stream yields text as usual, and any tool call
    is collected into ``.tool_calls`` for the caller to run and follow up on.
    """
    model = model or MODEL_LOCAL_CONVO
    payload = {
        "model": model,
        "messages": _to_openai_messages(messages, system),
        "max_tokens": max_tokens,
        "stream": True,
    }
    openai_tools = _to_openai_tools(tools)
    if openai_tools:
        payload["tools"] = openai_tools
    if LOCAL_REASONING_EFFORT:
        payload["reasoning_effort"] = LOCAL_REASONING_EFFORT
    try:
        response = requests.post(
            f"{LOCAL_MODEL_BASE_URL}/chat/completions",
            json=payload, timeout=timeout, stream=True,
        )
        response.raise_for_status()
    except Exception as e:
        _log_error("LocalModelError", model, f"stream: {e}")
        raise
    return _LocalStream(response, model)


# Tiers the conversational switch may serve. MODEL_FAST is deliberately absent:
# it belongs to the separately-verified fast tier and must not be caught here.
def _convo_tier_models() -> set:
    return {m for m in (MODEL_SIMPLE, MODEL_COMPLEX,
                        BRAIN_MODEL_SIMPLE, BRAIN_MODEL_COMPLEX) if m}


def _should_use_local_convo(model: str, stream: bool) -> bool:
    """True when this is the opted-in local CONVERSATIONAL tier.

    Unlike the fast tier this ACCEPTS tool-carrying calls — the conversational
    path's search tool is what stops the model inventing live data (see
    config.USE_LOCAL_CONVO_TIER). It also accepts streaming, which the fast tier
    refuses, because streaming is the whole point here.
    """
    return bool(
        USE_LOCAL_CONVO_TIER
        and model in _convo_tier_models()
        and model != MODEL_FAST
    )


def _should_use_local(model: str, stream: bool, tools: list | None) -> bool:
    """True when this call is the opted-in, local-servable fast tier.

    Streaming and tool-carrying calls are deliberately excluded: the local path
    implements neither, and tool-calling reliability on a 12B model is its own
    piece of work. Excluding them here means such a call keeps its existing
    Claude behavior rather than silently degrading.
    """
    return bool(
        USE_LOCAL_FAST_TIER
        and model == MODEL_FAST
        and not stream
        and not tools
    )


# ── Conversational brain provider seam ──────────────────────

def call_model(
    messages: list,
    system: str,
    model: str = MODEL_SIMPLE,
    fallback_model: str | None = None,
    stream: bool = False,
    max_tokens: int = 1024,
    tools: list | None = None,
    timeout: float = _DEFAULT_TIMEOUT,
    provider: str | None = None,
    thinking: dict | None = None,
):
    """Repo-wide model seam — routes to the Claude backbone.

    Kept as the single entry point (matching ``call_claude``'s shape) so the
    tool loop, response parsing, and voice streaming paths need no provider
    branches. ``model`` selects the Claude tier directly — MODEL_* are Claude
    ids after the Session A revert. ``fallback_model`` and ``provider`` are
    accepted for signature compatibility with the removed GPT-first seam and are
    otherwise unused (there is no longer a non-Claude primary to fall back from).

    One exception to "always Claude": when JARVIS_USE_LOCAL_FAST_TIER is on, the
    FAST tier alone is served by a local Ollama model at zero cost. Diverting
    here rather than at the two fast-tier call sites keeps the tier boundary in
    one place — complex/simple can never be caught by it.
    """
    if _should_use_local(model, stream, tools):
        return call_local(
            messages=messages,
            system=system,
            model=MODEL_LOCAL,
            max_tokens=max_tokens,
            timeout=timeout,
        )
    if _should_use_local_convo(model, stream):
        # The conversational tier gets its OWN timeout: at ~9-10 tok/s a 1024-
        # token reply is ~105s, which the 60s default would abort mid-sentence.
        if stream:
            return call_local_stream(
                messages=messages,
                system=system,
                model=MODEL_LOCAL_CONVO,
                max_tokens=max_tokens,
                timeout=LOCAL_CONVO_TIMEOUT,
                tools=tools,
            )
        return call_local(
            messages=messages,
            system=system,
            model=MODEL_LOCAL_CONVO,
            max_tokens=max_tokens,
            timeout=LOCAL_CONVO_TIMEOUT,
            tools=tools,          # REQUIRED here — see config.USE_LOCAL_CONVO_TIER
        )
    return call_claude(
        messages=messages,
        system=system,
        model=model,
        stream=stream,
        max_tokens=max_tokens,
        tools=tools,
        timeout=timeout,
        thinking=thinking,
    )


def call_brain(*args, **kwargs):
    """Backward-compatible conversational alias for the shared model seam."""
    kwargs.setdefault("provider", BRAIN_PROVIDER)
    return call_model(*args, **kwargs)


def get_openai_client():
    """Deprecated: the main app holds no OpenAI client after the Session A revert.

    Returns ``None`` so the few callers that still probe for an OpenAI path
    (e.g. computer_use_control's guarded branch) fall through to their Claude
    path instead of raising.
    """
    return None


def call_web_search(
    messages: list,
    system: str,
    model: str = MODEL_SIMPLE,
    fallback_model: str = MODEL_SIMPLE,
    max_tokens: int = 2048,
    timeout: float = _DEFAULT_TIMEOUT,
):
    """Search the live web with Claude's server-side web_search tool."""
    return call_claude(
        messages=messages,
        system=system,
        model=fallback_model,
        max_tokens=max_tokens,
        tools=[{"type": "web_search_20260209", "name": "web_search"}],
        timeout=timeout,
    )
