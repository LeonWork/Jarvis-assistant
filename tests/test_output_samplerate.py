"""
Regression tests for the output-samplerate mismatch that produced intermittent
"static / glitchy" playback, 2026-07-25.

WHAT IT WAS
    Kokoro emits 24 kHz audio, and ChunkedKokoroPlayer opened its sounddevice
    OutputStream at 24 kHz — but the MacBook's audio device is natively 48 kHz.
    So CoreAudio had to resample 24k→48k on the output path. Separately, the
    listener opens the mic InputStream at 16 kHz. That put TWO different
    non-native rates on ONE physical device, forcing CoreAudio to run rate
    converters on both — the fragile, state-dependent path that produces
    intermittent static (a bare `sd.InputStream(16000)` + a second stream at a
    different rate on the same device even errors outright with PaMacCore -50).

    Everything ABOVE the device was proven clean: synthesis is bit-identical
    across repetitions, the exact float samples the callback emits have zero
    NaN/inf/out-of-range/discontinuities over 30 turns of every length, and
    there are zero underruns even full-duplex. The corruption was entirely in
    the CoreAudio rate conversion below our code.

THE FIX
    Open the OutputStream at the DEVICE'S native rate and resample Kokoro's 24k
    up to it ourselves with soxr (high quality, deterministic, already the
    codebase's resampler for the mic path). CoreAudio's output resampler is
    never engaged. Because the rate is queried per stream-open, a mid-session
    device change (e.g. Bluetooth headphones) is picked up on the next turn.
"""

from __future__ import annotations

import numpy as np
import pytest

from voice import local_speaker as ls_mod
from voice.local_speaker import ChunkedKokoroPlayer, TTS_RATE, resample_to_device


class FakeKokoro:
    """Emits a known 24 kHz ramp so resampling is checkable."""

    def __init__(self, n=2400):
        self.n = n

    def create(self, text, voice=None, lang=None, speed=None, is_phonemes=False):
        return np.linspace(-0.5, 0.5, self.n, dtype=np.float32), TTS_RATE


class RecordingStream:
    """Captures the samplerate it was opened at and drains the callback."""

    last_rate = None

    def __init__(self, **kw):
        RecordingStream.last_rate = kw["samplerate"]
        self.sr = kw["samplerate"]
        self.bs = kw.get("blocksize", 512)
        self.cb = kw["callback"]
        self._run = False
        self.emitted = []

    def start(self):
        import threading, time
        self._run = True

        def pump():
            while self._run:
                buf = np.zeros((self.bs, 1), dtype=np.float32)
                try:
                    self.cb(buf, self.bs, None, type("S", (), {"output_underflow": False})())
                except Exception:
                    break
                self.emitted.append(buf[:, 0].copy())
                time.sleep(self.bs / self.sr)

        self._t = threading.Thread(target=pump, daemon=True)
        self._t.start()

    def stop(self):
        self._run = False

    def close(self):
        self._run = False

    def abort(self):
        self._run = False


class TestResampleHelper:

    def test_no_resample_when_rates_match(self):
        a = np.linspace(-1, 1, 1000, dtype=np.float32)
        out = resample_to_device(a, 24000, 24000)
        assert out is a or np.array_equal(out, a)

    def test_upsamples_24k_to_48k(self):
        a = np.zeros(2400, dtype=np.float32)  # 0.1s @ 24k
        out = resample_to_device(a, 24000, 48000)
        assert abs(len(out) - 4800) <= 2, f"expected ~4800 samples, got {len(out)}"

    def test_resamples_to_44100(self):
        a = np.zeros(2400, dtype=np.float32)
        out = resample_to_device(a, 24000, 44100)
        assert abs(len(out) - 4410) <= 2

    def test_output_is_float32(self):
        a = np.zeros(2400, dtype=np.float32)
        assert resample_to_device(a, 24000, 48000).dtype == np.float32


class TestPlayerOpensAtDeviceRate:

    def _play(self, monkeypatch, device_rate):
        monkeypatch.setattr(ls_mod, "_device_output_rate", lambda: device_rate)
        monkeypatch.setattr(ls_mod.sd, "OutputStream", RecordingStream)
        p = ChunkedKokoroPlayer(FakeKokoro(), voice="bm_george", lang="en-us")
        p.speak("test")
        p.wait()
        return p

    def test_opens_stream_at_48k_device_rate(self, monkeypatch):
        self._play(monkeypatch, 48000)
        assert RecordingStream.last_rate == 48000, (
            "stream must open at the device's native rate so CoreAudio never "
            "resamples the output"
        )

    def test_opens_stream_at_44100_device_rate(self, monkeypatch):
        self._play(monkeypatch, 44100)
        assert RecordingStream.last_rate == 44100

    def test_emitted_sample_count_matches_device_rate(self, monkeypatch):
        """24k content played on a 48k stream must be ~2x the samples."""
        p = self._play(monkeypatch, 48000)
        assert p.samples_synth > 0
        # samples_synth is counted post-resample, so it reflects device-rate audio
        assert p.samples_synth >= 4700   # ~2x the 2400-sample fake chunk

    def test_device_rate_queried_per_open_adapts_to_change(self, monkeypatch):
        """First turn 48k, device switches, second turn 44.1k."""
        self._play(monkeypatch, 48000)
        assert RecordingStream.last_rate == 48000
        self._play(monkeypatch, 44100)
        assert RecordingStream.last_rate == 44100
