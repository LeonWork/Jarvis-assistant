# HUD Local-Model Unload Control Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a button to the Jarvis HUD's SYSTEM panel that immediately unloads the resident Ollama model, reclaiming ~8 GB of wired RAM on a 16 GB Mac.

**Architecture:** A framework-free `core/local_model.py` wraps Ollama's native `/api/ps` (list resident models) and `/api/generate` with `keep_alive: 0` (its documented unload). `web/server.py` surfaces resident-model state through the existing `/api/stats` payload that SystemPanel already polls every 5s, and adds one `POST /api/local_model/unload`. The HUD renders a row under the RAM bar that exists only while a model is resident.

**Tech Stack:** Python 3.13 / FastAPI / `requests` (backend), React + TypeScript + Vite (HUD), pytest.

## Global Constraints

- Spec: `docs/superpowers/specs/2026-08-17-hud-local-model-unload-design.md`.
- Semantics are **"free RAM now", not a sleep mode.** Do not touch the mic, Deepgram, `AlwaysListener`, or `OLLAMA_KEEP_ALIVE`. Jarvis stays fully live after an unload; the next turn transparently reloads.
- **Never fake success.** A failed or refused unload must be reported. Do not optimistically clear the UI row.
- Ollama's native endpoints live at the **host root**, not under the `/v1` OpenAI-compatible prefix that `config.LOCAL_MODEL_BASE_URL` points at (`http://localhost:11434/v1`). Derive the host by stripping `/v1`; do not add a second config entry that could drift.
- `gb` is `size / 1024**3` rounded to 1dp, matching the existing `ram_used_gb` computation in `/api/stats`.
- HTTP client is `requests` (the convention in `core/api_client.py`), not `httpx`, for the new module.
- Auth needs no per-endpoint work: the `_http_token_guard` middleware already gates every path except `/health`.
- Python venv is `./.venv`. Run tests as `./.venv/bin/python -m pytest`.
- `web/frontend/dist` is **committed build output**. Frontend changes ship as source + rebuilt bundle.

---

### Task 1: `core/local_model.py` — Ollama introspection and unload

**Files:**
- Create: `core/local_model.py`
- Test: `tests/test_local_model.py`

**Interfaces:**
- Consumes: `config.LOCAL_MODEL_BASE_URL` (existing, `str`).
- Produces:
  - `list_loaded() -> list[dict]` — each dict is `{"name": str, "gb": float, "expires_at": str | None}`. Returns `[]` when Ollama is unreachable or nothing is resident.
  - `unload(model: str) -> bool` — `True` on success, `False` on any failure.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_local_model.py`:

```python
"""Ollama resident-model introspection and unload.

The load-bearing behaviour is honesty: an unreachable Ollama must read as
"nothing to free", and a failed unload must report False rather than letting
the UI claim it freed 8 GB it did not free.

Offline: `requests` is stubbed throughout.
"""

import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from core import local_model as LM


class _Resp:
    def __init__(self, payload=None, raise_for_status=False):
        self._payload = payload
        self._raise = raise_for_status

    def raise_for_status(self):
        if self._raise:
            raise RuntimeError("500")

    def json(self):
        return self._payload


_PS_ONE = {"models": [{
    "name": "gemma4:12b",
    "model": "gemma4:12b",
    "size": 8047254567,
    "size_vram": 8047254567,
    "expires_at": "2026-08-17T13:54:38.251884-06:00",
}]}


# ── host derivation ──────────────────────────────────────────

def test_host_strips_the_v1_openai_prefix(monkeypatch):
    """Native /api/* lives at the host root, not under /v1."""
    monkeypatch.setattr(LM, "LOCAL_MODEL_BASE_URL", "http://localhost:11434/v1")
    assert LM._host() == "http://localhost:11434"


def test_host_tolerates_a_base_url_without_v1(monkeypatch):
    monkeypatch.setattr(LM, "LOCAL_MODEL_BASE_URL", "http://localhost:11434/")
    assert LM._host() == "http://localhost:11434"


# ── list_loaded ──────────────────────────────────────────────

def test_list_loaded_parses_a_resident_model(monkeypatch):
    monkeypatch.setattr(LM.requests, "get", lambda *a, **k: _Resp(_PS_ONE))

    out = LM.list_loaded()

    assert out == [{
        "name": "gemma4:12b",
        "gb": 7.5,
        "expires_at": "2026-08-17T13:54:38.251884-06:00",
    }]


def test_list_loaded_empty_when_nothing_resident(monkeypatch):
    monkeypatch.setattr(LM.requests, "get", lambda *a, **k: _Resp({"models": []}))

    assert LM.list_loaded() == []


