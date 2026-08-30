"""
Tests for the filler ACK stage in voice/speaker.py.

The ack exists because Claude's first token is ~2.1s of dead silence — measured
live at 2159ms of a 3845ms voice-to-voice turn. It makes Jarvis audible in ~700ms
while the real answer is still seconds away.

Two properties are load-bearing and are what these tests pin:

  1. IT MUST NEVER INTERLEAVE WITH THE ANSWER. The ack is written into the same
     ffplay stdin as the answer's MP3 stream. An ack landing mid-answer would
     corrupt the audio, so once real audio starts, the ack window is closed under
     a lock and a late timer must stay silent.

  2. IT MUST NEVER SURVIVE A BARGE-IN. If Leon cuts Jarvis off, a pending ack
     timer must not fire into a dead player — or, worse, make Jarvis speak after
     he was told to shut up.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from voice.speaker import JarvisSpeaker


@pytest.fixture
def speaker():
    # __init__ kicks off _preload_acks in a background thread. Once cache/acks/
    # is populated that thread finishes in milliseconds and overwrites _acks with
    # the real MP3s — racing (and clobbering) the sentinel below. Suppress it at
    # construction so the test controls the ack bytes deterministically.
    with patch.object(JarvisSpeaker, "_preload_acks", lambda self: None):
        spk = JarvisSpeaker()
    spk.use_elevenlabs = True
    spk.elevenlabs_key = "k"
    spk.voice_id = "v"
    spk._acks = [b"ACK-AUDIO-BYTES"]
    return spk


class SlowTokens:
    """A token iterator that stalls, the way Claude's first token really does."""

    def __init__(self, delay, tokens=("Hello.",)):
        self.delay = delay
        self.tokens = tokens

    def __iter__(self):
        time.sleep(self.delay)
        yield from self.tokens


def _run(speaker, tokens, proc):
    with patch.object(speaker, "_el_request", return_value=None), \
         patch.object(speaker, "_fetch_el_chunk", return_value=b"ANSWER"), \
         patch.object(speaker, "_open_el_stream", return_value=b"ANSWER"), \
         patch.object(speaker, "_get_stream_player_cmd", return_value=["true"]), \
         patch("voice.speaker.subprocess.Popen", return_value=proc):
        speaker.speak_stream(iter(tokens), gen_id=speaker.reset())


def test_ack_plays_when_the_llm_is_slow(speaker, monkeypatch):
    monkeypatch.setattr("voice.speaker.FILLER_ACK_DELAY_MS", 50)
    proc = MagicMock()
    writes = []
    proc.stdin.write.side_effect = lambda b: writes.append(b)

    _run(speaker, SlowTokens(0.4), proc)

    assert b"ACK-AUDIO-BYTES" in writes, "no ack played despite a 400ms LLM stall"
    # And the ack must come FIRST — it is meant to fill the silence, not trail it.
    assert writes[0] == b"ACK-AUDIO-BYTES"


def test_ack_does_not_play_when_the_llm_is_fast(speaker, monkeypatch):
    """If the answer is ready before the ack window elapses, staying quiet is
    correct — an ack after the answer has started would just be noise."""
    monkeypatch.setattr("voice.speaker.FILLER_ACK_DELAY_MS", 5000)
    proc = MagicMock()
    writes = []
    proc.stdin.write.side_effect = lambda b: writes.append(b)

    _run(speaker, SlowTokens(0.0), proc)

    assert b"ACK-AUDIO-BYTES" not in writes


def test_ack_never_interleaves_into_the_answer(speaker, monkeypatch):
    """The core corruption risk: a timer firing just as the answer starts writing.
    Once real audio has begun, the ack must be permanently suppressed."""
    monkeypatch.setattr("voice.speaker.FILLER_ACK_DELAY_MS", 60)
    proc = MagicMock()
    writes = []
    proc.stdin.write.side_effect = lambda b: writes.append(b)

    _run(speaker, SlowTokens(0.05), proc)

    if b"ACK-AUDIO-BYTES" in writes:
        idx = writes.index(b"ACK-AUDIO-BYTES")
        # If it played at all, nothing may precede it: it can only ever be the
        # first thing in the stream, never spliced between answer chunks.
        assert idx == 0, f"ack was written mid-answer at position {idx}: {writes}"


def test_ack_is_cancelled_by_barge_in(speaker, monkeypatch):
    """A pending ack must not fire after Leon cuts Jarvis off."""
    monkeypatch.setattr("voice.speaker.FILLER_ACK_DELAY_MS", 200)
    proc = MagicMock()
    writes = []
    proc.stdin.write.side_effect = lambda b: writes.append(b)

    def barge_in_soon():
        time.sleep(0.05)
        speaker._stop_event.set()

    threading.Thread(target=barge_in_soon, daemon=True).start()
    _run(speaker, SlowTokens(0.5), proc)
    time.sleep(0.4)   # let any (wrongly) pending timer fire

    assert b"ACK-AUDIO-BYTES" not in writes, "ack fired after barge-in"


def test_no_acks_loaded_is_a_silent_noop(speaker, monkeypatch):
    """Preload failure (no network at boot, say) must degrade to 'no ack', never
    to a broken or delayed reply."""
    monkeypatch.setattr("voice.speaker.FILLER_ACK_DELAY_MS", 20)
    speaker._acks = []
    proc = MagicMock()
    writes = []
    proc.stdin.write.side_effect = lambda b: writes.append(b)

    _run(speaker, SlowTokens(0.2), proc)

    assert writes, "the answer itself should still have played"
    assert all(b"ACK" not in w for w in writes)


def test_kill_switch_disables_ack(speaker, monkeypatch):
    monkeypatch.setattr("voice.speaker.FILLER_ACK_ENABLED", False)
    monkeypatch.setattr("voice.speaker.FILLER_ACK_DELAY_MS", 20)
    proc = MagicMock()
    writes = []
    proc.stdin.write.side_effect = lambda b: writes.append(b)

    _run(speaker, SlowTokens(0.3), proc)

    assert b"ACK-AUDIO-BYTES" not in writes
