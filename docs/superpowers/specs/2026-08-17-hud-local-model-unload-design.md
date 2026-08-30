# HUD control to unload the local model

**Date:** 2026-08-17
**Status:** Design approved, not yet implemented

## Problem

The local conversational tier (shipped e47ebac, extended c9d543c) runs
`gemma4:12b` through Ollama. Measured on Leon's 16 GB Mac while the model was
resident:

| | |
|---|---|
| `llama-server` RSS | 6.51 GB |
| Ollama-reported model size | 8.0 GB, 100% GPU |
| Wired (unpageable) | 9.80 GB |
| Compressor | 2.60 GB |
| Free | 0.07 GB |
| Swap used | 6.99 GB of 8.19 GB (85%) |

The next-largest process on the machine was VS Code at 0.30 GB. The model is
essentially the entire anomaly.

The reason it hurts disproportionately: on Apple Silicon the GPU shares system
RAM, so a model loaded "100% GPU" is **wired** — macOS cannot page it out or
compress it under any amount of pressure. One model holds 61% of total RAM in
the one form the OS cannot reclaim, and everything else is forced into swap.

Ollama already auto-unloads five minutes after the last turn. So the value of a
manual control is not the reclaim itself — it is reclaiming *now*, without
waiting, and without wondering whether something re-triggered the timer.

## Decision: "Free RAM now", not a sleep mode

Three semantics were considered:

1. **Free RAM now (chosen)** — unload the model, leave Jarvis fully live.
2. **Sleep Jarvis** — also stop the always-listening mic; explicit wake required.
3. **Free RAM + pause listening, auto-wake on typed input.**

Chosen (1). The complaint is RAM, and the model is ~100% of the RAM anomaly;
the mic/Deepgram drain has never been measured as a problem, so designing
around it is speculative. More importantly, (2) and (3) introduce a **mode**.
A mode you can forget you are in silently stops Jarvis from hearing you — a
worse and much less legible failure than high RAM. (1) has no state to get
stuck in: press it, memory returns, the next message transparently reloads at
a ~15s cost.

## Architecture

Three pieces, each independently testable.

### 1. `core/local_model.py` (new)

Knows nothing about FastAPI or the HUD. Two functions:

- `list_loaded() -> list[dict]` — wraps Ollama `GET /api/ps`. Returns name,
  byte size, and `expires_at` per resident model.
- `unload(model: str) -> bool` — `POST /api/generate` with `{"keep_alive": 0}`,
  Ollama's documented unload.

Derives the Ollama host from the existing `config.LOCAL_MODEL_BASE_URL`
(`http://localhost:11434/v1`) rather than hardcoding a port. Note that the
native endpoints live at the host root, not under the `/v1` OpenAI-compatible
prefix, so the `/v1` suffix must be stripped.

Verified available (live, read-only): `/api/ps` returns `name`, `size`
(8047254567 for gemma4:12b), `size_vram`, and `expires_at`.

### 2. Server (`web/server.py`)

Two touches:

- **Fold loaded-model state into `/api/stats`** as `local_model: {name, gb,
  expires_at} | null`. SystemPanel already polls this endpoint every 5s, so
  this adds no new polling loop. `gb` is `size / 1024**3` (so gemma4's
  8047254567 bytes renders as 7.5), matching how the panel's existing
  `ram_used_gb` / `ram_total_gb` fields are computed.
- **`POST /api/local_model/unload`** — one new endpoint. Auth needs no work:
  the `_http_token_guard` middleware already gates every path except `/health`.

### 3. HUD (`web/frontend/src/components/Dashboard.tsx`)

A row in `SystemPanel`, directly beneath the existing RAM bar (which already
carries `warn={90}` and so is already red at the moment this problem shows up).

## UI behavior

The row exists **only when a model is actually loaded**. Shape:

```
MODEL  gemma4:12b · 7.5 GB · auto 13:54   [FREE]
```

When nothing is resident the row vanishes entirely — no dead button. This also
makes the panel answer "is the model eating my RAM right now?" at a glance,
which today requires running `ollama ps` in a terminal.

## Error handling

- **Unload while a local turn is generating:** the endpoint refuses rather than
  yanking the model mid-reply. The UI surfaces the refusal. Ollama exposes no
  "currently generating" signal, so the server owns this: a module-level
  in-flight counter in `web/server.py`, incremented and decremented around the
  `asyncio.to_thread(_stream_local_convo, ...)` call in a `try/finally` so a
  failed turn cannot leave the flag stuck set (which would permanently disable
  the button).
- **Ollama unreachable, or unload fails:** the button reports the failure. It
  does **not** optimistically clear the row and claim the memory was freed.
  Same principle as the search backend work in c9d543c: never fake success,
  because a false "freed" is worse than a visible failure.
- **Local tier disabled / nothing loaded:** row absent, endpoint returns a
  no-op result rather than an error.

## Testing

- Unit tests for `core/local_model.py` against a stubbed HTTP layer: model
  loaded, none loaded, Ollama unreachable, malformed response.
- Endpoint test for the in-flight refusal path.
- Live verification: press the button, confirm `/api/ps` goes empty and the
  HUD RAM bar drops.

## Out of scope

- Sleep mode / any mic or Deepgram change.
- An auto-unload timer. Ollama's 5-minute keep-alive already does this, and a
  second timer would fight it. Shortening it is an `OLLAMA_KEEP_ALIVE` env
  change, not code.
- A model picker or any change to which model the convo tier uses.

## Shipping note

`web/frontend/dist` is committed build output, so this ships as a source change
**plus** a rebuilt bundle — the same workflow as the streaming HUD work in
e47ebac.