def test_list_loaded_empty_when_ollama_unreachable(monkeypatch):
    def _boom(*a, **k):
        raise ConnectionError("refused")

    monkeypatch.setattr(LM.requests, "get", _boom)

    assert LM.list_loaded() == []


def test_list_loaded_empty_on_malformed_payload(monkeypatch):
    monkeypatch.setattr(LM.requests, "get", lambda *a, **k: _Resp({"unexpected": 1}))

    assert LM.list_loaded() == []


def test_list_loaded_falls_back_to_the_model_key(monkeypatch):
    payload = {"models": [{"model": "qwen3.5:9b", "size": 1073741824}]}
    monkeypatch.setattr(LM.requests, "get", lambda *a, **k: _Resp(payload))

    out = LM.list_loaded()

    assert out == [{"name": "qwen3.5:9b", "gb": 1.0, "expires_at": None}]


# ── unload ───────────────────────────────────────────────────

def test_unload_posts_keep_alive_zero(monkeypatch):
    seen = {}

    def _post(url, json=None, timeout=None):
        seen.update({"url": url, "json": json})
        return _Resp({})

    monkeypatch.setattr(LM.requests, "post", _post)

    assert LM.unload("gemma4:12b") is True
    assert seen["url"].endswith("/api/generate")
    assert seen["json"] == {"model": "gemma4:12b", "keep_alive": 0}


def test_unload_reports_failure_rather_than_lying(monkeypatch):
    def _boom(*a, **k):
        raise ConnectionError("refused")

    monkeypatch.setattr(LM.requests, "post", _boom)

    assert LM.unload("gemma4:12b") is False


def test_unload_reports_failure_on_http_error(monkeypatch):
    monkeypatch.setattr(
        LM.requests, "post", lambda *a, **k: _Resp({}, raise_for_status=True)
    )

    assert LM.unload("gemma4:12b") is False
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `./.venv/bin/python -m pytest tests/test_local_model.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'core.local_model'`

- [ ] **Step 3: Write the implementation**

Create `core/local_model.py`:

```python
"""Ollama resident-model introspection and on-demand unload.

Deliberately framework-free — knows nothing about FastAPI or the HUD — so it
unit-tests against a stubbed `requests` and can be called from anywhere.

The native Ollama endpoints (/api/ps, /api/generate) live at the HOST ROOT, not
under the /v1 OpenAI-compatible prefix that LOCAL_MODEL_BASE_URL points at. The
host is derived by stripping that suffix rather than adding a second config
entry, which could silently drift out of sync with the first.
"""

import requests

from config.config import LOCAL_MODEL_BASE_URL

_TIMEOUT = 5.0


def _host() -> str:
    base = LOCAL_MODEL_BASE_URL.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base.rstrip("/")


def list_loaded() -> list[dict]:
    """Models currently resident in Ollama.

    Returns [] when Ollama is unreachable. Conflating "down" with "nothing
    loaded" is deliberate: both mean there is no RAM here to reclaim, and the
    UI hides the row either way.
    """
    try:
        r = requests.get(f"{_host()}/api/ps", timeout=_TIMEOUT)
        r.raise_for_status()
        models = r.json().get("models") or []
    except Exception:
        return []

    out = []
    for m in models:
        name = m.get("name") or m.get("model")
        if not name:
            continue
        out.append({
            "name": name,
            "gb": round((m.get("size") or 0) / 1024 ** 3, 1),
            "expires_at": m.get("expires_at"),
        })
    return out


def unload(model: str) -> bool:
    """Evict `model` from memory now.

    Ollama's documented unload is a generate call with keep_alive=0. Returns
    False on any failure — the caller must surface that rather than claim the
    memory was freed.
    """
    try:
        r = requests.post(
            f"{_host()}/api/generate",
            json={"model": model, "keep_alive": 0},
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        return True
    except Exception:
        return False
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/bin/python -m pytest tests/test_local_model.py -q`
Expected: PASS (10 tests)

- [ ] **Step 5: Commit**

```bash
git add core/local_model.py
git add tests/test_local_model.py
git commit -m "feat(local-model): Ollama resident-model introspection and unload"
```

---

### Task 2: Server — expose resident state and the unload endpoint

**Files:**
- Modify: `web/server.py` (three edits: in-flight counter, `/api/stats` field, new endpoint)
- Test: `tests/test_local_model_endpoint.py`

