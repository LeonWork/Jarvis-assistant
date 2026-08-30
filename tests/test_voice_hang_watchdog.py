"""
Regression tests for the silent voice-pipeline hang of 2026-07-24 00:21:55.

THE INCIDENT
    A bare "Jarvis" was heard and acked, "[BARGE] armed" logged, and then the
    assistant went permanently deaf: no transcripts, no proximity-gate lines,
    nothing — while the OS input meter confirmed the mic was still capturing.
    The process was alive at ~3.4% CPU (not spinning) and logs/jarvis_error.log
    contained no traceback.

THE MECHANISM
    LocalListener._proc_loop routes every mic frame by ONE flag:

        speaking = bool(self._speaker.is_speaking)
        if speaking:
            self._barge.process(frame)   # ... and never transcribes
            continue

    So `LocalSpeaker.is_speaking` stuck True = permanently deaf, with the mic
    still open and the capture callback still firing. That is precisely the
    observed signature (mic live at the OS level, no app-level voice activity,
    low CPU, no exception).

    is_speaking is cleared in a `finally`, so the only way to strand it is for
    the try-body never to return. ChunkedKokoroPlayer.wait() was an UNBOUNDED
    spin:

        while self.is_speaking and not self._stop_flag.is_set():
            time.sleep(0.01)

    where the player's is_speaking is `_synth_active.is_set() or buffered > 0`.
    If the PortAudio output stream stops invoking its callback — a macOS output
    device change mid-playback will do it, with no exception raised — the buffer
    never drains, the loop spins at 100Hz (low CPU, matching the 3.4%), speak()
    never returns, and the assistant is deaf until restart.

    A second, narrower path to the same place: _synth_worker called
    _open_stream() outside its try, so an OutputStream failure killed the thread
    before the trailing `_synth_active.clear()` ever ran.

WHAT THESE TESTS PIN
    A stalled audio device must degrade to "this reply didn't play", never to
    "the assistant stops listening forever".
"""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

import numpy as np
import pytest

from voice import local_speaker as ls_mod
from voice.local_speaker import ChunkedKokoroPlayer, LocalSpeaker


# ── fakes ────────────────────────────────────────────────────────────────────

class FakeKokoro:
    """Synthesizes instantly; returns a fixed slab of audio."""

    def __init__(self, seconds: float = 0.5):
        self.n = int(24_000 * seconds)

    def create(self, text, voice=None, lang=None, speed=None):
        return np.zeros(self.n, dtype=np.float32), 24_000


class StalledOutputStream:
    """A PortAudio stream that opens and starts cleanly but NEVER invokes its
    callback — the macOS device-change failure mode. Nothing raises; the buffer
    simply never drains."""

    opened = 0

    def __init__(self, **kw):
        StalledOutputStream.opened += 1
        self.callback = kw.get("callback")
        self.aborted = False

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass

    def abort(self):
        self.aborted = True


class ExplodingOutputStream:
    """Opening the output device raises — the second path to a stranded flag."""

    def __init__(self, **kw):
        raise RuntimeError("CoreAudio: device unavailable")


def _player(seconds=0.5):
    return ChunkedKokoroPlayer(FakeKokoro(seconds), voice="bm_george", lang="en-us")


# ── the reproduction ─────────────────────────────────────────────────────────

