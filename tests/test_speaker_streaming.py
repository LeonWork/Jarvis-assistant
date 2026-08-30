"""
Regression tests for the first-sentence streaming fix in voice/speaker.py.

The bug: _fetch_el_chunk drained the ENTIRE response into a bytearray before
returning, so playback of sentence 1 could not begin until sentence 1 had been
fully synthesised. `stream=True` on the request was decorative. Measured cost was
144ms (median) on a 40-word opening sentence, and it turned TTFA jitter from a
21ms spread into a 299ms one.

The fix streams sentence 1 straight through to the player, while later sentences
keep the drain-to-bytes prefetch (they play behind sentence 1, so their latency is
already hidden, and holding several streaming responses open unread would invite
vendor-side timeouts).

These tests pin the property that actually matters and is easy to regress:
PLAYBACK MUST START BEFORE THE FIRST SENTENCE HAS FINISHED ARRIVING.
"""

import time
from unittest.mock import MagicMock, patch

import pytest

from voice.speaker import JarvisSpeaker


class FakeResponse:
    """A streaming response whose chunks trickle in, so a caller that drains it
    fully is measurably slower to first byte than one that pipes it through."""

    status_code = 200

    def __init__(self, n_chunks=5, delay=0.05):
        self.n_chunks = n_chunks
        self.delay = delay
        self.closed = False
        self.chunks_yielded = 0

    def iter_content(self, chunk_size=4096):
        for _ in range(self.n_chunks):
            time.sleep(self.delay)
            self.chunks_yielded += 1
            yield b"\x00" * 128

    def close(self):
        self.closed = True

    def json(self):
        return {}


@pytest.fixture
def speaker():
    # Suppress the background ack preload at construction. With cache/acks/ warm
    # it completes in milliseconds and arms a filler-ack timer inside speak_stream,
    # which can write into this test's mocked player and race the assertions.
    # These tests are about the streaming path, not the ack.
    with patch.object(JarvisSpeaker, "_preload_acks", lambda self: None):
        spk = JarvisSpeaker()
    spk.use_elevenlabs = True
    spk.elevenlabs_key = "test-key"
    spk.voice_id = "test-voice"
    spk._acks = []
    return spk


def test_playback_starts_before_first_sentence_fully_arrives(speaker):
    """The core regression. With a 5-chunk × 50ms response, a draining implementation
    cannot start playback before ~250ms; a streaming one starts after ~50ms."""
    resp = FakeResponse(n_chunks=5, delay=0.05)
    started_after_chunks = []

    def on_audio_start():
        started_after_chunks.append(resp.chunks_yielded)

    proc = MagicMock()
    with patch.object(speaker, "_el_request", return_value=resp), \
         patch.object(speaker, "_get_stream_player_cmd", return_value=["true"]), \
         patch("voice.speaker.subprocess.Popen", return_value=proc):
        speaker.speak_stream(
            iter(["Hello ", "there."]),
            gen_id=speaker.reset(),
            on_audio_start=on_audio_start,
        )

    assert started_after_chunks, "on_audio_start never fired"
    # Playback began on the FIRST chunk — not after the whole sentence landed.
    assert started_after_chunks[0] == 1, (
        f"playback started only after {started_after_chunks[0]} chunks — "
        "the first sentence is being drained before playback (the original bug)"
    )


def test_first_sentence_streams_and_later_sentences_drain(speaker):
    """Sentence 1 must take the streaming path; sentences 2+ must take the
    drain-to-bytes path (unread streaming responses would risk vendor timeouts)."""
    with patch.object(speaker, "_open_el_stream", return_value=FakeResponse(1, 0)) as open_s, \
         patch.object(speaker, "_fetch_el_chunk", return_value=b"\x00" * 64) as fetch_b, \
         patch.object(speaker, "_get_stream_player_cmd", return_value=["true"]), \
         patch("voice.speaker.subprocess.Popen", return_value=MagicMock()):
        speaker.speak_stream(
            iter(["One. ", "Two. ", "Three."]), gen_id=speaker.reset()
        )

    assert open_s.call_count == 1, "exactly the first sentence should stream"
    assert fetch_b.call_count >= 1, "later sentences should use the drained prefetch"


def test_streaming_response_is_closed(speaker):
    """A leaked streaming response holds a socket open against the vendor."""
    resp = FakeResponse(n_chunks=2, delay=0)
    with patch.object(speaker, "_el_request", return_value=resp), \
         patch.object(speaker, "_get_stream_player_cmd", return_value=["true"]), \
         patch("voice.speaker.subprocess.Popen", return_value=MagicMock()):
        speaker.speak_stream(iter(["Hi."]), gen_id=speaker.reset())

    assert resp.closed, "streaming response was not closed"


def test_stop_event_halts_streaming_mid_sentence(speaker):
    """Barge-in must still cut playback off inside the streamed first sentence —
    the fix must not have made the first sentence uninterruptible."""
    resp = FakeResponse(n_chunks=20, delay=0.02)
    proc = MagicMock()

    def kill():
        speaker._stop_event.set()
    proc.kill.side_effect = kill

    with patch.object(speaker, "_el_request", return_value=resp), \
         patch.object(speaker, "_get_stream_player_cmd", return_value=["true"]), \
         patch("voice.speaker.subprocess.Popen", return_value=proc):
        import threading
        threading.Timer(0.05, speaker._stop_event.set).start()
        speaker.speak_stream(iter(["A long sentence here."]), gen_id=speaker.reset())

    assert resp.chunks_yielded < 20, (
        "streaming did not stop on the stop event — barge-in would not cut audio"
    )
