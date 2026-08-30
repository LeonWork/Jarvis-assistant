"""P4 barge-in monitor — ports always_listener.py's interruption logic to the
local pipeline + JarvisLocalSpeaker.

Ported faithfully from voice/always_listener.py (the Deepgram reference):
  • RMS gate                — a mic frame louder than the armed gate is a candidate
  • adaptive echo-learning  — on open speakers Jarvis's own TTS echoes into the mic
                              (RMS 180–540), so a fixed low gate makes him cut HIMSELF
                              off. Each playback we spend a GRACE window peak-holding
                              the echo level, then arm the gate at
                              max(BARGE_IN_RMS, echo_peak × FACTOR). Monotonic (only
                              rises) so a quiet gap can't dip it and self-trip.
  • Silero VAD veto         — a loud frame that Silero says is NOT speech (TV, music,
                              a clap) is vetoed, so noise can't barge in.
  • sustained-frame count   — BARGE_IN_FRAMES of confirmed speech required to fire,
                              not a single spike.
  • pre-roll ring buffer    — the last PRE_ROLL frames of real mic are kept so the
                              first phonemes of the interrupting command aren't lost.
  • delayed-stop window     — on fire we DIP volume (soft_pause) and wait ~1.6s,
                              exiting early on a stop-phrase or a confirmed cough;
                              only an unexplained interrupt calls speaker.stop().

Adaptations vs the reference: frames here are 512 samples @16k (32 ms) not 1024
@16k (64 ms), so the frame-count thresholds are recomputed from milliseconds;
the speaker is JarvisLocalSpeaker (its stop()/soft_pause()/soft_resume() are the
same control surface JarvisSpeaker exposes); Silero is local_voice.SileroVAD
(speech_prob() thresholded into the reference's True/False/None is_speech()).
"""
from __future__ import annotations

import threading
import time

import numpy as np

# ── ported constants (config/config.py + always_listener.py) ──────────────
BARGE_IN_RMS = 1000.0       # P5-recalibrated: echo max ~538 at real vol; floor well above it
BARGE_IN_FACTOR = 1.8       # user must exceed the learned echo by this much
GATE_CEIL = 4000.0          # P5-recalibrated: below typical interrupt (~4600), above echo
VOICED_RMS_FLOOR = 200.0

# time-based (reference used 64ms frames; we use 32ms → recompute in on_playback_start)
GRACE_MS = 1400.0           # echo-learning window before the gate arms (~1.4s)
BARGE_IN_MS = 256.0         # sustained confirmed-speech needed to fire
PRE_ROLL_MS = 384.0         # real mic kept before fire so command isn't clipped
DELAYED_STOP_S = 1.6        # cough / stop-phrase confirmation window

_STOP_WORDS = {
    "stop", "jarvis stop", "shut up", "cancel",
    "quiet", "nevermind", "stop talking",
}


def _rms_i16(frame: np.ndarray) -> float:
    if frame.size == 0:
        return 0.0
    return float(np.abs(frame.astype(np.int32)).mean())