class TestStalledOutputDevice:

    def test_wait_returns_when_the_device_stalls(self):
        """THE BUG: wait() spun forever, so speak() never returned."""
        p = _player()
        with patch.object(ls_mod.sd, "OutputStream", StalledOutputStream):
            p.speak("Yeah?")
            done = threading.Event()

            def run():
                p.wait(stall_timeout=0.5)
                done.set()

            threading.Thread(target=run, daemon=True).start()
            assert done.wait(timeout=10.0), (
                "wait() never returned on a stalled output device — this is the "
                "hang that made the assistant permanently deaf"
            )
        assert p.stalled is True

    def test_stall_is_reported_not_swallowed(self):
        p = _player()
        with patch.object(ls_mod.sd, "OutputStream", StalledOutputStream):
            p.speak("Yeah?")
            p.wait(stall_timeout=0.5)
        assert p.stalled is True
        assert not p.is_speaking, "a stalled player must not still claim to be speaking"

    def test_healthy_playback_is_not_falsely_stalled(self):
        """The stall detector keys on LACK OF PROGRESS, so a long reply that is
        genuinely still playing must never be cut off."""
        p = _player(seconds=0.3)
        drained = threading.Event()

        class DrainingStream:
            def __init__(self, **kw):
                self.cb = kw["callback"]
                self._run = True
                self._t = None

            def start(self):
                def pump():
                    buf = np.zeros((512, 1), dtype=np.float32)
                    while self._run:
                        try:
                            self.cb(buf, 512, None, None)
                        except Exception:
                            break
                        time.sleep(0.005)
                    drained.set()
                self._t = threading.Thread(target=pump, daemon=True)
                self._t.start()

            def stop(self):
                self._run = False

            def close(self):
                self._run = False

            def abort(self):
                self._run = False

        with patch.object(ls_mod.sd, "OutputStream", DrainingStream):
            p.speak("A real reply that actually plays through.")
            p.wait(stall_timeout=1.0)
        assert p.stalled is False, "healthy playback was falsely flagged as a stall"
        assert p.samples_played > 0


class TestSynthWorkerSurvival:

    def test_output_device_failure_does_not_strand_the_flag(self):
        """_open_stream() used to sit outside the worker's try, so a raising
        OutputStream killed the thread before _synth_active.clear()."""
        p = _player()
        with patch.object(ls_mod.sd, "OutputStream", ExplodingOutputStream):
            p.speak("Yeah?")
            deadline = time.time() + 10.0
            while p._synth_active.is_set() and time.time() < deadline:
                time.sleep(0.02)
        assert not p._synth_active.is_set(), (
            "_synth_active was never cleared — the synth thread died before its "
            "cleanup, stranding the speaking flag forever"
        )


class TestSpeakerNeverStaysSpeaking:
    """The property that actually protects the pipeline: whatever the audio
    device does, LocalSpeaker.is_speaking must come back down, because
    LocalListener._proc_loop refuses to transcribe while it is True."""

    def _speaker(self):
        sp = object.__new__(LocalSpeaker)
        JarvisSpeakerInit = LocalSpeaker.__mro__[1]
        JarvisSpeakerInit.__init__(sp)
        sp.use_elevenlabs = False
        sp.tts_provider = "kokoro-local"

        class _TTS:
            voice, lang = "bm_george", "en-us"
            _kokoro = FakeKokoro()

        sp._tts = _TTS()
        sp._player = None
        return sp

    def test_is_speaking_clears_after_a_stalled_device(self):
        sp = self._speaker()
        with patch.object(ls_mod.sd, "OutputStream", StalledOutputStream), \
             patch.object(ls_mod, "STALL_TIMEOUT", 0.5):
            sp.speak("Yeah?")
        assert sp.is_speaking is False, (
            "is_speaking stuck True after a stalled device — LocalListener would "
            "route every mic frame to barge-in and never transcribe again"
        )

    def test_is_speaking_clears_when_the_device_cannot_open(self):
        sp = self._speaker()
        with patch.object(ls_mod.sd, "OutputStream", ExplodingOutputStream), \
             patch.object(ls_mod, "STALL_TIMEOUT", 0.5):
            sp.speak("Yeah?")
        assert sp.is_speaking is False


# ── the instrumentation the incident cost us ─────────────────────────────────

class TestThreadVisibility:
    """A pipeline thread that dies must leave a trace. During the incident,
    grepping the error log for a traceback returned nothing at all."""

    def test_a_dying_thread_logs_its_traceback(self):
        from voice.thread_watch import spawn
        lines = []

        def boom():
            raise ValueError("kaboom")

        spawn("test-thread", boom, log=lines.append).join(timeout=5.0)
        joined = "\n".join(lines)
        assert "test-thread DIED" in joined
        assert "ValueError: kaboom" in joined
        assert "Traceback" in joined, "no traceback logged — the incident's exact blind spot"

    def test_a_clean_exit_is_also_recorded(self):
        from voice.thread_watch import spawn
        lines = []
        spawn("quiet-thread", lambda: None, log=lines.append).join(timeout=5.0)
        assert any("quiet-thread exited" in line for line in lines)


