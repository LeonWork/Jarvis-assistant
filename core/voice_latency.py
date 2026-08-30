"""
VOICE-TO-VOICE LATENCY INSTRUMENTATION

One TurnTimer per spoken turn, stamped at the five points that actually cost
time. The point of this module is that every latency claim about the voice
pipeline should come from a measured turn, not from a vendor's published number
or a sum of component specs.

The breakdown it produces:

    last_voiced ──┬── eot_detect ──► final    (STT decides the words are done)
                  │                    │
                  │                    ├── eot_wait ──► route  (silence timer!)
                  │                                       │
                  │                                       ├── llm ──► first token
                  │                                                    │
                  │                                                    ├── tts_ttfa ──► AUDIO
                  └────────────────── voice_to_voice ──────────────────────────┘

`voice_to_voice` is the only number a human actually feels: from the moment you
stop talking to the moment Jarvis starts talking. Everything else is a component
that explains it.

The one to watch is `eot_wait`. Routing today is triggered exclusively by
Deepgram's UtteranceEnd event (always_listener._on_utterance_end), which fires
`utterance_end_ms` after speech stops — currently 1600ms. That dead air is pure
latency: the transcript is already sitting in _pending_transcript, and we are
just waiting on a silence timer to be sure the sentence is over. Any voice-to-
voice target below ~1.6s is unreachable while that is true, which is the whole
argument for a model-native end-of-turn model (Deepgram Flux) over a fixed
silence threshold.

Design notes:
  • Module-level "current turn" rather than a timer object threaded through the
    call graph. There is exactly one turn in flight at a time (the VA has a
    `processing` busy-guard), and this keeps the 20+ speaker.speak() call sites
    in voice_assistant.py untouched.
  • Every entry point is exception-safe and no-ops when disabled or when marks
    arrive out of order. Instrumentation must never be able to break the voice
    pipeline — a missing timestamp is worth strictly less than a working Jarvis.
  • Kill-switch: JARVIS_VOICE_LATENCY=0. Default on; the cost is a few time.time()
    calls and one appended JSONL line per turn.
"""

import json
import os
import threading
import time
from pathlib import Path

_LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "voice_latency.jsonl"

# Marks in canonical order. A turn need not have all of them (a Mac-TTS fallback
# turn has no llm_first_token, an interrupted turn has no tts_first_audio); the
# summary simply omits any span whose endpoints are missing.
_MARKS = (
    "last_voiced",       # mic loop: last frame that carried the user's voice
    "final",             # Deepgram delivered the final transcript
    "route",             # UtteranceEnd fired; the turn actually begins
    "llm_first_token",   # first token out of Claude
    "first_sound",       # ANY audio reaches the ear (a filler ack, usually)
    "tts_request",       # TTS HTTP request opened
    "tts_first_byte",    # first byte back from the TTS vendor
    "tts_first_audio",   # the ANSWER starts playing           ← Jarvis answers
)

# tts_first_byte and tts_first_audio are deliberately separate marks. The player
# is not fed on the vendor's first byte — speaker._stream_via_stdin buffers until
# _STREAM_BUFFER_BYTES (3200) have accumulated before it starts playback. Collapsing
# the two would bill our own buffering to the vendor, and the whole point of the
# ElevenLabs-vs-Cartesia benchmark is to not do that: `tts_vendor` is the number
# that is actually the vendor's fault, and `tts_buffer` is the number that is ours.
# first_sound and voice_to_voice are kept strictly separate and BOTH are reported.
# A filler ack makes Jarvis audible in ~700ms while the real answer is still ~3.8s
# away, and it would be trivially dishonest to quote the ack as "voice-to-voice".
# first_sound = when he makes a noise. voice_to_voice = when he actually answers.
_SPANS = (
    ("eot_detect",     "last_voiced",     "final"),
    ("eot_wait",       "final",           "route"),
    ("llm",            "route",           "llm_first_token"),
    ("tts_vendor",     "tts_request",     "tts_first_byte"),
    ("tts_buffer",     "tts_first_byte",  "tts_first_audio"),
    ("tts_ttfa",       "tts_request",     "tts_first_audio"),
    ("first_sound",    "last_voiced",     "first_sound"),
    ("voice_to_voice", "last_voiced",     "tts_first_audio"),
)


def enabled() -> bool:
    return os.getenv("JARVIS_VOICE_LATENCY", "1").strip().lower() not in ("0", "false", "no")


class TurnTimer:
    __slots__ = ("transcript", "provider", "stamps", "_lock", "_done")

    def __init__(self, transcript: str = "", provider: str = ""):
        self.transcript = (transcript or "")[:120]
        self.provider = provider
        self.stamps: dict[str, float] = {}
        self._lock = threading.Lock()
        self._done = False

    def mark(self, name: str, when: float | None = None) -> None:
        """Record a mark. First write wins — a turn's first audio byte is the one
        that matters, and re-marking on later chunks would silently inflate TTFA."""
        if name not in _MARKS:
            return
        with self._lock:
            if name not in self.stamps:
                self.stamps[name] = when if when is not None else time.time()

    def summary(self) -> dict:
        """Spans in ms, omitting any whose endpoints weren't both recorded."""
        out: dict = {}
        for label, a, b in _SPANS:
            ta, tb = self.stamps.get(a), self.stamps.get(b)
            if ta and tb and tb >= ta:
                out[label] = round((tb - ta) * 1000.0, 1)
        return out


_current: TurnTimer | None = None
_current_lock = threading.Lock()


def begin(transcript: str = "", provider: str = "", last_voiced: float | None = None) -> None:
    """Open a new turn, discarding any previous one that never finished (an
    interrupted or discarded utterance leaves a dangling timer; that's fine —
    it just never gets written)."""
    global _current
    if not enabled():
        return
    t = TurnTimer(transcript, provider)
    if last_voiced:
        t.mark("last_voiced", last_voiced)
    with _current_lock:
        _current = t


def mark(name: str, when: float | None = None) -> None:
    if not enabled():
        return
    with _current_lock:
        t = _current
    if t is not None:
        try:
            t.mark(name, when)
        except Exception:
            pass


def current() -> TurnTimer | None:
    with _current_lock:
        return _current


def finish() -> dict:
    """Close the turn, print the breakdown, append it to the JSONL. Returns the
    span dict (empty if disabled / nothing to report)."""
    global _current
    if not enabled():
        return {}
    with _current_lock:
        t, _current = _current, None
    if t is None or t._done:
        return {}
    t._done = True

    spans = t.summary()
    if not spans:
        return {}

    vtv = spans.get("voice_to_voice")
    headline = f"{vtv:.0f}ms" if vtv is not None else "incomplete"
    detail = "  ".join(f"{k}={v:.0f}" for k, v in spans.items() if k != "voice_to_voice")
    print(f"[TIMING VTV] voice-to-voice={headline}  ({detail})  tts={t.provider}")

    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _LOG_PATH.open("a") as fh:
            fh.write(json.dumps({
                "ts": round(time.time(), 3),
                "transcript": t.transcript,
                "tts_provider": t.provider,
                **spans,
            }) + "\n")
    except Exception as e:            # never let logging break a turn
        print(f"[TIMING] could not write latency log: {e}")

    return spans
