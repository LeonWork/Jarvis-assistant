# Speaker ID — status, and the correction that matters

**Date:** 2026-07-13
**Status:** BLOCKED on account provisioning (a human step). No code written — see why below.

## The correction

Foundation queue #4 listed "Moonshine speaker-ID (Picovoice unblock)" — integrating
**Moonshine Voice** as a no-account-gate replacement for Picovoice Eagle, with
SpeechBrain ECAPA-TDNN as a documented fallback.

**Moonshine cannot do this.** Moonshine (Useful Sensors) is a **speech-to-text**
model — an efficient Whisper alternative for edge devices. It is not a speaker
identification model. Its own model card is explicit: speaker classification and
diarization are things it *might* be fine-tuned toward and have "not been robustly
evaluated," not capabilities it ships.

Speaker ID (*who* is talking) and ASR (*what* they said) are different tasks with
different model families. Swapping Eagle for Moonshine would be a category error —
it would silently produce no speaker identification at all.

So the real choice was always **Picovoice Eagle vs. SpeechBrain ECAPA-TDNN**, and
"Moonshine as the preferred path with SpeechBrain as fallback" was never a real
option. Recording this so it does not get planned again.

## Why no code was written

Leon chose to pursue Eagle via the custom-domain-email workaround rather than
substitute SpeechBrain. Eagle needs a Picovoice `ACCESS_KEY` from the console, and
the console rejects personal Gmail addresses — it requires a company domain.

That is an **account-provisioning blocker, not an engineering one**. It cannot be
cleared from this side: it needs a domain Leon owns, his Cloudflare account, and
his signature on a Picovoice signup. Writing an Eagle integration now would mean
shipping code that has never once been executed against the real SDK — untested
speculative code is worse than no code, and it would rot before the key arrives.

## The unblock (Leon's steps)

1. **Own a domain** (any registrar; you likely already have one).
2. **Cloudflare Email Routing** — add the domain to Cloudflare, enable *Email →
   Email Routing*, create a custom address (e.g. `leon@yourdomain.com`) forwarding
   to `leosikb@gmail.com`. Free tier is sufficient. Requires pointing the domain's
   MX records at Cloudflare, which the dashboard does for you.
3. **Picovoice Console** — sign up at `console.picovoice.ai` with the custom
   address. Copy the `AccessKey`.
4. **Drop it in `.env`:**
   ```
   PICOVOICE_ACCESS_KEY=...
   ```
   (`.env` is gitignored; note it must end with a newline — appending to a file
   without one silently corrupts the previous key. This bit us this session.)

Then say so, and the integration is a contained piece of work.

## Integration shape (for when the key lands)

- `pip install pveagle` — Eagle ships both an **enroller** and a **recognizer**.
- **Enrollment is a one-time flow:** Leon speaks until `enroll_percentage` hits
  100, producing a speaker profile blob to persist (e.g. `cache/speaker_profiles/`).
- **Recognition** runs per audio frame and returns a per-profile score, so it fits
  the existing mic loop the same way Silero does: `always_listener._mic_loop`
  already reads 1024-sample (64ms) frames and already calls into
  `silero_vad.is_speech(data)` on the barge-in path. Eagle would sit alongside it.
- Natural home: a `voice/speaker_id.py` mirroring `voice/silero_vad.py` — a small
  module with a kill-switch (`JARVIS_SPEAKER_ID`), a lazy-loaded model, and a
  `identify(frame) -> str | None` that degrades to `None` (unknown) on any failure,
  exactly as `silero_vad.is_speech()` returns `None` when unavailable.
- The obvious first use is the **proximity/wake gate**: today a non-wake utterance
  is admitted on RMS alone (`PROXIMITY_THRESHOLD`). "Is this Leon?" is a far better
  gate than "is this loud?" — and this session demonstrated the need live: a video
  playing near the mic produced a stream of 8–27s Flux turns, and only the proximity
  and wake-word guards kept them out.

## Fallback, if Eagle stays blocked

**SpeechBrain ECAPA-TDNN** (`speechbrain/spkrec-ecapa-voxceleb`): no account gate,
runs locally on the torch already installed for Silero, and is the standard open
speaker-verification model. Same `voice/speaker_id.py` shape; only the model behind
`identify()` changes. Slower and heavier than Eagle, but unblocked *today* — this is
the path to take if the domain-email route turns into a chore.
