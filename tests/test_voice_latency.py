"""
Unit tests for core/voice_latency.py — the voice-to-voice turn timer.

The properties that matter here are all about *not lying*: a turn must never
report a span it didn't measure, must never bill our own buffering to the TTS
vendor, and must never be able to throw an exception into the voice pipeline.
"""

import time

import pytest

from core import voice_latency as vl


@pytest.fixture(autouse=True)
def _clean_turn(monkeypatch, tmp_path):
    """Isolate each test: no leaked turn, and no writes to the real log."""
    monkeypatch.setattr(vl, "_current", None)
    monkeypatch.setattr(vl, "_LOG_PATH", tmp_path / "voice_latency.jsonl")
    yield
    monkeypatch.setattr(vl, "_current", None)


def test_spans_are_computed_from_marks():
    t = time.time()
    vl.begin("hello", provider="elevenlabs", last_voiced=t)
    vl.mark("final", t + 0.30)
    vl.mark("route", t + 1.60)
    vl.mark("llm_first_token", t + 2.10)
    vl.mark("tts_request", t + 2.10)
    vl.mark("tts_first_byte", t + 2.25)
    vl.mark("tts_first_audio", t + 2.60)

    spans = vl.finish()

    assert spans["eot_detect"] == pytest.approx(300, abs=1)
    assert spans["eot_wait"] == pytest.approx(1300, abs=1)
    assert spans["llm"] == pytest.approx(500, abs=1)
    assert spans["voice_to_voice"] == pytest.approx(2600, abs=1)


def test_vendor_and_buffer_are_billed_separately():
    """The whole point of the ElevenLabs-vs-Cartesia benchmark: our pre-buffer /
    whole-sentence drain must not be charged to the vendor's TTFB."""
    t = time.time()
    vl.begin("hi", last_voiced=t)
    vl.mark("tts_request", t + 0.00)
    vl.mark("tts_first_byte", t + 0.10)      # vendor was fast...
    vl.mark("tts_first_audio", t + 0.50)     # ...we sat on it for 400ms

    spans = vl.finish()

    assert spans["tts_vendor"] == pytest.approx(100, abs=1)
    assert spans["tts_buffer"] == pytest.approx(400, abs=1)
    assert spans["tts_ttfa"] == pytest.approx(500, abs=1)


def test_incomplete_turn_omits_unmeasured_spans():
    """An interrupted turn never reaches first audio. It must report the spans it
    has and simply not report voice_to_voice — never a fabricated or zero value."""
    t = time.time()
    vl.begin("interrupted", last_voiced=t)
    vl.mark("final", t + 0.3)
    vl.mark("route", t + 1.6)

    spans = vl.finish()

    assert "eot_wait" in spans
    assert "voice_to_voice" not in spans
    assert "tts_ttfa" not in spans


def test_first_mark_wins():
    """TTS writes tts_first_byte on every chunk; only the first may count, or
    TTFB would silently inflate toward the end of the response."""
    t = time.time()
    vl.begin("x", last_voiced=t)
    vl.mark("tts_request", t)
    vl.mark("tts_first_byte", t + 0.10)
    vl.mark("tts_first_byte", t + 0.90)      # later chunks must not overwrite
    vl.mark("tts_first_audio", t + 1.00)

    assert vl.finish()["tts_vendor"] == pytest.approx(100, abs=1)


def test_marks_without_a_turn_are_safe():
    """Speaker can emit marks for a proactive/system utterance that never came
    from a spoken turn. That must be a silent no-op, not an exception."""
    vl.mark("tts_request")
    vl.mark("tts_first_audio")
    assert vl.finish() == {}


def test_out_of_order_marks_do_not_produce_negative_spans():
    t = time.time()
    vl.begin("x", last_voiced=t + 5.0)       # nonsense: voiced after audio
    vl.mark("tts_first_audio", t)
    assert "voice_to_voice" not in vl.finish()


def test_kill_switch_disables_everything(monkeypatch):
    monkeypatch.setenv("JARVIS_VOICE_LATENCY", "0")
    t = time.time()
    vl.begin("x", last_voiced=t)
    vl.mark("tts_first_audio", t + 1)
    assert vl.finish() == {}


def test_finish_is_idempotent():
    """finish() is called from several playback paths; a double call must not
    write two records for one turn."""
    t = time.time()
    vl.begin("x", last_voiced=t)
    vl.mark("tts_first_audio", t + 0.5)
    assert vl.finish()["voice_to_voice"] == pytest.approx(500, abs=1)
    assert vl.finish() == {}


def test_log_line_is_written(tmp_path, monkeypatch):
    import json
    log = tmp_path / "out.jsonl"
    monkeypatch.setattr(vl, "_LOG_PATH", log)
    t = time.time()
    vl.begin("what is the weather", provider="elevenlabs", last_voiced=t)
    vl.mark("tts_first_audio", t + 0.7)
    vl.finish()

    rec = json.loads(log.read_text().strip())
    assert rec["transcript"] == "what is the weather"
    assert rec["tts_provider"] == "elevenlabs"
    assert rec["voice_to_voice"] == pytest.approx(700, abs=1)