class TestHeartbeat:

    def test_a_stalled_thread_is_reported(self):
        from voice.thread_watch import Heartbeat
        lines = []
        hb = Heartbeat(interval=999.0, stall_after=0.3, log=lines.append)
        hb.register("capture")
        hb.beat("capture")
        hb.start()
        try:
            time.sleep(2.0)
        finally:
            hb.stop()
        assert any("capture has not ticked" in line for line in lines), (
            f"a silent capture thread was never reported: {lines}"
        )

    def test_a_beating_thread_is_not_reported(self):
        from voice.thread_watch import Heartbeat
        lines = []
        hb = Heartbeat(interval=999.0, stall_after=1.0, log=lines.append)
        hb.register("capture")
        hb.start()
        try:
            for _ in range(20):
                hb.beat("capture")
                time.sleep(0.05)
        finally:
            hb.stop()
        assert not any("has not ticked" in line for line in lines)

    def test_recovery_is_reported(self):
        from voice.thread_watch import Heartbeat
        lines = []
        hb = Heartbeat(interval=999.0, stall_after=1.5, log=lines.append)
        hb.register("proc")
        hb.start()
        try:
            time.sleep(3.0)                      # go quiet → stall reported
            for _ in range(40):                  # start ticking again
                hb.beat("proc")
                time.sleep(0.05)
        finally:
            hb.stop()
        assert any("has not ticked" in line for line in lines), lines
        assert any("recovered" in line for line in lines), lines

    def test_no_spurious_report_on_startup(self):
        """last_report used to start at 0.0, so the very first monitor tick
        always emitted a report regardless of the configured interval."""
        from voice.thread_watch import Heartbeat
        lines = []
        hb = Heartbeat(interval=999.0, stall_after=999.0, log=lines.append)
        hb.register("capture")
        hb.start()
        try:
            time.sleep(2.0)
        finally:
            hb.stop()
        assert lines == [], f"unexpected heartbeat output: {lines}"


class TestStuckFlagBackstop:
    """Defense in depth: even if some future path strands is_speaking, the
    listener must not stay deaf for the rest of the session."""

    def _listener(self, speaker):
        from voice.local_listener import LocalListener
        import queue as _q
        from voice.thread_watch import Heartbeat

        li = object.__new__(LocalListener)
        li._running = True
        li._frame_q = _q.Queue()
        li._speaker = speaker
        li._barge = None
        li._replay = []
        li.max_qdepth = 0
        li.forced_speaking_resets = 0
        li.heartbeat = Heartbeat(interval=999.0, stall_after=999.0, log=lambda *_: None)
        li._vad = type("V", (), {"speech_prob": staticmethod(lambda f: 0.0)})()
        return li

    def test_listener_stops_believing_a_stuck_speaking_flag(self):
        from voice import local_listener as ll_mod

        class StuckSpeaker:
            is_speaking = True
            stopped = False

            def stop(self):
                type(self).stopped = True
                type(self).is_speaking = False

        li = self._listener(StuckSpeaker())
        for _ in range(50):
            li._frame_q.put((time.perf_counter(), np.zeros(512, dtype=np.int16)))

        with patch.object(ll_mod, "MAX_SPEAKING_S", 0.2):
            t = threading.Thread(target=li._proc_loop, daemon=True)
            t.start()
            deadline = time.time() + 10.0
            while li.forced_speaking_resets == 0 and time.time() < deadline:
                li._frame_q.put((time.perf_counter(), np.zeros(512, dtype=np.int16)))
                time.sleep(0.05)
            li._running = False
            t.join(timeout=5.0)

        assert li.forced_speaking_resets >= 1, (
            "the listener believed a stuck is_speaking flag forever — this is what "
            "made the assistant permanently deaf"
        )
        assert StuckSpeaker.stopped, "the backstop should also tell the speaker to stop"
