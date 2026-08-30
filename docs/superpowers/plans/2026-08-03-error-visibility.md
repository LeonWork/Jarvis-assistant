# Error Visibility Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop `core/jarvis.py` from returning raw exception text to the user, and give the writes-only `api_errors` table a scheduled log-only reader.

**Architecture:** A shared `jarvis.brain` logger (mirroring the existing `guardrails._make_logger` convention) lives in a tiny `core/brain_logging.py`. The bare except in `_think` logs the real exception there via `logger.exception(...)` and returns a generic, mode-specific message. A standalone `core/api_error_monitor.py` background loop (mirroring proactive/ambient/editor) reads `api_errors` for new rows each tick and logs a summary; it is registered in `web/server.py`'s lifespan startup.

**Tech Stack:** Python 3.12, stdlib `logging` (`RotatingFileHandler`), SQLite via `memory.memory.get_connection`, asyncio, pytest.

## Global Constraints

- **Scope:** touch ONLY the one bare except in `core/jarvis.py:148-149` and the `api_errors` read-side. Do NOT refactor other error handling in `jarvis.py`; record anything else noticed as found-not-fixed.
- **Log-only reader.** NO voice alert, NO throttle, NO busy-check, NO new env var. (Voice alerting is item 25's shape — deferred deliberately.)
- **Never return `str(e)` to the user.** The user-facing message is generic and mode-specific (voice vs text).
- **Full debug detail in the log**, even though the user message is generic: exception type, message, traceback (`logger.exception`), plus route/model/input context.
- **Logger convention:** mirror `core/guardrails.py::_make_logger` exactly — `getLogger` name, `propagate=False`, `RotatingFileHandler(maxBytes=1_000_000, backupCount=3)`, formatter `"%(asctime)s %(levelname)s %(message)s"`, `NullHandler` fallback, `if log.handlers: return log` idempotency.
- **`LOGS_DIR`** comes from `config.config` (already used by guardrails). **`get_connection`** comes from `memory.memory`.
- **NEVER import `web.server` in a test** — doing so kills the live server (known gotcha). Verify the server-side registration via live restart + startup print only.

---

### Task 1: `jarvis.brain` logger + fix the bare except

**Files:**
- Create: `core/brain_logging.py`
- Modify: `core/jarvis.py` (imports near top; the except at lines 148-149)
- Test: `tests/test_error_visibility.py` (create)

**Interfaces:**
- Produces: `core.brain_logging.get_brain_logger() -> logging.Logger` (name `"jarvis.brain"`, ERROR-capable, writes `logs/brain.log`). Consumed by Task 2.
- Modifies: `_think`'s except block to log via that logger and return a generic mode-specific string.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_error_visibility.py`:

```python
"""Error-visibility fix: the bare except in core/jarvis.py must log the real
exception (with traceback) and return a generic, mode-specific message instead of
raw exception text. Real code paths — call_brain is monkeypatched to raise, which
is exactly what a post-retry API failure does."""
import logging
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))


class _Capture(logging.Handler):
    """Attach directly to the jarvis.brain logger (propagate=False blocks caplog)."""
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def brain_capture():
    from core.brain_logging import get_brain_logger
    log = get_brain_logger()
    cap = _Capture()
    log.addHandler(cap)
    try:
        yield cap
    finally:
        log.removeHandler(cap)


def _make_brain(monkeypatch):
    import core.jarvis as jarvis_mod
    # call_brain raising is exactly the real failure mode (API error after retries).
    def _boom(**kwargs):
        raise ValueError("upstream 400 raw detail SHOULD NOT REACH USER")
    monkeypatch.setattr(jarvis_mod, "call_brain", _boom)
    return jarvis_mod.JarvisBrain()


def test_voice_error_returns_generic_message_not_raw(monkeypatch, brain_capture):
    brain = _make_brain(monkeypatch)
    out = brain._think("what's the weather", voice_mode=True)
    assert "SHOULD NOT REACH USER" not in out
    assert "ValueError" not in out
    assert "logged" in out.lower()  # graceful, acknowledges it was recorded


def test_text_error_returns_different_generic_message(monkeypatch, brain_capture):
    brain = _make_brain(monkeypatch)
    voice = brain._think("hi", voice_mode=True)
    text = brain._think("hi", voice_mode=False)
    assert voice != text  # mode-specific
    assert "SHOULD NOT REACH USER" not in text


def test_error_logged_at_error_level_with_traceback(monkeypatch, brain_capture):
    brain = _make_brain(monkeypatch)
    brain._think("hi", voice_mode=False)
    errs = [r for r in brain_capture.records if r.levelno == logging.ERROR]
    assert errs, "an ERROR record must be logged"
    r = errs[0]
    assert r.exc_info is not None, "traceback must be captured (logger.exception)"
    assert r.exc_info[0] is ValueError
    msg = r.getMessage()
    assert "text" in msg  # route context present
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_error_visibility.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'core.brain_logging'`.

- [ ] **Step 3: Create `core/brain_logging.py`**

```python
"""Shared `jarvis.brain` logger — human-tailable ERROR log for conversational-brain
failures. Mirrors core/guardrails.py::_make_logger so brain errors follow the same
convention as the guardrails audit log. Used by core/jarvis.py (the except) and
core/api_error_monitor.py (the api_errors summary) — kept in its own tiny module so
the lightweight monitor need not import the heavy brain."""
import logging
from logging.handlers import RotatingFileHandler

from config.config import LOGS_DIR


def get_brain_logger() -> logging.Logger:
    log = logging.getLogger("jarvis.brain")
    if log.handlers:
        return log
    log.setLevel(logging.ERROR)
    log.propagate = False
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(
            LOGS_DIR / "brain.log", maxBytes=1_000_000, backupCount=3,
        )
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
    except Exception:
        log.addHandler(logging.NullHandler())
    return log
```

- [ ] **Step 4: Fix the bare except in `core/jarvis.py`**

Add an import near the other `core.` imports (after line 20):
```python
from core.brain_logging import get_brain_logger
```

Replace lines 148-149:
```python
        except Exception as e:
            return f"Something went wrong: {str(e)}"
```
with:
```python
        except Exception:
            route = "voice" if voice_mode else "text"
            get_brain_logger().exception(
                "brain failure on %s turn (model=%s, input=%r)",
                route, model, user_input[:100],
            )
            if voice_mode:
                return "Sorry — I ran into a problem on that one. I've logged it."
            return ("Something went wrong on my end — I've logged the details "
                    "and will look into it.")
```
(`model` and `voice_mode` are both in scope in `_think`. `logger.exception` records the active exception's type/message/traceback automatically.)

- [ ] **Step 5: Run tests to verify they pass**

Run: `python -m pytest tests/test_error_visibility.py -v`
Expected: PASS (3 tests).

- [ ] **Step 6: Commit**

```bash
git add core/brain_logging.py core/jarvis.py tests/test_error_visibility.py
git commit -m "fix(errors): log brain exceptions, return generic message instead of raw text

Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>"
```

---

### Task 2: scheduled `api_errors` reader

**Files:**
- Create: `core/api_error_monitor.py`
- Test: `tests/test_error_visibility.py` (append)

**Interfaces:**
- Consumes: `core.brain_logging.get_brain_logger` (Task 1); `memory.memory.get_connection`.
- Produces:
  - `core.api_error_monitor.check_once(high_water: int) -> tuple[int, int]` — returns `(new_count, new_high_water)`; logs one ERROR summary line to `jarvis.brain` when `new_count > 0`, silent otherwise.
  - `core.api_error_monitor.current_high_water() -> int` — `SELECT MAX(id)` (0 if empty), for loop init.
  - `async def start_monitor_loop(interval: int = 300) -> None` — inits high-water then ticks `check_once` forever, each tick wrapped so one failure can't kill the loop; `asyncio.CancelledError` propagates.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_error_visibility.py`:

```python
def _seed_api_errors_db(tmp_path, monkeypatch):
    """Point api_error_monitor at a temp jarvis.db with an api_errors table."""
    import core.api_error_monitor as mon
    db = tmp_path / "jarvis.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(mon, "get_connection", _conn)
    conn = _conn()
    conn.execute("""CREATE TABLE IF NOT EXISTS api_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
        error_type TEXT NOT NULL, model TEXT NOT NULL, detail TEXT DEFAULT '')""")
    conn.commit(); conn.close()
    return mon


def _insert_error(mon, error_type, model):
    conn = mon.get_connection()
    conn.execute("INSERT INTO api_errors (timestamp, error_type, model, detail) "
                 "VALUES ('2026-08-03T00:00:00Z', ?, ?, '')", (error_type, model))
    conn.commit(); conn.close()


def test_check_once_reports_and_advances(tmp_path, monkeypatch, brain_capture):
    mon = _seed_api_errors_db(tmp_path, monkeypatch)
    _insert_error(mon, "overloaded_error", "claude-opus-4-8")
    count, hw = mon.check_once(0)
    assert count == 1 and hw >= 1
    errs = [r for r in brain_capture.records if r.levelno == logging.ERROR]
    assert errs and "overloaded_error" in errs[-1].getMessage()
    assert "claude-opus-4-8" in errs[-1].getMessage()


def test_check_once_quiet_when_no_new_rows(tmp_path, monkeypatch, brain_capture):
    mon = _seed_api_errors_db(tmp_path, monkeypatch)
    _insert_error(mon, "APIError", "claude-sonnet-5")
    count1, hw1 = mon.check_once(0)
    before = len(brain_capture.records)
    count2, hw2 = mon.check_once(hw1)
    assert count2 == 0 and hw2 == hw1
    assert len(brain_capture.records) == before, "no new rows → no new log line"


def test_current_high_water_empty_is_zero(tmp_path, monkeypatch):
    mon = _seed_api_errors_db(tmp_path, monkeypatch)
    assert mon.current_high_water() == 0
    _insert_error(mon, "APIError", "m")
    assert mon.current_high_water() == 1


def test_api_errors_write_path_still_lands(tmp_path, monkeypatch):
    """(c) The api_errors write mechanism is unchanged and still records a row —
    exercises the REAL core.api_client._log_error against a temp DB."""
    import core.api_client as api
    db = tmp_path / "jarvis.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(api, "get_connection", _conn)
    api._log_error("APIError", "claude-opus-4-8", "boom detail")
    conn = _conn()
    rows = conn.execute("SELECT error_type, model FROM api_errors").fetchall()
    conn.close()
    assert len(rows) == 1 and rows[0]["error_type"] == "APIError"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_error_visibility.py -k "check_once or high_water or write_path" -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'core.api_error_monitor'`.

- [ ] **Step 3: Create `core/api_error_monitor.py`**

```python
"""Scheduled log-only reader for the api_errors table.

api_errors (written by core/api_client.py::_log_error) was writes-only — nothing
watched it, so a burst of API failures left no trace anyone would see. This periodic
reader logs a one-line ERROR summary to the shared jarvis.brain logger whenever new
rows appear. Log-only by design: voice/proactive alerting is deferred to item 25.

The high-water mark is initialized to MAX(id) at loop start and kept in memory (not
persisted): the goal is to stop FUTURE silence, not backfill history, so only errors
that occur after boot are surfaced. This is a deliberate tradeoff for scope."""
import asyncio
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection
from core.brain_logging import get_brain_logger

_DEFAULT_INTERVAL = 300  # seconds; API errors aren't urgent — 5 min is plenty


def current_high_water() -> int:
    try:
        conn = get_connection()
        row = conn.execute("SELECT MAX(id) FROM api_errors").fetchone()
        conn.close()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        return 0  # table may not exist yet; treat as empty


def check_once(high_water: int) -> tuple[int, int]:
    """Read api_errors rows with id > high_water. If any, log ONE ERROR summary and
    return (new_count, new_high_water). If none, stay silent and return (0, high_water)."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, error_type, model FROM api_errors WHERE id > ? ORDER BY id",
            (high_water,),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return 0, high_water
    new_high = rows[-1][0]
    latest_type, latest_model = rows[-1][1], rows[-1][2]
    get_brain_logger().error(
        "%d new API error(s) since last check; latest: %s (%s)",
        len(rows), latest_type, latest_model,
    )
    return len(rows), new_high


async def start_monitor_loop(interval: int = _DEFAULT_INTERVAL) -> None:
    """Entrypoint: init high-water to the current max id, then tick check_once forever.
    One tick failure never kills the loop; CancelledError propagates for clean shutdown."""
    high_water = current_high_water()
    print(f"🩺 API-error monitor running (tick every {interval}s, "
          f"high-water={high_water})")
    try:
        while True:
            try:
                _, high_water = check_once(high_water)
            except Exception as e:
                print(f"[api-error-monitor] tick error: {e}")
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        print("🩺 API-error monitor stopped")
        raise
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_error_visibility.py -v`
Expected: PASS (7 tests total in the file).

- [ ] **Step 5: Commit**

```bash
git add core/api_error_monitor.py tests/test_error_visibility.py
git commit -m "feat(errors): scheduled log-only reader for the api_errors table

Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>"
```

---

### Task 3: register the monitor in server startup + live verification

**Files:**
- Modify: `web/server.py` (lifespan startup, after the editor-context block ~line 676)

**Interfaces:**
- Consumes: `core.api_error_monitor.start_monitor_loop` (Task 2).

- [ ] **Step 1: Add the registration block**

In `web/server.py`, immediately after the `editor_task` try/except block (the one that
prints `"🧑‍💻 Editor context engine scheduled"`), insert:
```python
    # API-error monitor — log-only reader that surfaces new api_errors rows so the
    # table is no longer writes-only. No get_va: needs no voice assistant.
    api_error_task = None
    try:
        import core.api_error_monitor as api_error_monitor

        async def _api_error_runner():
            await api_error_monitor.start_monitor_loop(interval=300)

        api_error_task = asyncio.create_task(_api_error_runner())
        print("🩺 API-error monitor scheduled")
    except Exception as e:
        print(f"⚠️  API-error monitor failed to start: {e}")
```
Do NOT add a matching cancel in shutdown unless the sibling tasks (`proactive_task`,
`ambient_task`, `editor_task`) are explicitly cancelled there — match whatever those do.
Check: if they are cancelled on shutdown, cancel `api_error_task` the same way; if they are
left to be torn down with the loop, leave `api_error_task` the same.

- [ ] **Step 2: Verify the block matches sibling shutdown handling**

Run: `grep -n "ambient_task\|editor_task\|proactive_task\|api_error_task" web/server.py`
Expected: if the sibling `*_task` names appear again in a shutdown/cancel section, add
`api_error_task` there too (mirroring them). If they appear only at creation, no shutdown
edit is needed.

- [ ] **Step 3: Commit**

```bash
git add web/server.py
git commit -m "feat(errors): schedule the api_errors monitor in server startup

Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>"
```

- [ ] **Step 4: Live verification (do NOT import web.server in-process — it kills the live server)**

Restart and confirm the monitor is scheduled:
```bash
./jarvis_ctl.sh restart
sleep 4
lsof -ti :8000
curl -sS --max-time 8 http://127.0.0.1:8000/health
grep -c "API-error monitor scheduled" logs/jarvis.log 2>/dev/null || tail -30 logs/jarvis.log
```
Expected: new PID, `/health` → `{"status":"ok"}`, and the "🩺 API-error monitor scheduled"
startup line present (in `logs/jarvis.log` or the server's stdout log).

- [ ] **Step 5: Live end-to-end error-visibility check**

Insert a throwaway `api_errors` row into the LIVE db and confirm one tick would report it
(run `check_once` in a one-off process against the real db — this does NOT import web.server):
```bash
python - <<'PY'
import core.api_error_monitor as mon
from memory.memory import get_connection
c = get_connection()
c.execute("CREATE TABLE IF NOT EXISTS api_errors (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, error_type TEXT NOT NULL, model TEXT NOT NULL, detail TEXT DEFAULT '')")
c.execute("INSERT INTO api_errors (timestamp, error_type, model, detail) VALUES ('2026-08-03T00:00:00Z','SMOKE_TEST','claude-opus-4-8','')")
c.commit()
hw = c.execute("SELECT MAX(id) FROM api_errors").fetchone()[0]
c.close()
count, newhw = mon.check_once(hw - 1)   # pretend we were one behind
print("reported:", count, "->", newhw)
# cleanup the throwaway row
c = get_connection(); c.execute("DELETE FROM api_errors WHERE error_type='SMOKE_TEST'"); c.commit(); c.close()
PY
grep "SMOKE_TEST" logs/brain.log | tail -1
```
Expected: `reported: 1 -> <id>`, and a `logs/brain.log` ERROR line naming `SMOKE_TEST`.
Confirm the throwaway row was deleted (the script removes it).

---

## Self-Review

**Spec coverage:**
- Goal 1 (log real exception at ERROR w/ traceback + context; generic mode-specific message; no `str(e)`) → Task 1 ✓
- Logger mirrors `guardrails._make_logger` → Task 1 Step 3 ✓
- Goal 2 (scheduled reader, count/summary on new rows) → Task 2 ✓
- High-water = MAX(id) at start, in-memory, deliberate tradeoff → Task 2 `current_high_water` + `start_monitor_loop` ✓
- Each tick failure-isolated, CancelledError propagates → Task 2 `start_monitor_loop` ✓
- Log-only, no voice/throttle/env-var → nothing in any task adds these ✓
- Registration alongside proactive/ambient/editor → Task 3 ✓
- Test matrix (a) ERROR+traceback, (b) generic message, (c) api_errors row still lands, plus monitor new/quiet ticks → Tasks 1-2 ✓
- Live verification + /health → Task 3 Steps 4-5 ✓
- Found-not-fixed for other excepts → recorded in deliverable, not code ✓

**Placeholder scan:** none — all code blocks complete. Task 3 Step 1 has a conditional ("match sibling shutdown") that Step 2 resolves with a concrete grep, not a placeholder.

**Type consistency:** `check_once(high_water: int) -> tuple[int,int]`, `current_high_water() -> int`, `start_monitor_loop(interval:int=300)`, `get_brain_logger() -> Logger` — used identically across tasks. `get_connection` sourced from `memory.memory` in both api_client and monitor; monkeypatched at each module's namespace in tests.

## Out of scope / found-not-fixed candidates
Other broad excepts (e.g. `api_client._log_error` and `_record_usage` swallow-all, `_AccountedStream.__exit__`) are intentional accounting/audit guards; note, do not change.