**Interfaces:**
- Consumes: `core.local_model.list_loaded()`, `core.local_model.unload(name)` from Task 1.
- Produces:
  - `/api/stats` gains `"local_model": {"name": str, "gb": float, "expires_at": str | None} | None`.
  - `POST /api/local_model/unload` returns `{"ok": bool, "unloaded": list[str], "failed": list[str], "reason": str | None}`.
  - Module-level `_LOCAL_TURN = {"active": 0}` guard dict.

- [ ] **Step 1: Add the in-flight counter and wrap the local-tier call**

In `web/server.py`, near the other module-level mutable caches (`_weather_cache`, `_last_jarvis_broadcast`), add:

```python
# Local-tier generation guard. Ollama exposes no "currently generating" signal,
# so the server owns it: /api/local_model/unload refuses while this is non-zero
# rather than yanking the model out from under a reply in progress. A dict (not
# a bare int) so the nested websocket handler can mutate it without `global`.
_LOCAL_TURN = {"active": 0}
```

Then find the local convo tier call in `websocket_endpoint` (search for `_stream_local_convo, api_msgs, system,`). It currently reads:

```python
                            try:
                                response, model_used = await asyncio.to_thread(
                                    _stream_local_convo, api_msgs, system,
                                    primary_model, tools_list, research, _msg_id,
                                )
                                conversation.add_assistant_message(response)
                                local_convo_done = True
```

Change to:

```python
                            try:
                                _LOCAL_TURN["active"] += 1
                                try:
                                    response, model_used = await asyncio.to_thread(
                                        _stream_local_convo, api_msgs, system,
                                        primary_model, tools_list, research, _msg_id,
                                    )
                                finally:
                                    # finally, not a trailing decrement: a failed
                                    # turn must not leave the flag stuck set, which
                                    # would disable the unload button permanently.
                                    _LOCAL_TURN["active"] -= 1
                                conversation.add_assistant_message(response)
                                local_convo_done = True
```

- [ ] **Step 2: Add the `/api/stats` field**

In `get_stats()`, immediately before `tok = get_token_stats()`, add:

```python
    # Resident local model (drives the HUD's MODEL row + FREE button). Cheap
    # localhost call; list_loaded() already swallows an unreachable Ollama.
    from core.local_model import list_loaded as _list_loaded
    _loaded = await loop.run_in_executor(None, _list_loaded)
```

Then in the returned dict, immediately after the `"disk_percent": disk_pct,` line, add:

```python
        "local_model": _loaded[0] if _loaded else None,
```

- [ ] **Step 3: Add the unload endpoint**

In `web/server.py`, immediately after the `get_stats()` function's closing brace (before `@app.get("/api/automations")`), add:

```python
@app.post("/api/local_model/unload")
async def unload_local_model():
    """Free the RAM held by the resident local model, on demand.

    Narrow by design: unloading does NOT put Jarvis to sleep. The mic, alerts
    and chat stay live; the next turn transparently reloads at a ~15s cost.
    See docs/superpowers/specs/2026-08-17-hud-local-model-unload-design.md.
    """
    from core.local_model import list_loaded, unload

    if _LOCAL_TURN["active"] > 0:
        return {"ok": False, "unloaded": [], "failed": [],
                "reason": "busy"}

    loop = asyncio.get_event_loop()
    loaded = await loop.run_in_executor(None, list_loaded)
    if not loaded:
        return {"ok": True, "unloaded": [], "failed": [], "reason": "idle"}

    freed, failed = [], []
    for m in loaded:
        if await loop.run_in_executor(None, unload, m["name"]):
            freed.append(m["name"])
        else:
            failed.append(m["name"])

    return {"ok": not failed, "unloaded": freed, "failed": failed,
            "reason": None if not failed else "failed"}
```

- [ ] **Step 4: Write the failing endpoint tests**

Create `tests/test_local_model_endpoint.py`:

