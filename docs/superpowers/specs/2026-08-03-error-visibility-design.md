# Error Visibility Fix — Design

**Date:** 2026-08-03
**Open since:** July 29 (mechanism behind the July silent-400s incident)
**Status:** approved design → implementation

## Problem

`core/jarvis.py:148-149` has a bare `except Exception as e: return f"Something went wrong: {str(e)}"`.
The raw exception text is returned to the user — on voice, Jarvis literally speaks raw
API error strings aloud. Separately, API failures write a row to the `api_errors` table
(via `core/api_client.py::_log_error`), but nothing reads that table: no ERROR log, no
alerting, no scheduled read. It is writes-only.

## Goal

1. Replace the bare except's user-facing behavior: log the real exception at ERROR level
   with full debug context (route, exception type/message, traceback), and return a short
   generic message — mode-appropriate for voice vs text — instead of the raw exception.
2. Add a scheduled reader so `api_errors` rows don't sit unwatched: a periodic check that
   logs a count/summary when new rows appear.

## Scope guard

Fix ONLY this one bare except and the `api_errors` read-side. Do not refactor other error
handling in `jarvis.py`; log anything else noticed as found-not-fixed. **Log-only** for the
reader — no voice alert, no throttle, no busy-check, no new env var. (Voice alerting with a
throttle/busy-check/state-machine is item 25's shape — a queued proactivity spike; building
an ad-hoc version here would force item 25 to work around or rip out bespoke throttle logic.
Let proactive alerting be designed once, deliberately, at item 25.)

## Component 1 — Fix the bare except (`core/jarvis.py`)

The except is inside `_think(self, user_input, voice_mode=False, extra_context=None)`, so
`voice_mode` is in scope.

- **Dedicated logger `jarvis.brain`**, built with a helper mirroring `core/guardrails.py::
  _make_logger`: `logging.getLogger("jarvis.brain")`, `propagate=False`, a
  `RotatingFileHandler` on `logs/brain.log` (maxBytes=1_000_000, backupCount=3), formatter
  `"%(asctime)s %(levelname)s %(message)s"`, `NullHandler` fallback on failure, and the
  `if log.handlers: return log` idempotency guard. Level `ERROR` is sufficient (this logger
  only records these failures).
- **Log via `logger.exception(...)`** inside the except so the full traceback is captured
  automatically, plus context: route (`"voice"` if `voice_mode` else `"text"`), the model
  tier in play, `user_input[:100]`, and the exception type name. (`logger.exception` already
  includes the exception message + traceback.)
- **Return a generic, graceful, mode-specific message** — never `str(e)`:
  - voice: `"Sorry — I ran into a problem on that one. I've logged it."`
  - text: `"Something went wrong on my end — I've logged the details and will look into it."`

The exception is logged, not swallowed: debug detail lives in the ERROR log even though the
user-facing string is generic.

## Component 2 — Scheduled `api_errors` reader (new `core/api_error_monitor.py`)

A standalone module mirroring the established background-loop pattern
(`proactive_alerts` / `ambient_context` / `editor_context`):

```
async def start_monitor_loop(interval: int = 300) -> None
```

- On loop start, initialize `high_water = SELECT MAX(id) FROM api_errors` (0 if empty).
  This surfaces only errors that occur AFTER boot — a deliberate tradeoff: the goal is to
  stop *future* silence, not backfill history, so no persistence is needed.
- Each tick: `SELECT id, timestamp, error_type, model FROM api_errors WHERE id > ?
  ORDER BY id`. If rows returned, log ONE ERROR line to the same `jarvis.brain` logger:
  `"<N> new API error(s) since last check; latest: <error_type> (<model>)"`, then set
  `high_water` to the max id seen. If no new rows, stay silent.
- Each tick wrapped in try/except so one failure never kills the loop (mirrors
  `proactive_alerts.ProactiveAlertEngine.run`); `asyncio.CancelledError` propagates for
  clean shutdown.
- The reader's internals are exposed as a testable seam: a synchronous
  `check_once(high_water: int) -> tuple[int, int]` (returns `(new_count, new_high_water)`
  and does the log) that `start_monitor_loop` calls each tick, so tests exercise real query
  + log behavior without driving the async loop.

**Registration:** in `web/server.py`'s lifespan startup, alongside the existing
proactive/ambient/editor tasks, guarded by try/except with a startup print:
```python
try:
    import core.api_error_monitor as api_error_monitor
    async def _api_error_runner():
        await api_error_monitor.start_monitor_loop(interval=300)
    api_error_task = asyncio.create_task(_api_error_runner())
    print("🩺 API-error monitor scheduled")
except Exception as e:
    print(f"⚠️  API-error monitor failed to start: {e}")
```
(No `get_va` injection — this loop needs no voice assistant.)

## Testing (real code paths, not mocks)

**Component 1** — monkeypatch `call_brain` (in the `core.jarvis` namespace) to raise a real
exception, call `brain._think("...", voice_mode=...)`, and assert:
- (a) an ERROR record on `jarvis.brain` containing the exception type name and a traceback
  (capture via `caplog` at ERROR, or a temp handler);
- (b) the returned string is the generic mode-specific message and does NOT contain the raw
  exception text;
- (c) an `api_errors` row still lands when the failure originates in `call_brain` (the
  `_log_error` path is unchanged — assert behavior via a real `_log_error` call / the
  api_client path, in a temp DB).

**Component 2** — against a temp `jarvis.db`:
- write a row, call `check_once(high_water=0)` → returns `(1, <id>)` and emits the ERROR
  summary line;
- call `check_once(<that high_water>)` again with no new rows → returns `(0, <same>)` and
  logs nothing.

## Verification standard

Real exception through the actual `_think` path; confirm (a)/(b)/(c) above; confirm the
monitor picks up a written row; live server restart + `/health`.

## Found-not-fixed

Any other broad/bare excepts noticed in `jarvis.py` (e.g. the `_log_error`/accounting
swallow-all blocks in `api_client.py`) are recorded as observations, not changed this
session.
