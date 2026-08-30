"""Silero VAD — streaming speech/non-speech detection for the barge-in gate.

Upgrades the barge-in detector from a pure-RMS "is this loud enough to be speech"
decision to a real neural VAD, so loud NON-speech (TV, music, a door slam, a
clap) no longer trips barge-in during Jarvis's TTS. RMS stays as the cheap
pre-gate — Silero is only asked about frames that ALREADY cleared the RMS gate,
so the added cost is ~0.4ms and only on loud frames while Jarvis is speaking.

Streaming, not batch: fed 16 kHz int16 PCM frames chunk-by-chunk from the live
mic loop. The offline `get_speech_timestamps()` / file API is deliberately NOT
used — Jarvis's pipeline is real-time. Silero's window is exactly 512 samples
@16 kHz (32 ms); a 1024-sample mic frame is split into 512-sample sub-chunks and
the max P(speech) is returned.

Kill-switch: JARVIS_SILERO_VAD (default on). When off — or if the model fails to
load / infer — every call returns None, which callers read as "no opinion, use
your existing RMS decision." So the worst case is exactly the old RMS behavior,
never a crash and never a stuck mic.

Threshold: SILERO_VAD_THRESHOLD (default 0.5, Silero's recommended balance).
Relative to the old webrtcvad aggressiveness=3 (which was max noise-rejection but
never actually wired in): 0.5 already rejects the loud-but-non-speech noise that
agg-3 was meant to reject, while being far more robust on real speech. Raise
toward 0.6–0.7 for stricter rejection (closer to agg-3's "reject more" bias);
lower toward 0.3 to catch softer / farther speech.

Local-first: the model ships bundled in the silero-vad package (MIT, ~2 MB) and
loads from disk — no network, nothing leaves the machine.
"""
import os
import threading

import numpy as np


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


_ENABLED = _truthy(os.getenv("JARVIS_SILERO_VAD", "1"))
try:
    _THRESHOLD = float(os.getenv("SILERO_VAD_THRESHOLD", "0.5"))
except ValueError:
    _THRESHOLD = 0.5

_SR = 16000
_CHUNK = 512          # Silero's required window @16 kHz (32 ms)

_model = None
_broken = False
_lock = threading.Lock()


def enabled() -> bool:
    """True only when the kill-switch is on and the model hasn't failed."""
    return _ENABLED and not _broken


def _get_model():
    global _model, _broken
    if _model is not None or _broken:
        return _model
    try:
        from silero_vad import load_silero_vad
        _model = load_silero_vad()   # bundled JIT model, loads from disk (offline)
        print(f"[Silero] VAD enabled (threshold={_THRESHOLD})")
    except Exception as e:
        print(f"[Silero] disabled — model load failed, falling back to RMS: {e}")
        _broken = True
        _model = None
    return _model


def speech_prob(frame_bytes) -> "float | None":
    """Max Silero P(speech) over the 512-sample sub-chunks of a raw int16 PCM
    frame @16 kHz. Returns None when VAD is disabled/unavailable so the caller
    falls back to its own RMS decision. A trailing partial sub-chunk is
    right-padded with zeros."""
    if not _ENABLED or _broken:
        return None
    model = _get_model()
    if model is None:
        return None
    try:
        import torch
        audio = np.frombuffer(frame_bytes, dtype=np.int16)
        if audio.size == 0:
            return 0.0
        best = 0.0
        with _lock:
            # Judge each frame INDEPENDENTLY (reset the RNN state per call). The
            # model is stateful, and when called intermittently — only on frames
            # that cleared the RMS gate, not the continuous stream — carried-over
            # state makes a noise frame right after speech read as speech (a false
            # barge-in). Per-frame reset gives a predictable "is THIS frame
            # speech?" veto: measured speech→~1.0, loud noise/tone/silence→<0.15.
            model.reset_states()
            for i in range(0, audio.size, _CHUNK):
                chunk = audio[i:i + _CHUNK]
                if chunk.size < _CHUNK:
                    chunk = np.pad(chunk, (0, _CHUNK - chunk.size))
                x = torch.from_numpy(chunk.astype(np.float32) / 32768.0)
                p = model(x, _SR).item()
                if p > best:
                    best = p
        return best
    except Exception as e:
        print(f"[Silero] inference error, falling back to RMS: {e}")
        return None


def is_speech(frame_bytes, threshold: "float | None" = None) -> "bool | None":
    """True/False when Silero has an opinion on a frame; None when VAD is
    disabled/unavailable (→ caller uses its RMS decision)."""
    p = speech_prob(frame_bytes)
    if p is None:
        return None
    return p >= (threshold if threshold is not None else _THRESHOLD)


def reset():
    """Reset the model's streaming RNN state — call at playback start/end so a
    fresh barge-in evaluation doesn't inherit stale temporal context. Safe no-op
    when disabled/unavailable."""
    if not _ENABLED or _broken or _model is None:
        return
    try:
        with _lock:
            _model.reset_states()
    except Exception:
        pass
