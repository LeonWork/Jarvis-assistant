"""Verification for the fully-local voice pipeline (voice/local_voice.py).

RUN UNDER .venv-voice (the isolated stack), not the main venv:

    .venv-voice/bin/python -m pytest tests/test_local_voice.py -v

Under the main venv the model deps are absent and every model test SKIPs.

These tests make ZERO Anthropic/LLM calls — voice.local_voice imports no
config/anthropic (asserted by test_module_makes_no_llm_import). The audio stack
is exercised in isolation from the conversational turn.

Turn-detection caveat: the two clips are Kokoro-synthesized, so the TTS imposes
its own prosody — imperfect material for an acoustic end-of-turn model. The pair
here separates cleanly (see the probabilities), but a truly faithful mid-utterance
pause would need a real human recording; logged as a limitation, not worked around.
"""

from __future__ import annotations

import re

import numpy as np
import pytest

# All three are only importable under .venv-voice; skip cleanly otherwise.
pytest.importorskip("moonshine_onnx")
pytest.importorskip("kokoro_onnx")
pytest.importorskip("pipecat")

from voice.local_voice import KokoroTTS, MoonshineSTT, SmartTurn, SileroVAD, KOKORO_MODEL

if not KOKORO_MODEL.exists():
    pytest.skip("Kokoro weights not fetched", allow_module_level=True)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


# Session-scoped: load each model once (Moonshine cold-load is ~7s).
@pytest.fixture(scope="session")
def tts():
    return KokoroTTS()


@pytest.fixture(scope="session")
def stt():
    m = MoonshineSTT(); m.warm(); return m


@pytest.fixture(scope="session")
def turn():
    return SmartTurn()


@pytest.fixture(scope="session")
def vad():
    return SileroVAD()


# ── STT ───────────────────────────────────────────────────────

def test_stt_roundtrip_transcribes_exactly(tts, stt):
    text = "What time is it in London right now?"
    samples, rate = tts.synthesize(text)
    transcript = stt.transcribe(samples, rate=rate)
    assert _norm(transcript) == _norm(text), f"got {transcript!r}"


def test_stt_second_utterance(tts, stt):
    text = "Add oat milk to the shopping list."
    samples, rate = tts.synthesize(text)
    assert _norm(stt.transcribe(samples, rate=rate)) == _norm(text)


# ── VAD ───────────────────────────────────────────────────────

def test_vad_separates_speech_from_silence(tts, vad):
    """Silence pad reads as non-speech; the spoken region reads as speech."""
    samples, rate = tts.synthesize("Turn on the kitchen lights.")
    # to 16k int16
    import soxr
    a = soxr.resample(samples, rate, 16_000)
    pcm = (np.clip(a, -1, 1) * 32767).astype(np.int16)
    silence = np.zeros(16_000, dtype=np.int16)  # 1s of digital silence

    n = vad.frame_samples

    def mean_conf(sig):
        confs = [
            vad.speech_prob(sig[i : i + n])
            for i in range(0, len(sig) - n, n)
        ]
        return float(np.mean(confs)) if confs else 0.0

    speech_conf = mean_conf(pcm)
    silence_conf = mean_conf(silence)
    assert silence_conf < 0.2, f"silence read as speech: {silence_conf:.3f}"
    assert speech_conf > silence_conf + 0.2, (
        f"speech ({speech_conf:.3f}) not clearly above silence ({silence_conf:.3f})"
    )


# ── End-of-turn ───────────────────────────────────────────────

def test_turn_complete_sentence_reads_complete(tts, turn):
    samples, rate = tts.synthesize("Turn on the kitchen lights.")
    r = turn.classify(samples, rate=rate)
    assert r["complete"] is True and r["probability"] > 0.5, r


def test_turn_incomplete_phrase_reads_incomplete(tts, turn):
    samples, rate = tts.synthesize("So the reason I called is because")
    r = turn.classify(samples, rate=rate)
    assert r["complete"] is False and r["probability"] < 0.5, r


def test_turn_separates_the_two_clips(tts, turn):
    """The A/B the session asks for: the complete clip must out-probability the
    incomplete one by a wide margin."""
    cs, cr = tts.synthesize("What time is it?")
    is_, ir = tts.synthesize("Can you tell me the")
    c = turn.classify(cs, rate=cr)
    i = turn.classify(is_, rate=ir)
    assert c["probability"] - i["probability"] > 0.4, (c, i)


# ── Greedy-decode repetition guard (real audio) ───────────────

def _has_loop(text: str) -> bool:
    """A consecutive cyclic run (period 1..3) repeated >= 4x — the live symptom
    ('it's it's it's it's', 'no no no no')."""
    w = text.lower().split()
    run = 1
    for i in range(1, len(w)):
        run = run + 1 if w[i] == w[i - 1] else 1
        if run >= 4:
            return True
    for n in (2, 3):
        for i in range(len(w) - n * 3):
            if w[i:i + n] == w[i + n:i + 2 * n] == w[i + 2 * n:i + 3 * n]:
                return True
    return False


def test_no_repetition_loop_on_real_speech(stt):
    """Moonshine base greedy-loops on ~7% of short real-speech windows without a
    guard (e.g. 'no no no no…' to max_len=192). Sweep windows of the bundled
    real-speech sample and assert the guard leaves none looping, and bounds
    length so nothing runs to the old 192-token cap."""
    import soundfile as sf
    import soxr
    from moonshine_onnx import ASSETS_DIR

    beck, sr = sf.read(str(ASSETS_DIR / "beckett.wav"), dtype="float32")
    if beck.ndim > 1:
        beck = beck.mean(axis=1)
    if sr != 16_000:
        beck = soxr.resample(beck, sr, 16_000)

    looped = []
    long_out = []
    tested = 0
    for dur in (0.2, 0.3, 0.4, 0.6, 0.9, 1.2):
        t = 0.0
        while t + dur <= len(beck) / 16_000:
            seg = beck[int(t * 16_000):int((t + dur) * 16_000)].astype(np.float32)
            txt = stt.transcribe(seg, rate=16_000)
            tested += 1
            if _has_loop(txt):
                looped.append((round(t, 2), dur, txt))
            # a bounded transcript for a <=1.2s window is a few words, never ~90
            if len(txt.split()) > 30:
                long_out.append((round(t, 2), dur, len(txt.split())))
            t += 0.13
    assert tested > 300, tested
    assert not looped, f"repetition loops survived the guard: {looped[:5]}"
    assert not long_out, f"unbounded transcripts survived: {long_out[:5]}"


# ── Isolation guarantee ───────────────────────────────────────

def test_module_makes_no_llm_import():
    """Importing voice.local_voice must not pull in anthropic or the main app's
    config — structural proof that this pipeline cannot make an LLM/API call.
    Checked via sys.modules (what actually got imported), not source text."""
    import importlib
    import sys

    for mod in ("anthropic", "config.config", "core.api_client"):
        sys.modules.pop(mod, None)
    importlib.reload(importlib.import_module("voice.local_voice"))

    assert "anthropic" not in sys.modules
    assert "config.config" not in sys.modules
    assert "core.api_client" not in sys.modules