class BargeInMonitor:
    def __init__(self, speaker, vad, frame_ms: float = 32.0,
                 cough_detector=None, focus_mode: bool = False,
                 on_confirmed_stop=None, log=print,
                 barge_rms: float = BARGE_IN_RMS, factor: float = BARGE_IN_FACTOR,
                 gate_ceil: float = GATE_CEIL):
        self.speaker = speaker
        self.vad = vad
        self.cough_detector = cough_detector
        self.focus_mode = focus_mode
        self.on_confirmed_stop = on_confirmed_stop
        self.log = log
        # gate calibration — P4 finding: these MUST be tuned to the local audio
        # path's echo regime, they are NOT portable from the ElevenLabs reference.
        self._barge_rms = barge_rms
        self._factor = factor
        self._gate_ceil = gate_ceil

        self._grace_frames = max(1, round(GRACE_MS / frame_ms))
        self._fire_frames = max(1, round(BARGE_IN_MS / frame_ms))
        self._preroll_len = max(1, round(PRE_ROLL_MS / frame_ms))

        # per-playback state
        self._echo_peak = 0.0
        self._gate = 0.0
        self._play_frames = 0
        self._loud_frames = 0
        self._fired = False
        self._active = False
        self._preroll: list[np.ndarray] = []
        self._barge_transcript = ""     # mirror of always_listener._barge_transcript
        self.captured: list[np.ndarray] = []  # frames the pre-roll should have caught

        # results / instrumentation
        self.fired_at: float | None = None      # perf_counter when fire latched
        self.stopped = False
        self.resumed_no_confirm = False
        self.armed_gate = 0.0
        self.max_echo = 0.0

    @property
    def fired(self) -> bool:
        return self._fired

    @property
    def resolving(self) -> bool:
        """True once fired and while the confirm window is still deciding."""
        return self._fired and not (self.stopped or self.resumed_no_confirm)

    # ── lifecycle ────────────────────────────────────────────
    def on_playback_start(self):
        self._echo_peak = 0.0
        self._gate = 0.0
        self._play_frames = 0
        self._loud_frames = 0
        self._fired = False
        self._active = False
        self._preroll.clear()
        self._barge_transcript = ""
        self.captured = []
        self.fired_at = None
        self.stopped = False
        self.resumed_no_confirm = False
        if hasattr(self.vad, "reset"):
            try:
                self.vad.reset()   # clear Silero RNN state so this eval is fresh
            except Exception:
                pass

    def set_transcript(self, text: str):
        """Feed a recognized interrupt transcript for stop-phrase early-exit
        (mirror of always_listener's Deepgram-fed _barge_transcript)."""
        self._barge_transcript = text

    # ── Silero veto: speech_prob → reference's is_speech True/False/None ──
    def _is_speech(self, frame: np.ndarray):
        try:
            p = self.vad.speech_prob(frame)
        except Exception:
            return None
        if p is None:
            return None
        if p > 0.5:
            return True
        if p < 0.35:
            return False
        return None  # uncertain — don't veto

    # ── per-frame monitor (call for every mic frame while speaking) ──
    def process(self, frame: np.ndarray):
        if self._fired:
            # already firing — keep buffering the interrupt audio for replay
            self.captured.append(frame)
            return
        self._play_frames += 1
        rms = _rms_i16(frame)
        self.max_echo = max(self.max_echo, rms)

        if self._play_frames <= self._grace_frames:
            # GRACE: learn the echo peak, never fire
            self._echo_peak = max(self._echo_peak, rms)
            if self._play_frames == self._grace_frames:
                self._gate = min(self._gate_ceil, max(self._barge_rms, self._echo_peak * self._factor))
                self.armed_gate = self._gate
                self.log(f"[BARGE] armed — echo_peak={self._echo_peak:.0f} gate={self._gate:.0f}")
            # keep pre-roll only from armed frames (grace frames are echo-heavy)
            return

        # ARMED
        rms_hot = rms > self._gate
        fire_frame = rms_hot
        speech = self._is_speech(frame) if rms_hot else None  # Silero is stateful — once/frame
        if rms_hot and speech is False:
            fire_frame = False  # loud but NOT speech (TV/clap) → Silero veto
            self.log(f"[BARGE] Silero vetoed non-speech (RMS={rms:.0f} > {self._gate:.0f})")

        if fire_frame:
            self._loud_frames += 1
            if self._loud_frames >= self._fire_frames and not self._active:
                self._latch_fire(rms)
        else:
            self._loud_frames = 0
            # echo below the gate only ever RAISES the gate (monotonic)
            if not rms_hot and rms > self._echo_peak:
                self._echo_peak = rms
                self._gate = min(self._gate_ceil, max(self._barge_rms, self._echo_peak * self._factor))
            # ring-buffer real mic for pre-roll replay
            self._preroll.append(frame)
            if len(self._preroll) > self._preroll_len:
                self._preroll.pop(0)

    # ── fire → delayed-stop confirmation ─────────────────────
    def _latch_fire(self, rms: float):
        self._fired = True
        self._active = True
        self.fired_at = time.perf_counter()
        self.captured = list(self._preroll)  # pre-roll = what the user already said
        self._preroll.clear()
        self.log(f"[BARGE] fired (RMS={rms:.0f} > {self._gate:.0f}) — "
                 f"{DELAYED_STOP_S:.1f}s confirm window")
        # dip Jarsis's volume during the window (gentle in focus/DND, where we resume)
        try:
            self.speaker.soft_pause(gentle=self.focus_mode)
        except Exception:
            pass
        from voice.thread_watch import spawn
        spawn("barge-delayed-stop", self._delayed_stop, log=self.log)

    def _do_real_stop(self):
        self.log("[BARGE] no cough / unexplained interrupt — confirmed, stopping")
        try:
            self.speaker.stop()
        except Exception:
            pass
        try:
            self.speaker.soft_resume()  # restore gain for the (now-stopped) stream
        except Exception:
            pass
        self.stopped = True
        if self.on_confirmed_stop:
            try:
                self.on_confirmed_stop(self.captured)
            except Exception as e:
                self.log(f"[BARGE] on_confirmed_stop error: {e}")

    def _do_cough_resume(self):
        self._fired = False
        self._active = False
        self._loud_frames = 0
        self.resumed_no_confirm = True
        try:
            self.speaker.soft_resume()
        except Exception:
            pass

    def _cough_open(self) -> bool:
        return (self.cough_detector is not None
                and self.cough_detector.is_cough_window_open())

    def _delayed_stop(self):
        ticks = int(DELAYED_STOP_S / 0.1)
        for _ in range(ticks):
            time.sleep(0.1)
            bt = self._barge_transcript.lower().strip("., !?")
            if bt in _STOP_WORDS:
                self.log(f"[BARGE] stop-phrase {bt!r} — stopping immediately")
                self._do_real_stop()
                return
            if self._cough_open():
                self.log("[BARGE] cough confirmed — resuming")
                self._do_cough_resume()
                return
        if self._cough_open():
            self.log("[BARGE] cough confirmed (window end) — resuming")
            self._do_cough_resume()
            return
        # focus/DND: 1.6s with no stop-phrase & no cough = ambient noise, not a
        # deliberate interrupt — resume rather than cut off.
        if self.focus_mode:
            self.log("[BARGE] focus/DND: no stop-phrase in window — noise, resuming")
            self._do_cough_resume()
            return
        self._do_real_stop()
