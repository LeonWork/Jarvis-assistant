# Voice-path thinking / truncation — findings + fix

**Fixed 2026-08-27.** Follows [voice-e2e-verification.md](voice-e2e-verification.md),
which identified the cause. Tests: **1068 passed, 1 skipped** (9 new).
Anthropic spend this session: **$0.0111** (3 calls). Balance in § Credits.

## TL;DR

Adaptive thinking is **on by default** on Sonnet 5, is billed against the same
`max_tokens` ceiling as the answer, and streams as **empty text**. The voice
path's `max_tokens=180` was being spent reasoning invisibly.

Fixed by passing `thinking: {"type": "disabled"}` on the voice/persona
conversational paths. Verified on the real path: **stop_reason `max_tokens` →
`end_turn`, 0 visible characters → 214**, and first-token latency **3792ms →
1487ms**.

---

## Findings

### 1. Thinking can be disabled outright on Sonnet 5 — no effort gate

Checked against the bundled `claude-api` skill docs (not memory). The Sonnet 5
migration section states it directly:

> "manual extended thinking is removed (adaptive or disabled only, **adaptive is
> the default**)" … "To turn thinking off entirely, set
> `thinking: {type: "disabled"}`"

The parameter is `thinking` on the Messages request. Two documented silent
defaults are exactly this bug:

> **"Silent default change: adaptive thinking on when `thinking` is omitted"** —
> "`max_tokens` is a hard limit on total output (thinking + response text), so a
> workload that ran thinking-off on Sonnet 4.6 by omission may now truncate."
>
> **"Silent default change: `thinking.display` defaults to `"omitted"`"** — "With
> the default, `thinking` blocks stream with empty text - to a streaming UI this
> looks like a long pause before output."

`budget_tokens` is **removed** on Sonnet 5 (400s), so budgeting thinking is not
an option — disable or adaptive, nothing in between.

