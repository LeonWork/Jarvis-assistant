"""Langfuse trace emission for self-coder routing decisions — OBSERVABILITY ONLY.

Every self-coder route decision (route_task → cheap inspect vs. full build) emits
one Langfuse trace capturing:
  • the input + its classification (inspect / build)
  • the model tier actually chosen (sonnet vs. opus)
  • the token usage, cost, and latency of the LLM work
  • a linked outcome scored against REAL verification — the local-test gate
    result, gate resolution, or deploy-verify — NOT self-reported model confidence

This module adds ZERO routing logic. It never changes a routing decision; it only
observes decisions already made elsewhere. Nothing here is on a hot path.

Kill-switch: JARVIS_LANGFUSE_TRACING (matches the existing JARVIS_* pattern).
When it is not truthy, the langfuse client is NEVER imported or initialized —
langfuse is not touched at import time either — and every public function is a
no-op with no network calls and negligible overhead.

Deployment: the Langfuse stack is self-hosted (docker compose in infra/langfuse).
No trace data leaves the machine, matching Jarvis's local-first / no-external-
data posture (same reasoning as the metadata-only PII scanner).
"""
import contextvars
import os


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# Read the kill-switch ONCE at import. Off ⇒ langfuse is never imported below.
_ENABLED = _truthy(os.getenv("JARVIS_LANGFUSE_TRACING", ""))
_HOST = os.getenv("LANGFUSE_HOST", "http://localhost:3000")
_PUBLIC_KEY = os.getenv("LANGFUSE_PUBLIC_KEY", "")
_SECRET_KEY = os.getenv("LANGFUSE_SECRET_KEY", "")

_client = None          # lazy singleton, only built when tracing is actually used
_broken = False         # set once if init/auth fails, so we stop retrying per-call
# The active route trace for the current execution context. execute_task and
# autonomous_change reach it through here instead of threaded handles, so their
# signatures don't change.
_current: "contextvars.ContextVar" = contextvars.ContextVar(
    "jarvis_langfuse_route", default=None
)


def enabled() -> bool:
    """True only when the kill-switch is on AND the client hasn't failed init."""
    return _ENABLED and not _broken


def _get_client():
    """Lazily build + auth the Langfuse client. Cached. Returns None if disabled
    or if init/auth fails (in which case tracing self-disables for the process
    rather than dropping spans silently or spamming errors)."""
    global _client, _broken
    if _client is not None or _broken:
        return _client
    try:
        from langfuse import Langfuse  # imported ONLY when tracing is really used
        client = Langfuse(
            public_key=_PUBLIC_KEY,
            secret_key=_SECRET_KEY,
            host=_HOST,
            timeout=5,
            tracing_enabled=True,
        )
        if not client.auth_check():
            raise RuntimeError("auth_check failed (bad keys or server down)")
        _client = client
        print(f"[Langfuse] tracing enabled → {_HOST}")
    except Exception as e:
        print(f"[Langfuse] disabled — client init failed: {e}")
        _broken = True
        _client = None
    return _client


def _clip(v, n: int):
    return v[:n] if isinstance(v, str) and len(v) > n else v


class _Route:
    """A live route trace: the root span, plus helpers to hang the LLM generation
    and the real-verification outcome onto it."""

    __slots__ = ("_span", "_token")

    def __init__(self, span):
        self._span = span
        self._token = None

    def record_generation(self, *, model, input_tokens, output_tokens,
                          cache_read=0, cache_write=0,
                          cost_usd=None, latency_s=None):
        try:
            usage = {
                "input": int(input_tokens or 0),
                "output": int(output_tokens or 0),
                "cache_read_input_tokens": int(cache_read or 0),
                "cache_creation_input_tokens": int(cache_write or 0),
                "total": int((input_tokens or 0) + (output_tokens or 0)),
            }
            gen = self._span.start_observation(
                name=f"llm:{model}",
                as_type="generation",
                model=model,
                usage_details=usage,
                cost_details=({"total": float(cost_usd)}
                              if cost_usd is not None else None),
                metadata=({"latency_s": round(latency_s, 3)}
                          if latency_s is not None else None),
            )
            gen.end()
        except Exception as e:
            print(f"[Langfuse] record_generation failed: {e}")

    def record_outcome(self, *, name, success, detail=None):
        """Attach the REAL outcome to the trace as a score (1.0 pass / 0.0 fail).
        `name` distinguishes the verification source (local_tests, completed…)."""
        try:
            self._span.score_trace(
                name=name,
                value=1.0 if success else 0.0,
                comment=_clip(detail, 900) if detail else None,
            )
            self._span.update(metadata={"outcome": name,
                                        "outcome_success": bool(success)})
        except Exception as e:
            print(f"[Langfuse] record_outcome failed: {e}")

    def end(self, *, output=None):
        try:
            if output is not None:
                self._span.update(output=_clip(output, 4000))
            self._span.end()
        except Exception as e:
            print(f"[Langfuse] end failed: {e}")


class _NoOpRoute:
    """Returned when tracing is off so every call site stays branch-free."""
    _token = None

    def record_generation(self, **_):
        pass

    def record_outcome(self, **_):
        pass

    def end(self, **_):
        pass


_NOOP = _NoOpRoute()


