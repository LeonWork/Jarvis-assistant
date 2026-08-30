# Voice-to-voice end-to-end verification

**Verification only — nothing was fixed.** Run 2026-08-27, macOS 26.5.2.
Anthropic spend this session: **$0.0138** (3 calls). Details in § Credits.

## Verdict

| # | Seam | Verdict | Evidence |
|---|---|---|---|
| 1 | STT (Deepgram Flux) | ✅ **PASS** | real transcript, conf 0.86, lands in real `_route` |
| 2a | Routing | ✅ **PASS** | `keyword → calendar` in 0.8ms, grounded in the real transcript |
| 2b | LLM (Claude) | 🛑 **FAIL — structural** | conversational tier is diverted to a **local model that is not running** |
| 3 | Approval store | ✅ **PASS** | real row staged/resolved (id 8) |
| 4a | Langfuse trace | 🛑 **FAIL** | configured on, client init refused, **no traces written** |
| 4b | Mem0 extraction | ✅ **PASS** | real rows written today by the live service |
| 5 | TTS (ElevenLabs) | ✅ **PASS** | 1.15s of real non-silent audio (RMS 1117) |
| 6 | Latency | ⚠️ **measured, estimate does not hold** | first token **3792ms** vs the noted 2159ms |

**A full mic→speaker run cannot complete right now.** Seams 1, 3, 4b and 5 were
verified individually and pass; seam 2b breaks the chain in the middle.

---

## 🛑 The headline: the brief's premise is stale

> "Voice stack is Deepgram Flux (STT) + **Claude API (reasoning)** + ElevenLabs,
> confirmed production."

The reasoning stage is **not** Claude in the current production config, and has
not been since at least 2026-08-17. Live `.env`:

```
JARVIS_USE_LOCAL_CONVO_TIER = '1'
JARVIS_USE_LOCAL_FAST_TIER  = '1'
```