```python
"""POST /api/local_model/unload — the refusal and honesty paths.

The endpoint's job is not to unload (core.local_model does that); it is to
refuse at the right moment and to report failure truthfully.

Offline: core.local_model is stubbed; no server process is started.

Driven with asyncio.run() rather than @pytest.mark.asyncio deliberately —
pytest-asyncio is NOT a dependency of this repo (verified) and this handful of
coroutine calls does not justify adding one.
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))


@pytest.fixture
def srv(monkeypatch):
    """Import the server module without starting it, with Ollama stubbed."""
    import web.server as S
    S._LOCAL_TURN["active"] = 0
    return S


def _stub(monkeypatch, loaded, unload_ok=True):
    import core.local_model as LM
    monkeypatch.setattr(LM, "list_loaded", lambda: loaded)
    monkeypatch.setattr(LM, "unload", lambda name: unload_ok)


def test_refuses_while_a_local_turn_is_generating(srv, monkeypatch):
    _stub(monkeypatch, [{"name": "gemma4:12b", "gb": 7.5, "expires_at": None}])
    srv._LOCAL_TURN["active"] = 1

    out = asyncio.run(srv.unload_local_model())

    assert out["ok"] is False
    assert out["reason"] == "busy"
    assert out["unloaded"] == []


def test_idle_when_nothing_is_resident(srv, monkeypatch):
    _stub(monkeypatch, [])

    out = asyncio.run(srv.unload_local_model())

    assert out["ok"] is True
    assert out["reason"] == "idle"


def test_unloads_the_resident_model(srv, monkeypatch):
    _stub(monkeypatch, [{"name": "gemma4:12b", "gb": 7.5, "expires_at": None}])

    out = asyncio.run(srv.unload_local_model())

    assert out["ok"] is True
    assert out["unloaded"] == ["gemma4:12b"]
    assert out["failed"] == []


def test_reports_failure_rather_than_claiming_success(srv, monkeypatch):
    _stub(monkeypatch, [{"name": "gemma4:12b", "gb": 7.5, "expires_at": None}],
          unload_ok=False)

    out = asyncio.run(srv.unload_local_model())

    assert out["ok"] is False
    assert out["failed"] == ["gemma4:12b"]
    assert out["unloaded"] == []


def test_in_flight_counter_starts_at_zero(srv):
    """A stuck counter would disable the button permanently."""
    assert srv._LOCAL_TURN["active"] == 0
```

**Note on importing `web.server`:** `reference_restart_gotchas` records that importing `web.server` can kill a *running* server. That applies to importing it in an ad-hoc script against the live process. Verify this holds under pytest by running the test file alone first (Step 5). If the live server dies, drop the `srv` fixture's import and instead extract the endpoint body into a plain helper `_unload_local_model_impl()` in `web/server.py`, importing only that. Do not skip these tests.

- [ ] **Step 5: Run the endpoint tests to verify they fail, and check the server survives**

```bash
curl -s -m 5 http://localhost:8000/health          # note the result
./.venv/bin/python -m pytest tests/test_local_model_endpoint.py -q
curl -s -m 5 http://localhost:8000/health          # must still be {"status":"ok"}
```
Expected: tests FAIL (`AttributeError: module 'web.server' has no attribute '_LOCAL_TURN'` before Step 1–3 are applied; if applied, they pass). Server must still be healthy.

- [ ] **Step 6: Run the full suite**

Run: `./.venv/bin/python -m pytest tests/ -q`
Expected: PASS — 763 existing + 10 (Task 1) + 5 (Task 2) = 778

- [ ] **Step 7: Restart and verify the live endpoint**

```bash
./jarvis_ctl.sh restart
sleep 12
curl -s -m 10 http://localhost:8000/health
curl -s -m 10 http://localhost:8000/api/stats | ./.venv/bin/python -c "import sys,json;print(json.load(sys.stdin)['local_model'])"
```
Expected: `{"status":"ok"}`, then either `None` (nothing resident) or a dict with `name`/`gb`/`expires_at`.

- [ ] **Step 8: Commit**

```bash
git add web/server.py
git add tests/test_local_model_endpoint.py
git commit -m "feat(hud): expose resident local model and an unload endpoint"
```

---

### Task 3: HUD — MODEL row with FREE button

**Files:**
- Modify: `web/frontend/src/components/Dashboard.tsx`
- Modify: `web/frontend/src/styles.css`
- Rebuild: `web/frontend/dist` (committed build output)

**Interfaces:**
- Consumes: `/api/stats` `local_model` field and `POST /api/local_model/unload` from Task 2.
- Produces: no exports consumed by later tasks (terminal task).

- [ ] **Step 1: Extend the `Stats` type**

In `web/frontend/src/components/Dashboard.tsx`, in the `type Stats = {` block, add after `session_cost?: number;`:

```ts
  local_model?: { name: string; gb: number; expires_at?: string | null } | null;
```

- [ ] **Step 2: Add the `ModelRow` component**

In the same file, immediately before `export function SystemPanel()`, add:

