"""LocalListener — fully-local STT source, drop-in for AlwaysListener.

Subclasses AlwaysListener so ALL routing/filtering is inherited VERBATIM — no
drift: _on_utterance_end (hallucination blocklist, filler filter, cough-window,
stale-RMS), _route (chat-suppression, quiet/DND/UI-mute, wake-word + blocklist,
busy guard, conversational window, proximity gate), _command_after_wake,
_meaningful_words, _enqueue/_cmd_worker. Those all operate on the final transcript
+ per-utterance RMS, so they are transport-independent (the P3 scoping finding).

This class replaces ONLY the transport: instead of Deepgram Flux over a websocket,
it runs the local pipeline — sounddevice mic → Silero VAD segmenter → smart-turn-v3
end-of-turn → Moonshine STT — then hands the transcript to the inherited routing by
setting _pending_transcript/_final_time/_utterance_rms_frames and calling
_on_utterance_end(). Barge-in during Jarvis's own playback is handled by
BargeInMonitor (P4) against the LocalSpeaker, replacing always_listener's
Deepgram-coupled RMS/echo barge-in.

Single shared mic stream (like always_listener's single PyAudio stream): while
Jarvis speaks, frames feed the barge-in monitor; while he's silent, frames feed
the VAD segmenter. macOS forbids two processes opening the mic, so there is one
InputStream and the two consumers are switched by speaker.is_speaking.
"""
from __future__ import annotations

import collections
import queue
import threading
import time

import numpy as np

try:
    import sounddevice as sd
except Exception:  # pragma: no cover
    sd = None

from voice.always_listener import AlwaysListener
from voice.barge_in import BargeInMonitor, _rms_i16
from voice.thread_watch import Heartbeat, spawn

FRAME = 512           # Silero requires exactly 512 samples @16k
RATE = 16_000
FRAME_MS = FRAME / RATE * 1000.0  # 32ms

# VAD segmenter params (frames @32ms) — from P3, verified live
CONF = 0.6            # speech if prob > CONF
START_FRAMES = 4      # ~128ms of speech to enter SPEAKING
PAUSE_FRAMES = 8      # ~256ms silence → run smart-turn (candidate end-of-turn)
HARD_SIL_FRAMES = 45  # ~1.44s continuous silence → force end
PREROLL = 8           # ~256ms kept before onset so the first phoneme isn't clipped
MAX_UTT_FRAMES = 600  # ~19s hard cap

# Longest we will believe a claim that Jarvis is still speaking. While
# speaker.is_speaking is True, _proc_loop hands every frame to the barge-in
# monitor and transcribes nothing — so a flag that never comes back down makes
# the assistant permanently deaf with the mic still open. That is exactly the
# 2026-07-24 hang. LocalSpeaker's stall detector is the real fix; this is the
# backstop, so ANY future path to a stuck flag costs one utterance, not the
# session. Comfortably longer than any real reply.
MAX_SPEAKING_S = 120.0

HEARTBEAT_INTERVAL_S = 60.0   # routine "still alive" line
HEARTBEAT_STALL_S = 15.0      # shout if a pipeline thread goes quiet this long


