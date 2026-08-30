# Pipecat adoption — assessment, not a plan

**Date:** 2026-07-13
**Status:** NOT ADOPTED. Decision deferred to a future session. No code was written.
**Recommendation: don't adopt.** Not now, and probably not for this codebase.

## Why this document exists

Foundation queue #4 was framed as "migrate the voice pipeline to Pipecat v1.4."
That framing was wrong in a way worth recording:

- **Pipecat was never in this codebase.** Zero references, nothing installed. The
  only mention anywhere was one line in a previous spec listing it as future work.
  So it was never a *migration* — it would be a from-scratch adoption of a new
  framework, replacing ~243KB of bespoke, working voice code.
- The latest release is **1.5.0**, not 1.4.

The session went ahead and did the *actual* work the target implied (Deepgram Flux,
TTS latency, filler ACKs) directly, without the framework. This document records
what adopting Pipecat would have cost and bought, so the question can be answered
later on evidence rather than re-litigated from the same wrong premise.

## What Pipecat would buy

- A maintained, off-the-shelf pipeline abstraction (frames, transports, processors)
  with first-class services for Deepgram, ElevenLabs, Cartesia, Silero, and others.
- Turn-taking, interruption handling, and VAD as framework concerns rather than
  bespoke ones.
- A large community and rapid vendor support — new STT/TTS vendors land as
  `Service` classes rather than as hand-rolled HTTP.
- Pipecat Flows (in-core as of 1.5.0) for structured dialogue.

That is a real list. If Jarvis's voice stack were greenfield, Pipecat would be a
sound default.

## What adopting it would cost

It is not greenfield. The bespoke pipeline encodes a lot of hard-won, *specific*
behaviour that a generic framework does not have and would not obviously preserve:

| Behaviour | Where | Why it exists |
|---|---|---|
| Echo-peak learning + armed barge-in gate | `always_listener.py` (`GRACE_FRAMES`, `_echo_peak`, `_barge_gate`) | Jarvis's own TTS leaks into an open-speaker mic at RMS 180–540. A fixed threshold makes him cut *himself* off. The gate is learned per-playback and monotonic. |
| Silero speech confirmation over an RMS pre-gate | `always_listener.py:390`, `silero_vad.py` | So loud non-speech (TV, music, a clap) cannot barge in. Falls back to pure RMS when the VAD is unavailable. |
| Cough detection window | `tools/cough_detector.py`, `_delayed_stop` | A cough was firing barge-in and killing playback. There is a 1.6s confirm window with soft-pause/resume. |
| Pre-roll ring buffer + replay | `always_listener.py` (`_pre_roll`) | The first word of a barge-in was being lost; the buffer is replayed into STT once barge-in is confirmed. |
| Proximity gate | `PROXIMITY_THRESHOLD` | Background conversation must not be routed as a command. Verified live this session: a TV playing near the mic produced 8–27s Flux turns and **zero** of them routed. |
| 1011 reconnect / send-failure storm handling | `_send_failures`, `_on_close` | Three separate commits (`9805532`, `9a97bc2`, `7db89f6`) to get right. |
| `do_not_disturb` / `quiet_mode` gentle-dip semantics | `soft_pause(gentle=…)` | In focus mode Jarvis dips rather than stops, so talking near him doesn't feel like he's cutting out. |

Every one of these is a bug that was found *in Leon's actual room, with Leon's
actual speakers*. A framework migration puts all of them back on the table at once.

## The decisive argument

**The framework was never the bottleneck.** This session measured the pipeline
end-to-end and the cost structure was:

```
end-of-turn (silence timer)   ~1600ms   → fixed by Deepgram Flux        (-1289ms)
LLM first token                2159ms   → the dominant cost, untouched by any framework
TTS time-to-first-audio        ~380ms   → fixed by streaming sentence 1 (-144ms)
```

Pipecat addresses **none** of these. Flux was a config + integration change inside
the existing pipeline. The TTS win was a bug in our own code (`_fetch_el_chunk`
drained the whole response before playing a byte). The LLM — now 56% of a spoken
turn — is a Claude latency question, not a pipeline-architecture question.

Adopting Pipecat would have been a large, risky rewrite that improved none of the
three numbers that actually matter, while endangering seven behaviours that took
months to get right.

## When to revisit

Genuinely reconsider if **any** of these become true:

1. **Multi-transport becomes a requirement** — WebRTC, telephony, or a second
   client where a hand-rolled transport layer stops being tenable.
2. **Vendor churn accelerates** — if swapping STT/TTS vendors becomes routine, the
   `Service` abstraction starts paying for itself. (This session swapped both and it
   was cheap, so: not yet.)
3. **Speculative/eager turn handling gets built.** Flux emits `EagerEndOfTurn` /
   `TurnResumed`, which would let Claude start speculatively and be cancelled if the
   user resumes — the only real lever left against the 2159ms LLM cost. That is a
   genuinely hard concurrency problem (a cancelled speculative turn **must not have
   already sent an email** — it interacts directly with the FIDES taint layer and
   approval gates), and it is the one place where a mature framework's turn model
   might actually beat rolling our own.

Point 3 is the strongest future case, and it is worth noting that it is *also*
implementable directly against the Flux events we now receive.

## Bottom line

Do the work the framework would have been a vehicle for; don't take on the vehicle.
The measured wins this session (−1289ms end-of-turn, −144ms TTS, filler ACKs) were
all achieved without it, and the remaining win (speculative LLM start) is available
from the Flux events already flowing into `always_listener._on_message`.