```tsx
// Resident local model + on-demand unload. The row exists ONLY while a model is
// loaded, so there is never a dead button; after a successful unload the next
// /api/stats poll drops local_model to null and the row removes itself.
function ModelRow({ m }: { m: NonNullable<Stats["local_model"]> }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const free = async () => {
    setBusy(true);
    setErr(null);
    try {
      const r = await fetch("/api/local_model/unload", { method: "POST" });
      const j = await r.json();
      // Never optimistically clear the row — if the unload did not happen, say so.
      if (!j.ok) setErr(j.reason === "busy" ? "BUSY" : "FAILED");
    } catch {
      setErr("FAILED");
    }
    setBusy(false);
  };

  const auto = m.expires_at
    ? new Date(m.expires_at).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      })
    : null;

  return (
    <div className="stat-row">
      <span className="stat-label">MODEL</span>
      <span className="stat-val wide">
        {m.name} · {m.gb} GB{auto ? ` · auto ${auto}` : ""}
      </span>
      <button className="model-free" onClick={free} disabled={busy}>
        {busy ? "…" : err ?? "FREE"}
      </button>
    </div>
  );
}
```

- [ ] **Step 3: Render it under the RAM bar**

In `SystemPanel`, change:

```tsx
      <Bar label="RAM" pct={s?.ram_percent} warn={90} />
      <Bar label="DISK" pct={s?.disk_percent} warn={90} />
```

to:

```tsx
      <Bar label="RAM" pct={s?.ram_percent} warn={90} />
      {s?.local_model ? <ModelRow m={s.local_model} /> : null}
      <Bar label="DISK" pct={s?.disk_percent} warn={90} />
```

- [ ] **Step 4: Add the button style**

In `web/frontend/src/styles.css`, immediately after the `.stat-val.wide` rule, add:

```css
.model-free {
  background: transparent;
  border: 1px solid var(--cyan-dim);
  color: var(--cyan);
  font: inherit;
  font-size: 10px;
  letter-spacing: 1px;
  padding: 1px 6px;
  cursor: pointer;
}
.model-free:hover:not(:disabled) { background: var(--cyan-dim); color: #000; }
.model-free:disabled { opacity: 0.5; cursor: default; }
```

- [ ] **Step 5: Build the bundle**

```bash
cd web/frontend && npm run build
```
Expected: Vite writes `web/frontend/dist/index.html` and `dist/assets/*`. No TypeScript errors.

- [ ] **Step 6: Restart and verify live**

```bash
./jarvis_ctl.sh restart
sleep 12
curl -s -m 10 http://localhost:8000/health
```

Then in the browser HUD, with a model resident (send Jarvis one message first to load it):

1. Confirm the SYSTEM panel shows `MODEL  gemma4:12b · 7.5 GB · auto HH:MM  [FREE]` under the RAM bar.
2. Note the RAM bar percentage.
3. Press FREE.
4. Confirm in a terminal: `ollama ps` reports no resident model, and `curl -s http://localhost:11434/api/ps` returns `{"models":[]}`.
5. Confirm the MODEL row disappears within ~5s (next poll) and the RAM bar drops.
6. Send Jarvis another message; confirm it answers (reload works) and the row reappears.

- [ ] **Step 7: Commit**

```bash
git add web/frontend/src/components/Dashboard.tsx
git add web/frontend/src/styles.css
git add web/frontend/dist
git commit -m "feat(hud): MODEL row with on-demand FREE button in SYSTEM panel"
git push origin main
```

---

## Self-Review Notes

**Spec coverage:** `core/local_model.py` → Task 1. `/api/stats` field + unload endpoint + in-flight guard → Task 2. SystemPanel row under the RAM bar → Task 3. Error handling (busy / failed / idle) → Task 2 Steps 3–4 and Task 3 Step 2. Testing → Task 1 Step 1, Task 2 Step 4, Task 3 Step 6. Out-of-scope items are restated in Global Constraints.

**Known risk carried into execution:** Task 2's tests import `web.server`, which `reference_restart_gotchas` warns can kill a live server. Task 2 Step 5 checks `/health` on both sides of the test run and gives a concrete fallback (extract the endpoint body into a plain helper and import only that) rather than skipping the tests.

**Caught in self-review:** the endpoint tests were first written with
`@pytest.mark.asyncio`. `pytest-asyncio` is **not** installed in `.venv` and the
repo has zero existing async tests, so those tests would not have run. Rewritten
to drive the coroutines with `asyncio.run()`; no new dependency.

**Verified against live state before writing:** Ollama `/api/ps` returns `name`/`size`/`size_vram`/`expires_at` (8047254567 bytes for gemma4:12b → 7.5 GB); `web/frontend/package.json` build script is `vite build`; `web/frontend/node_modules` is present; `.stat-row`/`.stat-label`/`.stat-val.wide`/`--cyan`/`--cyan-dim` all exist in `styles.css`.
