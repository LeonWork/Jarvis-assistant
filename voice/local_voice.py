"""Fully-local voice pipeline primitives (Voice Session B v2).

Runs INSIDE .venv-voice (torch-free, ONNX-only). Imports nothing from the main
app — in particular no config.config, no anthropic — so this module structurally
cannot make an LLM/API call. The pipeline is:

    mic ──▶ Silero VAD (is_speech) ──▶ Moonshine base (STT) ──▶ [LLM, elsewhere]
                     │
                     └──▶ smart-turn-v3 (end-of-turn: COMPLETE vs INCOMPLETE)
    [LLM text] ──▶ Kokoro-82M (TTS) ──▶ speaker

Providers replaced vs the previous pipeline:
    Deepgram streaming STT  ->  Moonshine base (useful-moonshine-onnx, MIT)
    ElevenLabs TTS          ->  Kokoro-82M (kokoro-onnx MIT / weights Apache-2.0)
    (VAD-timeout end-of-turn) -> Pipecat smart-turn-v3 ONNX (BSD-2), semantic

All CPU/ONNX. No paid service, no network at inference time (models are cached
locally; Moonshine base auto-caches under ~/.cache/huggingface on first load).
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import numpy as np

# ── Model locations ───────────────────────────────────────────
KOKORO_DIR = Path(
    os.getenv("JARVIS_KOKORO_DIR", Path.home() / "Library" / "Caches" / "jarvis" / "kokoro")
)
KOKORO_MODEL = KOKORO_DIR / "kokoro-v1.0.onnx"
KOKORO_VOICES = KOKORO_DIR / "voices-v1.0.bin"

MOONSHINE_MODEL = os.getenv("JARVIS_MOONSHINE_MODEL", "moonshine/base")  # base tier
STT_RATE = 16_000   # Moonshine + smart-turn both want 16 kHz mono
TTS_RATE = 24_000   # Kokoro native output rate

# Jarvis persona: a British male voice ("sir"). bm_george reads calm/measured.
KOKORO_VOICE = os.getenv("JARVIS_KOKORO_VOICE", "bm_george")
KOKORO_LANG = os.getenv("JARVIS_KOKORO_LANG", "en-gb")


def _to_float32_mono(audio: np.ndarray) -> np.ndarray:
    """Coerce int16/float PCM (any shape) to mono float32 in [-1, 1]."""
    a = np.asarray(audio)
    if a.ndim > 1:
        a = a.mean(axis=1)
    if a.dtype == np.int16:
        a = a.astype(np.float32) / 32768.0
    else:
        a = a.astype(np.float32)
    return a


# ── Greedy-decode repetition guard ────────────────────────────
#
# Moonshine's generate() is greedy argmax with a fixed max_len=192 and NO
# anti-repetition. On short or acoustically-ambiguous real speech the decoder
# can fall into a fixed point and emit the same token (or a short token cycle)
# until it hits the 192 cap — the live symptom was
#   "what day is it it's it's it's it's…"  /  "no no no no…"
# Empirically ~7% of short real-speech windows loop this way (Moonshine base).
#
# Two independent guards, applied at our boundary (we never patch the package):
#   1. _decode_max_len — duration-scaled cap so a loop can only run a handful of
#      tokens past the real speech, not to 192 (also a latency win on the loop).
#   2. _strip_repetition_loop — detect a consecutive cyclic run (period 1..6,
#      >=4 repeats) and truncate it to a single occurrence, so the transcript is
#      clean even when the loop began before the cap bit.

# Worst-case clean speech measured ~8.9 tokens/sec (short windows, inflated by
# fixed start/eos overhead); 15 tok/s + a 16-token floor clears that with wide
# margin and never truncates genuine speech. 192 stays the absolute ceiling.
_TOK_PER_SEC = 15.0
_LEN_FLOOR = 16
_LEN_CEIL = 192


def _decode_max_len(seconds: float) -> int:
    """Duration-scaled token budget for generate(). Generous enough that real
    speech is never truncated; tight enough that a runaway loop is bounded."""
    return max(_LEN_FLOOR, min(_LEN_CEIL, int(seconds * _TOK_PER_SEC) + _LEN_FLOOR))


def _strip_repetition_loop(
    token_ids: list[int], *, min_reps: int = 4, max_period: int = 6
) -> list[int]:
    """Truncate a greedy-decode repetition loop to a single occurrence.

    Scans for the earliest position where a block of period p in 1..max_period
    repeats >= min_reps times consecutively, and cuts to keep exactly one copy
    of that block plus everything before it. min_reps=4 is above any plausible
    real-speech repetition, and keeping one copy means a false trigger can only
    dedupe a genuine repeat — never delete distinct content.
    """
    ids = list(token_ids)
    n = len(ids)
    for i in range(n):
        for p in range(1, max_period + 1):
            if i + p * min_reps > n:
                continue
            block = ids[i:i + p]
            reps = 1
            j = i + p
            while j + p <= n and ids[j:j + p] == block:
                reps += 1
                j += p
            if reps >= min_reps:
                return ids[:i + p]
    return ids


# ── STT: Moonshine base ───────────────────────────────────────

class MoonshineSTT:
    """Batch STT over a finished utterance. Moonshine is a short-form model
    (best on <~30s segments), which fits the VAD/turn-segmented flow: transcribe
    once per completed turn rather than streaming word-by-word like Deepgram."""

    def __init__(self, model_name: str = MOONSHINE_MODEL):
        self.model_name = model_name
        # transcribe() lazily loads + caches the ONNX weights on first call; keep
        # a handle so we can warm it explicitly (see warm()).
        from moonshine_onnx import MoonshineOnnxModel, load_tokenizer
        self._MoonshineOnnxModel = MoonshineOnnxModel
        self._load_tokenizer = load_tokenizer
        self._model = None
        self._tokenizer = None

    def warm(self) -> None:
        if self._model is None:
            self._model = self._MoonshineOnnxModel(model_name=self.model_name)
            self._tokenizer = self._load_tokenizer()

    def transcribe(self, audio: np.ndarray, rate: int = STT_RATE) -> str:
        """audio: mono PCM (int16 or float) at `rate`. Returns transcript text."""
        self.warm()
        a = _to_float32_mono(audio)
        if rate != STT_RATE:
            import soxr
            a = soxr.resample(a, rate, STT_RATE)
        seconds = len(a) / STT_RATE
        tokens = self._model.generate(
            a[np.newaxis, :].astype(np.float32), max_len=_decode_max_len(seconds)
        )
        # Guard against greedy repetition loops before decoding to text.
        tokens = [_strip_repetition_loop(tokens[0])]
        text = self._tokenizer.decode_batch(tokens)[0]
        return text.strip()


# ── TTS: Kokoro-82M ───────────────────────────────────────────

class KokoroTTS:
    def __init__(
        self,
        model_path: Path = KOKORO_MODEL,
        voices_path: Path = KOKORO_VOICES,
        voice: str = KOKORO_VOICE,
        lang: str = KOKORO_LANG,
    ):
        if not Path(model_path).exists() or not Path(voices_path).exists():
            raise FileNotFoundError(
                f"Kokoro weights missing under {KOKORO_DIR}. Fetch kokoro-v1.0.onnx "
                f"and voices-v1.0.bin (see requirements-voice.txt)."
            )
        from kokoro_onnx import Kokoro
        self._kokoro = Kokoro(str(model_path), str(voices_path))
        self.voice = voice
        self.lang = lang

    def synthesize(self, text: str, speed: float = 1.0) -> tuple[np.ndarray, int]:
        """Return (float32 mono samples, sample_rate=24000)."""
        samples, rate = self._kokoro.create(text, voice=self.voice, speed=speed, lang=self.lang)
        return np.asarray(samples, dtype=np.float32), rate

    def to_wav(self, text: str, path: str | Path, speed: float = 1.0) -> Path:
        import soundfile as sf
        samples, rate = self.synthesize(text, speed=speed)
        sf.write(str(path), samples, rate)
        return Path(path)


# ── End-of-turn: Pipecat smart-turn-v3 (ONNX) ─────────────────

class SmartTurn:
    """Semantic end-of-turn detector. Unlike a fixed VAD-silence timeout, the
    model judges whether an utterance is *grammatically/semantically* finished,
    so a mid-sentence pause ("I was thinking that…") stays INCOMPLETE while a
    finished thought ("What time is it?") reads COMPLETE."""

    def __init__(self, sample_rate: int = STT_RATE, stop_secs: float = 0.2):
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import (
            LocalSmartTurnAnalyzerV3,
        )
        from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
        self._analyzer = LocalSmartTurnAnalyzerV3(
            sample_rate=sample_rate,
            params=SmartTurnParams(stop_secs=stop_secs),
        )
        self.sample_rate = sample_rate

    def classify(self, audio: np.ndarray, rate: int = STT_RATE) -> dict:
        """Direct model judgement on a finished speech segment.

        Returns {'complete': bool, 'probability': float, 'infer_ms': float}.
        `probability` is P(complete); >0.5 => COMPLETE.
        """
        a = _to_float32_mono(audio)
        if rate != self.sample_rate:
            import soxr
            a = soxr.resample(a, rate, self.sample_rate)
        t0 = time.perf_counter()
        result = self._analyzer._predict_endpoint(a)
        infer_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "complete": bool(result["prediction"] == 1),
            "probability": float(result["probability"]),
            "infer_ms": infer_ms,
        }


# ── VAD: Silero (produces the is_speech flags the turn detector consumes) ──

class SileroVAD:
    """Thin wrapper over Pipecat's bundled Silero ONNX VAD. Reports per-frame
    speech probability so the caller can segment utterances and feed is_speech
    into a streaming turn analyzer."""

    def __init__(self, sample_rate: int = STT_RATE):
        from pipecat.audio.vad.silero import SileroVADAnalyzer
        from pipecat.audio.vad.vad_analyzer import VADParams
        self._vad = SileroVADAnalyzer(sample_rate=sample_rate, params=VADParams())
        # The analyzer sets its internal rate lazily; force it now so
        # num_frames_required() reports the right window (512 @ 16k, not 256).
        self._vad.set_sample_rate(sample_rate)
        self.sample_rate = sample_rate
        self.frame_samples = self._vad.num_frames_required()

    def speech_prob(self, frame_int16: np.ndarray) -> float:
        """frame_int16: exactly num_frames_required() int16 samples."""
        buf = np.asarray(frame_int16, dtype=np.int16).tobytes()
        conf = self._vad.voice_confidence(buf)
        # Silero returns a 1-element array; numpy 2.x won't float() that directly.
        return float(np.asarray(conf).reshape(-1)[0])