⚠️ **One caveat worth carrying:** the effort gate on disabled thinking ("`high`
or below", else 400) is **Opus 5 only**. Sonnet 5 has no such restriction. If
`BRAIN_MODEL_SIMPLE` ever moves to Opus 5, re-check before reusing `THINKING_OFF`
— this is recorded in the constant's docstring.

### 2. Call-site audit — 1334 was **not** the only one

Only **Sonnet 5** thinks by default. Opus 4.8 (`MODEL_COMPLEX`) runs *without*
thinking unless asked, and Haiku 4.5 (`MODEL_FAST`) predates it. So the affected
surface is "on `MODEL_SIMPLE`/`BRAIN_MODEL_SIMPLE` **and** capped tightly".

Persona conversational paths — **all fixed**:

| site | cap | note |
|---|---|---|
| `voice_assistant.py:1334` | 180, streaming | the confirmed failure |
| `voice_assistant.py:4186` | 180 (default arg), non-streaming | `_claude_response` — same persona prompt, identical latent bug |
| `core/jarvis.py:103` | **150** in `voice_mode` | tighter still; also `get_jarvis_system_prompt`, a *different* persona accessor, which is why a `conversation.get_system_prompt` grep alone would miss it |
| `core/jarvis.py:135` | 1024, same voice turn | search follow-up — no truncation risk, but the same latency budget |

Chat paths deliberately **left thinking on** (1024-token caps leave room, and no
latency target): `core/jarvis.py` non-voice, `web/server.py:2352`.

⚠️ **Wider latent class — reported, NOT fixed** (outside this brief's scope).
Same hazard, non-voice, all on Sonnet 5 with caps too small to hold reasoning
plus an answer:

| site | cap | likely symptom |
|---|---|---|
| `tools/computer_use_control.py:386` | **30** | essentially cannot return anything |
| `tools/imessage.py:729` | 100 | |
| `tools/instagram.py:313` | 100 | |
| `agents/mac_agent.py:390` | 100 | |
| `tools/accessibility_control.py:1010` | 250 | **JSON planner** — a truncated reply fails `json.loads`, and `perform_action` then falls back to the vision model loop |
| `agents/control_agent.py:697` | 250 | |
| `agents/mac_controller.py:137` | 256 | |
| `tools/mac_automations.py:1363` | 400 | |

The `accessibility_control` one is the most consequential: it degrades silently
into an expensive vision fallback rather than erroring.

### 3. The persona prompt is not what *triggers* thinking — it changes the *amount*

The prior session's working theory was "the persona prompt triggers thinking".
One call, holding the user message constant and varying only the system prompt
(the earlier comparison had used a different question, so it was confounded):

```
minimal system prompt (28 chars), same question "what's on my calendar tomorrow"
  blocks      : [('thinking', 0), ('text', 180)]      ← thinking block IS present
  stop_reason : end_turn
  usage       : out=76   (well under the 180 cap)
```

**Thinking happens either way.** With a small prompt it is cheap and the answer
fits; with the 8560-char persona prompt it consumes all 180 tokens. So the
theory needed correcting: adaptive thinking is *always on*, and its spend scales
with prompt and task.

That correction is what rules out the obvious workaround. **Raising `max_tokens`
would not have been a fix** — thinking spend is unbounded relative to any cap you
pick, so a larger cap only makes truncation rarer, not absent, while paying for
invisible latency on every turn.

---

## Fix

Implemented at the seam, matching the repo's existing "divert in `call_model`,
not at call sites" pattern:

- `core/api_client.py` — `call_claude` and `call_model` take a `thinking`
  parameter, forwarded verbatim into the request `kwargs` (shared by the
  streaming and non-streaming paths). Omitted when `None`, so callers that want
  thinking keep the API's own default rather than one this repo invented.
- `THINKING_OFF = {"type": "disabled"}` — a named, greppable constant carrying
  the full rationale and the Opus 5 effort-gate caveat.
- Applied at the four persona voice call sites above.

`max_tokens` was **not** raised anywhere.

---

## Real-state verification

Original failure conditions reproduced exactly — real persona prompt, cold
cache, `BRAIN_MODEL_SIMPLE`, `stream=True`, `max_tokens=180` — with
`thinking=THINKING_OFF` the only change:

```
streamed text (214 chars):
  "Let me check.\n\nI don't actually have calendar access active in this session,
   sir — I can't pull tomorrow's events right now. Worth double-checking the
   Calendar app directly, or try again and I'll take another look."

stop_reason : end_turn                    (was max_tokens)
blocks      : [('text', 214)]             (was [('thinking', 0)])
usage       : in=125 cache_w=3232 out=68  (was out=180 — the whole cap)
```

Complete, non-empty, in persona. Not merely `stop_reason != max_tokens`.

### Latency — thinking was the cost, not the cache write

The brief asked whether the 3792ms cold-cache first-token figure was thinking or
cache-write. A second run immediately after separates them:

| run | thinking | cache | **first token** | complete |
|---|---|---|---|---|
| before (prior session) | adaptive (default) | cold, write 3232 | **3792 ms** | 4138 ms |
| after, cold | disabled | cold, write 3232 | **1487 ms** | 3135 ms |
| after, warm | disabled | warm, read 3232 | **1613 ms** | 2811 ms |

**Cold vs warm is within noise (1487 vs 1613ms), so the cache write was never a
meaningful contributor.** The full 2305ms improvement is attributable to
disabling thinking.

The remaining ~1.5s is the model's baseline time-to-first-token on a ~3.2k-token
prompt. **Sub-700ms voice-to-voice remains out of reach on this model** — this
fix removes an unnecessary ~2.3s, it does not reach the target. That is
consistent with the earlier finding that first token is ~56% of a turn.

---

## Credits

| call | purpose | cost |
|---|---|---|
| minimal-prompt comparison | finding 3 (in=32, out=76) | $0.00082 |
| verification, cold cache | fix + latency (in=125, cache_w=3232, out=68) | $0.00901 |
| verification, warm cache | isolate cache cost (cache_r=3232, out=35) | $0.00125 |
| **session total** | | **$0.0111** |

Cumulative across the three sessions ≈ **$0.043**; **~$2.46 remaining** of the
~$2.50 opening balance. Still computed from token usage — the key is a standard
`sk-ant-api03-…` key and Anthropic exposes no balance endpoint for it.

## Not done here

- The wider latent class in finding 2 (8 non-voice sites on Sonnet 5 with tight
  caps). One-line each, same fix; `accessibility_control.py:1010` is the one
  worth doing first.
- The running service still needs a restart to pick this up, same as the config
  change — `config.py` and module imports are read once at start, and pid 1507
  predates both edits.