def start_route(task, classification: str, model_tier: str):
    """Open a trace for a self-coder route decision and make it the current route
    for this context. Returns a handle to pass to end_route(). A no-op handle is
    returned when tracing is off or the client can't init — callers never branch."""
    if not enabled():
        return _NOOP
    client = _get_client()
    if client is None:
        return _NOOP
    try:
        span = client.start_observation(
            name="self_coder.route",
            as_type="span",
            input=_clip(task, 2000),
            metadata={
                "classification": classification,
                "model_tier": model_tier,
                "routed_to": "inspect" if classification == "inspect" else "build",
            },
        )
        route = _Route(span)
        route._token = _current.set(route)
        return route
    except Exception as e:
        print(f"[Langfuse] start_route failed: {e}")
        return _NOOP


def record_generation(**kwargs):
    """Attach the LLM generation (tokens/cost/latency/model) to the active route.
    No-op when no route is active (e.g. execute_task called outside route_task)."""
    route = _current.get()
    if route is not None:
        route.record_generation(**kwargs)


def record_outcome(**kwargs):
    """Attach the real-verification outcome (test pass/fail, gate, deploy-verify)
    to the active route. No-op when no route is active."""
    route = _current.get()
    if route is not None:
        route.record_outcome(**kwargs)


def end_route(route, *, output=None):
    """Close the route trace and clear the current-route context."""
    if route is None or route is _NOOP:
        return
    try:
        route.end(output=output)
    finally:
        tok = getattr(route, "_token", None)
        if tok is not None:
            try:
                _current.reset(tok)
            except Exception:
                pass


# ── ui_action targeting telemetry (P4) ──────────────────────────────────────
# The AX-first click-targeting arc (P0–P3d) is built + tested but unmeasured under
# real use. This records ONE lightweight event per ui_action call so the AX-hit vs
# bridge-fallback vs vision-fallback breakdown is visible. Same kill-switch, same
# fire-and-forget non-blocking pattern as the route traces above.

UI_ACTION_TIERS = ("ax", "bridge_stale", "vision")  # the router's three tiers


def record_ui_action(*, app, instruction, tier, gated=False, latency_s=None,
                     success=None, detail=None, vision_reason=None):
    """Fire-and-forget: record ONE ui_action targeting event — which router tier
    resolved it (ax / bridge_stale / vision), whether it was gated for approval
    (P0/P3a), the resolution latency, and a coarse success flag. Deliberately a
    SMALL payload: this is usage telemetry (how often targeting hits AX vs falls
    back), not a per-step trace. Zero overhead and no network when tracing is off;
    fully exception-safe so telemetry can never break or slow the targeting path."""
    if not enabled():
        return
    client = _get_client()
    if client is None:
        return
    try:
        metadata = {"tier": tier, "gated": bool(gated), "app": _clip(app, 120)}
        if latency_s is not None:
            metadata["latency_s"] = round(float(latency_s), 4)
        if success is not None:
            metadata["success"] = bool(success)
        if vision_reason is not None:
            metadata["vision_reason"] = vision_reason
        span = client.start_observation(
            name="ui_action",
            as_type="span",
            input=_clip(instruction, 500),
            metadata=metadata,
        )
        # A categorical score makes the tier breakdown natively chartable in the
        # Langfuse dashboard (not merely filterable by metadata); a numeric success
        # score lets the success rate be aggregated the same way.
        try:
            span.score_trace(name="ui_action_tier", value=tier,
                             data_type="CATEGORICAL")
        except Exception:
            pass
        if success is not None:
            try:
                span.score_trace(name="ui_action_success",
                                 value=1.0 if success else 0.0)
            except Exception:
                pass
        if detail:
            span.update(output=_clip(detail, 500))
        span.end()
    except Exception as e:
        print(f"[Langfuse] record_ui_action failed: {e}")


def summarize_ui_action_tiers(days: int = 7) -> dict:
    """The 'what's my AX-hit rate this week' query. Aggregates the recorded
    ui_action events over the last `days` into per-tier counts + percentages, the
    gated count, and the success rate. Best-effort and never raises: returns an
    ``{"error": …}`` dict when tracing is off or the server is unreachable."""
    if not enabled():
        return {"error": "Langfuse tracing is off (JARVIS_LANGFUSE_TRACING not set)."}
    client = _get_client()
    if client is None:
        return {"error": "Langfuse client unavailable (server down or bad keys)."}
    import datetime as _dt
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
    counts: dict = {}
    gated = ok = scored = total = 0
    try:
        page = 1
        while True:
            resp = client.api.trace.list(name="ui_action", from_timestamp=since,
                                         page=page, limit=100)
            data = getattr(resp, "data", None) or []
            for tr in data:
                md = getattr(tr, "metadata", None) or {}
                tier = md.get("tier", "unknown")
                counts[tier] = counts.get(tier, 0) + 1
                total += 1
                gated += 1 if md.get("gated") else 0
                # success is only recorded for non-gated calls; rate it over those
                # so a held-for-approval call never understates the success rate.
                if "success" in md:
                    scored += 1
                    ok += 1 if md.get("success") else 0
            if len(data) < 100:
                break
            page += 1
    except Exception as e:
        return {"error": f"Langfuse query failed: {e}"}
    pct = {t: round(100 * c / total, 1) for t, c in counts.items()} if total else {}
    return {
        "days": days,
        "total": total,
        "by_tier": counts,
        "pct_by_tier": pct,
        "gated": gated,
        "success_rate": round(100 * ok / scored, 1) if scored else None,
    }


def flush():
    """Force-flush buffered spans. Safe no-op when tracing is off. Use in short-
    lived / CLI processes where the background flush thread may not run before
    exit; the long-lived server doesn't need it."""
    if not enabled() or _client is None:
        return
    try:
        _client.flush()
    except Exception as e:
        print(f"[Langfuse] flush failed: {e}")