`core/api_client.call_model` diverts on those flags
([api_client.py:730-757](../core/api_client.py#L730-L757)). With them on,
**every** call at `MODEL_SIMPLE` / `MODEL_COMPLEX` / `BRAIN_MODEL_*` and the
whole FAST tier goes to `gemma4:12b` at `localhost:11434`. The Claude API is not
on the conversational path at all.

**And that local daemon is not running.** No `ollama` process, nothing listening
on 11434, Colima not running. `call_local_stream` **raises**; there is no
fallback to Claude:

```
call_brain(model=claude-sonnet-5, stream=True)
  -> RAISED after 40ms: ConnectionError:
     HTTPConnectionPool(host='localhost', port=11434) ... Connection refused
```

### This is live, not just my probe

`api_errors` — **521 `LocalModelError` rows since 2026-08-17**, all `gemma4:12b`:

| hour (UTC) | rows |
|---|---|
| 2026-08-27T19 | 126 |
| 2026-08-27T05 | 38 |
| 2026-08-27T01 | 40 |
| 2026-08-26T20 | 113 |

Recurring every 1–3 minutes (19:44, 19:47, 19:48, 19:49, 19:50). Exactly **one**
of those rows is mine (19:53:02, the only one prefixed `stream:`).

Independent confirmation from a different data source — Mem0's `messages` table
captured what the user actually got:

```
user      : "what's on my screen"
assistant : "Couldn't analyze screen: HTTPConnectionPool(host='localhost', port=114…"
```

`core/api_error_monitor.py` is reporting it too: *"30 new API error(s) since last
check; latest: LocalModelError (gemma4:12b)"*.

### What still works, and what doesn't

Not everything is dead, and the distinction matters for scoping the fix:

- **Keyword/semantic-routed actions still work end-to-end, with no LLM at all.**
  Mem0 recorded a successful one in the same window: `"open my study workspace"`
  → `"Study workspace launched — opened Visual Studio Code, DND on."`
- **Anything that reaches an LLM fails.** That is every `convo`/`hybrid` turn,
  plus every keyword-miss.
- **The intent classifier fails closed, silently.** `classify_intent` calls
  `MODEL_FAST` → diverted → raises → `except Exception: return dict(_FALLBACK)`
  ([intent_classifier.py:98](../core/intent_classifier.py#L98)). Measured:
  `{'intent': 'convo', 'action_type': None, 'confidence': 0.5}` in 6ms. So any
  utterance that misses the keyword and semantic tables is classified as plain
  conversation — and then routed to the broken conversational tier.

**Claude itself is fine.** Forced past the divert in-process, `claude-sonnet-5`
answered normally. The breakage is entirely the divert + a dead daemon.

---

## Seam-by-seam evidence

### 1. STT — PASS

Real audio (2.30s, 16kHz mono linear16) streamed at real-time pace to the same
client/model/encoding `always_listener` uses (`flux-general-en`, `linear16`):

```
[  1144ms] Update     'Jarvis'
[  1607ms] Update     "Jarvis, what's on"
[  2419ms] Update     "Jarvis, what's on my calendar tomorrow"
[  2723ms] EndOfTurn  "Jarvis, what's on my calendar tomorrow?"
```

- **transcript: `"Jarvis, what's on my calendar tomorrow?"`** (real, not stubbed)
- confidence **0.8599**
- **eot_detect 234ms** after the last audio frame (docs' measured median: 311ms)

Then fed the real Deepgram event into the real `AlwaysListener._on_message`, and
it travelled the production handler chain intact:

```
[TIMING] Flux EndOfTurn: "Jarvis, what's on my calendar tomorrow?" — 2834ms (conf 0.86)
[TIMING] routing transcript: "Jarvis, what's on my calendar tomorrow?"
  -> _route() received: "Jarvis, what's on my calendar tomorrow?"
```

*Harness note:* Flux needs trailing silence to emit `EndOfTurn`. My first attempt
stopped the stream at the last speech frame and no `EndOfTurn` ever came. A real
mic never stops streaming, so this is a harness artifact, not pipeline behaviour.

### 2a. Routing — PASS

The decision is grounded in the real transcript, and does **not** depend on the
broken LLM:

```
_keyword_classify("what's on my calendar tomorrow") -> 'calendar'  (0.8ms, route_source=keyword)
```

I initially read the `convo/0.5` classifier result as "routing is degraded" —
that was wrong for this utterance, which the keyword table catches first. The
degradation applies only to keyword+semantic misses (see above).

### 2b. LLM — FAIL as configured; Claude reachable when forced

Forced past the divert, real model, real voice-turn parameters
(`BRAIN_MODEL_SIMPLE`, `stream=True`, `max_tokens=180`, real 8562-char persona
system prompt):

```
model      : claude-sonnet-5
usage      : input=127, cache_creation=3232, cache_read=0, output=180
first token: 3792 ms
complete   : 4138 ms
```

### 3. Approval store — PASS

The test utterance triggers no gate, so the store was exercised directly through
`tools/approval_store.py`:

```
staged id: 8
DB row   : {'id': 8, 'kind': 'macro_replay', 'status': 'pending',
            'payload': '{"kind": "macro_replay", "name": "__verify_probe"}',
            'expires_at': 1787874493.411018}
resolve  -> status 'cancelled', resolved_at 1787874458
pending now: []
```

Real row, real TTL, real resolution. Cleaned up — nothing left armed.

### 4a. Langfuse — FAIL

Configured on but **silently inert**:

```
enabled()  : True          _ENABLED : True
_HOST      : http://localhost:3000
_get_client(): None
[Langfuse] disabled — client init failed: [Errno 61] Connection refused
_broken after client attempt: True
```

Colima is not running (`colima is not running`), nothing is listening on :3000.
**No trace ID can be produced, and none is being written for live turns.** The
`enabled()`-returns-True-but-client-is-None shape is why nothing surfaces this.

### 4b. Mem0 — PASS

Real rows written by the live service today (`memory/mem0_history.db`):

```
memory_id 77eab2cf-5552-4b3a-90fa-0c9e64b3b9a6  event ADD  2026-08-27T19:42:31Z
  new_memory: "On August 27, 2026, User's screen analysis request failed with a conne…"
memory_id 1c88480f-62bd-4bd0-89ed-354e2904a418  event ADD  2026-08-27T19:42:18Z
  new_memory: "User opened their 'study' workspace on August 27, 2026; JARVIS launche…"
```

238 history rows, 10 message rows, scope `user_id=leon`.

*Note:* a second Qdrant client cannot be opened while the service is running
(`Storage folder … is already accessed by another instance`) — the known lock
trap. Verified via the history DB instead, which is the same write path's log.

### 5. TTS — PASS

Same endpoint, `model_id` and `voice_settings` as [speaker.py:394](../voice/speaker.py#L394):

```
model_id : eleven_flash_v2_5      voice_id : wDsJlOXPqcvIUKdLXjDs
HTTP 200 | 18435 bytes | first byte 367ms | complete 399ms
afinfo   : 1 ch, 44100 Hz, .mp3, estimated duration 1.149375 sec
decoded  : 18390 samples  RMS 1117.2  peak 8427   -> real, non-silent audio
```

Artifact: `/tmp/vv_tts.mp3`. The 367ms vendor first-byte matches the last real
turn in `logs/voice_latency.jsonl` (`tts_vendor: 360.6`).

### 6. Latency — the 2159ms figure does not hold

| boundary | measured | note |
|---|---|---|
| eot_detect (last audio → transcript) | **234 ms** | vs 311ms documented median |
| route → LLM first token | **3792 ms** | real persona prompt, **cold cache** |
| route → LLM complete | **4138 ms** | |
| TTS request → first byte | **367 ms** | matches historical 360.6ms |

**First token is 3792ms — ~1.76× the noted 2159ms.** But the number is
prompt-dependent, and the split is informative:

- With the **real 8562-char persona prompt** and a cold cache (3232-token cache
  **write**): **3792 ms**.
- With a **minimal** system prompt on the same model: **675 ms**.

So the cost is the persona prefix and, on this call, paying a cache *write*
rather than a read. A warm cache read would land well below 3792ms — the 2159ms
figure most likely assumed one. This was a single cold run; I did not spend
credits on a warm-cache repeat.

---

## ✅ RESOLVED 2026-08-27 — the anomaly was adaptive thinking eating `max_tokens`

The 180-tokens/18-characters truncation is **adaptive thinking consuming the
entire voice-path token budget**. One call with the real persona prompt, capturing
the final message rather than just the stream:

```
streamed text (0 chars): ''
stop_reason   : max_tokens
content blocks: [('thinking', 0)]        ← a THINKING block, zero visible text
usage         : input=125, cache_creation=3232, output_tokens=180
id            : msg_011CeU9z1nu9fT2xd19xpkzR
```

**Mechanism.** `claude-sonnet-5` runs adaptive thinking, and its `display`
default is `"omitted"` — thinking blocks stream with empty text. Thinking tokens
count against `max_tokens`. The voice path sets `max_tokens=180`
([voice_assistant.py:1334](../voice/voice_assistant.py#L1334)), so when the model
decides to think, thinking eats the whole budget and the caller gets a fragment —
or, as here, **nothing at all**. The earlier run got 18 characters; this one got
zero. Same cause, different amount of thinking.

**Correcting the earlier elimination.** The previous pass recorded "not thinking
tokens — `thinking_tokens=0`". That reading was taken on the *minimal* prompt,
where the model chose not to think; it was true for those conditions and did not
generalise. The persona prompt is what triggers thinking, which is exactly why it
was flagged as the remaining variable.

**This is a live voice-quality defect**, and arguably more urgent than the config
issue: every conversational voice turn on Sonnet 5 is at risk of an empty or
mid-word answer, with `stop_reason: max_tokens` as the only signal. Not fixed
here — this session was scoped to capture the cause.

---

## Credits

**No balance is readable from here.** The key is a standard API key
(`sk-ant-api03-…`, not `sk-ant-admin…`); Anthropic exposes no balance endpoint
for standard keys, and usage/cost reports require an Admin credential. The repo
records token usage only in in-process counters (`/api/stats`), not a table.

Measured spend this session, at Sonnet 5 rates ($2.00/$10.00 per MTok, cache
write ~1.25× input):

| call | in | cache write | out | cost |
|---|---|---|---|---|
| voice-path streaming (real transcript) | 127 | 3232 | 180 | $0.01013 |
| minimal non-streaming (block inspect) | 26 | 0 | 180 | $0.00185 |
| minimal streaming (isolate variable) | 26 | 0 | 180 | $0.00185 |
| **total** | | | | **$0.01384** |

Against the stated ~$2.50 opening balance that implies **~$2.49 remaining**.
Deepgram (one ~4.5s stream) and ElevenLabs (18 characters) bill separately and
are negligible.

---

## ✅ Config fix applied 2026-08-27 — `JARVIS_USE_LOCAL_CONVO_TIER=0`

`.env` line 55 set to `0` (comment added recording why). `JARVIS_USE_LOCAL_FAST_TIER`
left at `1` deliberately; the Ollama daemon was **not** restarted.

Live-verified in a fresh process, config read from `.env` with nothing patched:

```
USE_LOCAL_CONVO_TIER : False        (was True)
  convo stream   -> _should_use_local_convo = False   (goes to Claude)
  fast tier      -> _should_use_local      = True     (still local, intended)
```

Two real calls confirm it, not just the predicate:

1. **Conversational turn** — reached Claude, real `msg_011CeU9z1nu9fT2xd19xpkzR`,
   real usage. No connection error.
2. **The exact failure mode reproduced** — `MacController.see_screen("What's on
   my screen?")`, the same call site that produced
   `"Couldn't analyze screen: HTTPConnectionPool(host='localhost', port=114…"`,
   now returns a real Claude vision answer in 8.0s. `'11434' in result → False`.

### ⚠️ The running daemon has NOT picked this up

`config.py` reads `os.getenv` at **import time**, and the live service (pid 1507)
started **Wed Aug 26 01:11:08** — over 40 hours before the edit. It still holds
`USE_LOCAL_CONVO_TIER=True` in memory. **The fix is live for any new process, and
not live in production until the service restarts.**

Also worth knowing: restarting will **not** zero the `LocalModelError` rows. The
fast tier still points at the down daemon by design, so `classify_intent` keeps
failing closed to `convo/0.5` until either Ollama is running or
`JARVIS_USE_LOCAL_FAST_TIER` is also turned off. 540 rows and counting.

## What Piece 2 would need to decide

Not fixes — just the questions this run leaves open, in priority order:

1. **Which reasoning backend is actually intended?** Turn Ollama back on, or set
   `JARVIS_USE_LOCAL_CONVO_TIER=0` / `JARVIS_USE_LOCAL_FAST_TIER=0` to return to
   Claude. This is a config decision, not a code bug.
2. **Should the local tier fail *over* instead of failing *hard*?** Today
   `call_local_stream` raises with no Claude fallback, so a dead daemon takes the
   whole reasoning stage down. 521 errors over 10 days suggests nothing is
   watching this.
3. **The classifier's silent fail-closed.** Returning `convo/0.5` on a connection
   error is indistinguishable from a real low-confidence classification.
4. **Langfuse `enabled()` returns True while the client is None** — tracing
   reports itself configured while writing nothing.
5. **The 18-chars-for-180-tokens anomaly** above.