class LocalListener(AlwaysListener):
    def __init__(self, stt=None, vad=None, smart_turn=None):
        super().__init__()  # inherit all routing state + mode flags
        # Tear down the inherited Deepgram/PyAudio transport — unused here.
        self.deepgram = None
        self.dg_connection = None
        self.stream = None
        self.tts_provider = "moonshine-local"

        # Lazily construct the local models (heavy ONNX loads) unless injected.
        if stt is None or vad is None or smart_turn is None:
            from voice.local_voice import MoonshineSTT, SileroVAD, SmartTurn
            stt = stt or MoonshineSTT()
            vad = vad or SileroVAD()
            smart_turn = smart_turn or SmartTurn()
        self._stt = stt
        self._vad = vad
        self._smart_turn = smart_turn

        self._frame_q: queue.Queue = queue.Queue()
        self._proc_thread: threading.Thread | None = None
        self._barge: BargeInMonitor | None = None
        self._replay: list[np.ndarray] = []  # pre-roll frames to seed the next utterance
        self._was_speaking = False

        # instrumentation (parity with harness)
        self.input_overflows = 0
        self.max_qdepth = 0
        self.forced_speaking_resets = 0
        self.heartbeat = Heartbeat(interval=HEARTBEAT_INTERVAL_S,
                                   stall_after=HEARTBEAT_STALL_S)

    # ── public API (AlwaysListener contract) ─────────────────
    def start(self, callback, speaker=None):
        self.callback = callback
        self._speaker = speaker
        if sd is None:
            print("⚠️  sounddevice unavailable — local listener disabled")
            return None
        self._barge = BargeInMonitor(
            speaker, self._vad,
            cough_detector=self._cough_detector,
            on_confirmed_stop=self._on_barge_stop,
            focus_mode=False,
        )
        # warm models off the hot path
        spawn("voice-warm", self._warm)
        self._running = True
        # Guarded threads: a pipeline thread that dies must say so. Before this,
        # a dead capture or proc thread looked exactly like a quiet room.
        self.heartbeat.register("capture")
        self.heartbeat.register("proc")
        self.heartbeat.start()
        self._proc_thread = spawn("voice-proc", self._proc_loop)
        t = spawn("voice-capture", self._capture_loop)
        print("✅ Jarvis is listening (local: Moonshine + Silero + smart-turn).")
        return t

    def stop(self):
        self._running = False
        self.heartbeat.stop()

    def _warm(self):
        try:
            self._stt.warm()
            self._smart_turn.classify(np.zeros(8000, dtype=np.float32), RATE)
            self._vad.speech_prob(np.zeros(FRAME, dtype=np.int16))
        except Exception as e:
            print(f"[DBG LOCAL-STT] warm failed: {e}")

    # ── capture: one shared mic InputStream ──────────────────
    def _capture_loop(self):
        def cb(indata, frames, time_info, status):  # noqa: ANN001
            if status and status.input_overflow:
                self.input_overflows += 1
            self.heartbeat.beat("capture")
            self._frame_q.put((time.perf_counter(), indata[:, 0].copy()))
        try:
            with sd.InputStream(samplerate=RATE, blocksize=FRAME, dtype="int16",
                                channels=1, callback=cb):
                while self._running:
                    time.sleep(0.1)
        except Exception as e:
            print(f"[ERR LOCAL-STT] mic stream failed: {e}")

    # ── processing loop: dispatch frames by speaker state ────
    def _proc_loop(self):
        state = "IDLE"
        preroll: collections.deque = collections.deque(maxlen=PREROLL)
        seg: list[np.ndarray] = []
        speech_run = 0
        silence_run = 0
        last_speech_ts = 0.0
        last_speech_idx = 0
        speaking_prev = False

        speaking_since = 0.0

        while self._running:
            self.heartbeat.beat("proc")
            try:
                ts, frame = self._frame_q.get(timeout=0.1)
            except queue.Empty:
                continue
            self.max_qdepth = max(self.max_qdepth, self._frame_q.qsize())

            speaking = bool(self._speaker and getattr(self._speaker, "is_speaking", False))

            # Backstop against a stuck speaking flag (see MAX_SPEAKING_S). While
            # it's set we transcribe nothing, so believing it forever is how the
            # assistant goes deaf. Disbelieve it after MAX_SPEAKING_S and resume
            # listening — a dropped reply beats a dead session.
            if speaking:
                if speaking_since == 0.0:
                    speaking_since = time.monotonic()
                elif time.monotonic() - speaking_since > MAX_SPEAKING_S:
                    self.forced_speaking_resets += 1
                    print(f"[WARN LOCAL-STT] speaker has claimed is_speaking for "
                          f"{time.monotonic() - speaking_since:.0f}s — ignoring it "
                          f"and resuming transcription (reset "
                          f"#{self.forced_speaking_resets})")
                    try:
                        self._speaker.stop()
                    except Exception:
                        pass
                    speaking = False
                    speaking_since = 0.0
            else:
                speaking_since = 0.0

            # ── Jarvis is talking: barge-in monitor owns the frames ──
            if speaking:
                if not speaking_prev and self._barge is not None:
                    self._barge.on_playback_start()
                speaking_prev = True
                if self._barge is not None:
                    self._barge.process(frame)
                # reset any half-built segment; don't transcribe echo
                state, seg, speech_run, silence_run = "IDLE", [], 0, 0
                preroll.clear()
                continue

            # transition speaking→silent: seed segmenter with barge pre-roll so the
            # interrupting command isn't clipped by the confirm window.
            if speaking_prev:
                speaking_prev = False
                if self._replay:
                    for f in self._replay:
                        preroll.append(f)
                    self._replay = []

            # ── Jarvis silent: VAD segmenter owns the frames ──
            prob = self._vad.speech_prob(frame)
            is_speech = prob > CONF

            if state == "IDLE":
                preroll.append(frame)
                if is_speech:
                    speech_run += 1
                    if speech_run >= START_FRAMES:
                        state = "SPEAKING"
                        seg = list(preroll)
                        silence_run = 0
                        last_speech_ts = ts
                        last_speech_idx = len(seg)
                else:
                    speech_run = 0
                continue

            # SPEAKING
            seg.append(frame)
            if is_speech:
                silence_run = 0
                last_speech_ts = ts
                last_speech_idx = len(seg)
            else:
                silence_run += 1

            end_of_turn = False
            if silence_run and silence_run % PAUSE_FRAMES == 0:
                spoken = np.concatenate(seg[:last_speech_idx]).astype(np.float32) / 32768.0
                r = self._smart_turn.classify(spoken, RATE)
                if r["complete"]:
                    end_of_turn = True
            if silence_run >= HARD_SIL_FRAMES or len(seg) >= MAX_UTT_FRAMES:
                end_of_turn = True

            if end_of_turn:
                spoken_frames = seg[:last_speech_idx]
                self._finish_turn(spoken_frames, last_speech_ts)
                state, seg, speech_run, silence_run = "IDLE", [], 0, 0
                preroll.clear()

    # ── end-of-turn → Moonshine → inherited routing ──────────
    def _finish_turn(self, spoken_frames: list[np.ndarray], last_speech_ts: float):
        if not spoken_frames:
            return
        spoken = np.concatenate(spoken_frames).astype(np.float32) / 32768.0
        try:
            transcript = self._stt.transcribe(spoken, rate=RATE)
        except Exception as e:
            print(f"[ERR LOCAL-STT] transcribe failed: {e}")
            return
        if not transcript or not transcript.strip():
            return
        # per-frame RMS for the inherited proximity gate / stale-RMS guard
        self._utterance_rms_frames = [_rms_i16(f) for f in spoken_frames]
        self._last_voiced_at = time.time()
        self._pending_transcript = transcript.strip()
        self._final_time = time.time()
        # hand off to AlwaysListener's routing (filters + _route + _enqueue)
        try:
            self._on_utterance_end()
        except Exception as e:
            print(f"[ERR LOCAL-STT] routing failed: {e}")

    # ── barge-in confirmed → seed next utterance with pre-roll ──
    def _on_barge_stop(self, captured_frames):
        self._barge_in_active = True
        # keep only the last PREROLL frames as the utterance lead-in
        self._replay = list(captured_frames)[-PREROLL:] if captured_frames else []
