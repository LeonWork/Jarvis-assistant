"""
JARVIS ALWAYS-LISTENING PIPELINE  —  Deepgram streaming STT
True continuous-stream listener. The microphone is open from startup and never
closed. Raw 16 kHz / 16-bit PCM flows straight to Deepgram's streaming API and
transcripts arrive word-by-word. When Deepgram signals the end of an utterance
the final transcript is routed:

  - "jarvis" anywhere in the utterance      → respond (wake word stripped)
  - within CONVERSATIONAL_WINDOW after a    → respond (no wake word needed)
    Jarvis reply
  - otherwise                                → silently ignored

No wake-word chime, no mode switching, no local model to load — Jarvis is
listening the instant the process starts. Barge-in is immediate: if Leon speaks
loudly (above BARGE_IN_RMS) while Jarvis is talking, the speech cuts the audio
off and is transcribed as the next command.

The hallucination blocklist and filler filters are imported from voice.wake_word
(single source of truth — not rewritten here).
"""

import collections
import queue
import re
import sys
import time
import threading
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from config.config import (
    CONVERSATIONAL_WINDOW_SECONDS,
    BARGE_IN_RMS,
    DEEPGRAM_API_KEY,
    DEEPGRAM_MODEL,
    DEEPGRAM_LANGUAGE,
    PROXIMITY_THRESHOLD,
)

# Reuse the existing STT filters — single source of truth, do not rewrite.
from voice.wake_word import (
    _HALLUCINATION_BLOCKLIST,
    _FILLER_SOUNDS,
    _WAKE_WORD_NOISE,
    _log_discard,
)

# Silero VAD — used ONLY as a speech/non-speech confirmation on frames that have
# already cleared the RMS barge-in gate, so loud non-speech (TV/music) can't
# barge in. Falls back to pure RMS when disabled/unavailable (returns None).
from voice import silero_vad
from core import voice_latency


def _norm_words(text: str) -> list[str]:
    """Lowercase word tokens, punctuation stripped."""
    return re.findall(r"[a-z']+", text.lower())


def _meaningful_words(text: str) -> list[str]:
    """Words that aren't filler sounds or wake-word noise (len > 1)."""
    return [
        w for w in _norm_words(text)
        if w not in _FILLER_SOUNDS and w not in _WAKE_WORD_NOISE and len(w) > 1
    ]


def _is_all_filler(text: str) -> bool:
    """True if every word is a filler sound — 'mm', 'um uh', 'hmm', etc.
    (case-insensitive, punctuation ignored)."""
    words = _norm_words(text)
    if not words:
        return True
    return all(w in _FILLER_SOUNDS for w in words)


try:
    import pyaudio
    import numpy as np
    from deepgram import DeepgramClient
    from deepgram.core.events import EventType
    VOICE_AVAILABLE = True
except ImportError as e:
    VOICE_AVAILABLE = False
    print(f"⚠️  Always-listening deps missing ({e}). "
          f"Run: pip install pyaudio numpy deepgram-sdk")

SAMPLE_RATE = 16000
# 64ms frames (1024 samples @16kHz). Small enough for responsive barge-in RMS
# (~128ms reaction) but NOT so small that we flood Deepgram with sends. 30ms
# frames (33 sends/sec) overwhelmed the websocket and Deepgram closed the stream
# with error 1011 "no audio within timeout" in a reconnect storm — so 64ms it is.
MIC_CHUNK   = 1024

# Barge-in fires after this many CONSECUTIVE frames clear the (adaptive) gate.
BARGE_IN_FRAMES = 4         # ~256ms of sustained speech
BARGE_LOG_EVERY = 3         # ~3 × 64ms ≈ 190ms between [DBG BARGE] log lines

# Adaptive echo rejection. On open speakers Jarvis's own TTS echoes into the mic
# loudly (observed RMS 180–540), so a fixed low threshold makes him cut HIMSELF
# off. We can't fire on the first loud frame (that IS the echo onset), so each
# time Jarvis starts speaking we spend a short GRACE window LEARNING the echo
# level (peak-hold) with barge-in disabled. ElevenLabs' first audio arrives
# ~500ms after is_speaking flips, so the grace must be long enough to span that
# silence plus the echo ramp. After grace the gate is armed at
# max(BARGE_IN_RMS, echo_peak × FACTOR); only Leon clearly exceeding the echo
# fires it. The gate then tracks slow echo drift.
GRACE_FRAMES     = 22       # ~1.4s of echo learning before barge-in arms

# Latency instrumentation only — the RMS above which a frame is treated as
# "still carrying Leon's voice", used to timestamp the moment he stopped talking
# (the honest zero-point for voice-to-voice). Deliberately NOT a gating value:
# nothing branches on it, so an imprecise floor costs a little measurement
# accuracy and can never change what the pipeline actually does.
VOICED_RMS_FLOOR = 200.0
BARGE_IN_FACTOR  = 1.8      # Leon must exceed the learned echo by this much

# After Jarvis stops speaking, keep sending silence to Deepgram for this many
# frames so his speaker's reverb tail and audio-device buffer drain aren't
# transcribed as user input. 8 frames ≈ 512ms covers the drain window; the
# fragment filter handles any residual echo that slips through.
COOLDOWN_FRAMES  = 8

# Pre-roll buffer depth. Raw mic frames saved during silence-keepalive and
# replayed verbatim to Deepgram the instant barge-in fires, so the STT engine
# gets the speech that LED UP TO the trigger, not just the triggering frames.
BARGE_IN_PRE_ROLL_FRAMES = 6   # 6 × 64ms = 384ms of pre-barge context

# Minimum meaningful words to act on a NO-WAKE-WORD utterance inside the
# conversational window. 1 allows single-word replies ("thanks", "yes", "no",
# "send it") that occur naturally right after Jarvis speaks.
MIN_WINDOW_WORDS = 1

MAX_RECONNECT_ATTEMPTS = 3
RECONNECT_DELAY_S      = 2.0

# If this many consecutive conn.send() calls fail, the websocket is dead even if
# no Close/Error event fired — force a reconnect. 16 frames ≈ 1s @ 64ms frames.
SEND_FAILURE_LIMIT     = 16

# NOTE: macOS CoreAudio (AUHAL) refuses two simultaneous input streams in one
# process (err -10863). So barge-in CANNOT have its own dedicated PyAudio stream
# alongside the Deepgram stream — it must run on this single shared mic loop.
# To keep Deepgram alive AND stop Jarvis self-transcribing his own TTS, during
# playback we send SILENCE keepalive frames instead of the echo (and the real
# mic audio only once a barge-in is detected). Tune BARGE_IN_RMS in config.py.


class AlwaysListener:
    def __init__(self): 
        self.callback = None
        self._speaker = None
        self._running = False

        self.last_response_time = 0.0
        self.conversational_window_seconds = CONVERSATIONAL_WINDOW_SECONDS

        self._pending_transcript = None     # last is_final transcript awaiting UtteranceEnd
        self._final_time = 0.0              # time.time() when that final transcript arrived
        self._utterance_start = 0.0         # time.time() of the first word in this utterance

        self._barge_fired = False          # so one barge-in doesn't spam speaker.stop()
        self._barge_loud_frames = 0        # consecutive frames above the armed gate
        self._barge_log_count = 0          # throttles [DBG BARGE] logging
        self._play_frames = 0              # frames since this playback started (grace counter)
        self._echo_peak = 0.0              # learned peak echo RMS during the grace window
        self._barge_gate = 0.0             # armed firing threshold (0 = still in grace)
        self._was_speaking = False         # to detect the end-of-playback transition
        self._cooldown_frames = 0          # post-playback silence countdown
        self._reconnecting = False
        self._send_failures = 0            # consecutive Deepgram send failures
        self._dg_cm = None                 # the listen.v2 connect() context manager
        self._dg_reader = None             # thread running start_listening() (it blocks)

        self._cmd_queue = queue.Queue(maxsize=1)
        self._cmd_thread = threading.Thread(target=self._cmd_worker, daemon=True)
        self._cmd_thread.start()

        # Barge-in capture: True from when barge-in fires until the resulting
        # utterance is submitted. Prevents double-triggering within the same
        # command window and skips the post-playback cooldown so Leon's speech
        # flows straight into Deepgram without a 128ms silence gap.
        self._barge_in_active = False
        # Rolling buffer of raw mic frames accumulated during silence-keepalive.
        # Replayed to Deepgram when barge-in fires to give it the full utterance.
        self._pre_roll: collections.deque = collections.deque(
            maxlen=BARGE_IN_PRE_ROLL_FRAMES
        )

        # Cough detection — set by VoiceAssistant after init
        self._cough_detector = None   # CoughDetector instance (optional)
        self._resume_callback = None  # callable() — called when a cough transcript is discarded

        # Set by _on_utterance_end; read by _delayed_stop for early stop detection
        self._barge_transcript = ""

        # Modes — set by VoiceAssistant via on_command()
        self.quiet_mode    = False   # True → only specific wake phrases reach the callback
        self.ui_muted      = False   # True → quiet_mode was set by the UI mute button, not voice
        self.do_not_disturb = False  # True → conversational window ignored; wake word required

        # Per-utterance RMS accumulator for proximity gate
        self._utterance_rms_frames: list = []

        # Wall clock of the last mic frame that carried Leon's voice. This is the
        # zero-point for voice-to-voice latency: the instant he stopped talking,
        # not the (much later) instant Deepgram's silence timer admits he did.
        self._last_voiced_at: float = 0.0

        if not VOICE_AVAILABLE:
            print("⚠️  Always-listening unavailable — running in text mode")
            self.audio = None
            self.deepgram = None
            self.dg_connection = None
            self.stream = None
            return

        # No local model to load — Deepgram is a network service, so Jarvis is
        # ready the instant the process starts.
        # v7 takes api_key as a KEYWORD arg; the v3 positional form raises
        # "BaseClient.__init__() takes 1 positional argument".
        self.deepgram = DeepgramClient(api_key=DEEPGRAM_API_KEY)
        self.dg_connection = None
        self.audio = pyaudio.PyAudio()      # keep PyAudio for mic input
        self.stream = None
        print("🎤 Jarvis STT: Deepgram streaming (no model load).")

    # ── Public API ────────────────────────────────────────────

    def start(self, callback, speaker=None):
        """Open the mic + Deepgram stream and run in a daemon thread.

        callback(text, t0) is invoked with the cleaned transcript whenever Jarvis
        should respond. A bare wake word yields callback("") so the assistant can
        acknowledge ("Yeah?").
        """
        self.callback = callback
        self._speaker = speaker

        if not VOICE_AVAILABLE:
            print("⚠️  Always-listening unavailable — skipping mic loop")
            return None
        if not DEEPGRAM_API_KEY:
            print("⚠️  DEEPGRAM_API_KEY is empty — set it in .env. "
                  "Always-listening disabled.")
            return None

        self._running = True
        if not self._open_connection():
            print("⚠️  Deepgram connection lost — check API key and internet")
            self._running = False
            return None

        t = threading.Thread(target=self._mic_loop, daemon=True)
        t.start()

        # Warm the Silero model off the hot path so the first real barge-in
        # doesn't eat the one-time ~1.5s model load mid-sentence.
        if silero_vad.enabled():
            threading.Thread(
                target=lambda: silero_vad.speech_prob(b"\x00" * (MIC_CHUNK * 2)),
                daemon=True,
            ).start()

        print("✅ Jarvis is listening.")
        return t

    def update_last_response_time(self):
        """Called by the speaker when Jarvis finishes talking — opens the
        conversational window so Leon can reply without saying 'Jarvis'."""
        self.last_response_time = time.time()

    def stop(self):
        self._running = False
        if self.stream is not None:
            try:
                self.stream.stop_stream()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        if self.dg_connection is not None:
            # v2 has no finish(); the connection is a context manager we entered
            # by hand in _open_connection, so we exit it by hand here.
            try:
                self.dg_connection.send_close_stream()
            except Exception:
                pass
            try:
                if self._dg_cm is not None:
                    self._dg_cm.__exit__(None, None, None)
            except Exception:
                pass
            self.dg_connection = None
            self._dg_cm = None
        if self.audio is not None:
            try:
                self.audio.terminate()
            except Exception:
                pass

    # ── Deepgram connection ───────────────────────────────────

    def _open_connection(self) -> bool:
        """Open a Deepgram Flux (listen v2) websocket and register handlers.

        Flux replaces the old silence-timer endpointing wholesale. Nova-2 needed
        utterance_end_ms=1600 — a fixed 1.6s of silence before it would admit the
        sentence was over — and that dead air was the single largest cost in the
        whole voice pipeline. Flux decides turn-end from the speech itself, using
        acoustic + semantic context, so there is nothing to wait for.

        Measured on Leon's real speech (evals note in the commit message):
            "Jarvis, what time is it?"          EndOfTurn +311ms (conf 0.94)
            "What's on my calendar tomorrow?"   EndOfTurn +251ms (conf 0.88)
            "Remind me to call Daniel at four." EndOfTurn +885ms (conf 0.71)
        Median 311ms against 1600ms — ~1.3s off every single turn. (The 885ms one
        is the model earning its keep: "at four" might have continued "...thirty",
        so it held off and lowered its confidence rather than guessing.)
        """
        try:
            # connect() is a context manager. Enter it by hand and hold the CM so
            # stop()/_reconnect() can close it deterministically.
            self._dg_cm = self.deepgram.listen.v2.connect(
                model=DEEPGRAM_MODEL,             # flux-general-en
                encoding="linear16",              # raw PCM straight from PyAudio
                sample_rate=str(SAMPLE_RATE),     # v2 wants this as a string
            )
            self.dg_connection = self._dg_cm.__enter__()

            self.dg_connection.on(EventType.MESSAGE, self._on_message)
            self.dg_connection.on(EventType.ERROR, self._on_error)
            self.dg_connection.on(EventType.CLOSE, self._on_close)

            # start_listening() BLOCKS — it is the socket's read loop, not a
            # spawner. It must own a thread of its own or the mic loop never runs.
            self._dg_reader = threading.Thread(
                target=self.dg_connection.start_listening, daemon=True
            )
            self._dg_reader.start()

            print(f"✅ Deepgram Flux connected ({DEEPGRAM_MODEL})")
            return True
        except Exception as e:
            print(f"[ERR DG] Could not open Deepgram connection: {e}")
            return False

    # ── Mic loop ──────────────────────────────────────────────

    def _mic_loop(self):
        try:
            self.stream = self.audio.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=SAMPLE_RATE,
                input=True,
                frames_per_buffer=MIC_CHUNK,
            )
        except Exception as e:
            print(f"⚠️  Could not open microphone: {e}")
            return

        silence = b"\x00\x00" * MIC_CHUNK    # one frame of 16-bit PCM zeros

        while self._running:
            try:
                data = self.stream.read(MIC_CHUNK, exception_on_overflow=False)
            except Exception:
                continue

            # ── Live barge-in monitor + Deepgram feed ──
            # Every frame we send SOMETHING to Deepgram (real audio or silence)
            # so the stream never times out (error 1011). While Jarvis speaks we
            # send silence — keeping the connection alive without transcribing his
            # own TTS echo — and watch the mic RMS. The instant Leon's voice
            # clearly exceeds the echo baseline we cut the audio off and start
            # forwarding the real mic so his command transcribes.
            speaking = bool(self._speaker and getattr(self._speaker, "is_speaking", False))
            outgoing = data

            if speaking:
                # START gap: on the very first speaking frame, flush one silence
                # frame to Deepgram to interrupt any partial utterance it was
                # building from pre-playback ambient audio, then carry on.
                if not self._was_speaking:
                    # Fresh playback → clear Silero's streaming RNN state so this
                    # barge-in evaluation doesn't inherit stale temporal context.
                    silero_vad.reset()
                    conn = self.dg_connection
                    if conn is not None:
                        try:
                            conn.send(silence)
                        except Exception:
                            pass

                rms = self._rms(data)
                self._play_frames += 1
                self._barge_log_count += 1

                if self._play_frames <= GRACE_FRAMES:
                    # GRACE: learn the echo level, never fire barge-in. (The first
                    # ~500ms is silence before audio starts, then the echo ramps —
                    # peak-hold captures it.)
                    self._echo_peak = max(self._echo_peak, rms)
                    if self._play_frames == GRACE_FRAMES:
                        self._barge_gate = min(800.0, max(BARGE_IN_RMS, self._echo_peak * BARGE_IN_FACTOR))
                        print(f"[DBG BARGE] armed — echo_peak={self._echo_peak:.0f} "
                              f"gate={self._barge_gate:.0f}")
                    elif self._barge_log_count % BARGE_LOG_EVERY == 0:
                        print(f"[DBG BARGE] learning echo: RMS={rms:.0f} "
                              f"peak={self._echo_peak:.0f}")
                else:
                    # ARMED: fire only if Leon clearly exceeds the learned echo.
                    if self._barge_log_count % BARGE_LOG_EVERY == 0:
                        print(f"[DBG BARGE] mic RMS={rms:.0f} echo={self._echo_peak:.0f} "
                              f"fire>{self._barge_gate:.0f}")
                    # RMS pre-gate cleared? Confirm it's actually SPEECH with
                    # Silero before counting it toward barge-in. is_speech()==None
                    # (VAD off/unavailable) → trust RMS exactly as before, so the
                    # fallback is precisely the old behavior.
                    _rms_hot = rms > self._barge_gate
                    _fire_frame = _rms_hot
                    if _rms_hot and silero_vad.is_speech(data) is False:
                        _fire_frame = False   # loud, but NOT speech (TV/music/clap)
                        if self._barge_log_count % BARGE_LOG_EVERY == 0:
                            print(f"[DBG BARGE] Silero vetoed non-speech "
                                  f"(RMS={rms:.0f} > gate {self._barge_gate:.0f})")
                    if _fire_frame:
                        self._barge_loud_frames += 1
                        if (self._barge_loud_frames >= BARGE_IN_FRAMES
                                and not self._barge_fired
                                and not self._barge_in_active):
                            self._barge_fired = True
                            self._barge_in_active = True
                            print(f"[DBG BARGE] Barge-in fired — waiting 1.6s for cough check "
                                  f"(RMS={rms:.0f} > {self._barge_gate:.0f})")

                            # Immediately drop Jarvis's volume during the cough /
                            # stop-phrase window. In focus/DND mode use a GENTLE dip
                            # (still audible) — there we resume rather than stop, so a
                            # near-silent drop would feel like Jarvis cutting out every
                            # time you talk near him. Restored by soft_resume().
                            try:
                                self._speaker.soft_pause(
                                    gentle=bool(self.do_not_disturb or self.quiet_mode)
                                )
                            except Exception:
                                pass

                            # Snapshot pre-roll before the deque is cleared;
                            # replayed only if confirmed real barge-in.
                            pre_roll_snapshot = list(self._pre_roll)
                            self._pre_roll.clear()

                            _DELAY_STOP_WORDS = {
                                "stop", "jarvis stop", "shut up", "cancel",
                                "quiet", "nevermind", "stop talking",
                            }

                            def _do_cough_resume():
                                self._barge_fired           = False
                                self._barge_in_active       = False
                                self._barge_loud_frames     = 0
                                self._speaker.was_interrupted = False
                                try:
                                    self._speaker.soft_resume()
                                except Exception:
                                    pass
                                if self._resume_callback:
                                    try:
                                        self._resume_callback()
                                    except Exception as e:
                                        print(f"[DBG BARGE] resume_callback error: {e}")

                            def _do_real_stop(pre_roll):
                                print("[DBG BARGE] No cough detected — "
                                      "confirmed real barge-in, stopping")
                                try:
                                    self._speaker.stop()
                                except Exception:
                                    pass
                                try:
                                    self._speaker.soft_resume()
                                except Exception:
                                    pass
                                self.update_last_response_time()
                                _conn = self.dg_connection
                                if _conn and pre_roll:
                                    for _frame in pre_roll:
                                        self._utterance_rms_frames.append(
                                            self._rms(_frame)
                                        )
                                        try:
                                            _conn.send(_frame)
                                        except Exception:
                                            pass

                            def _delayed_stop(pre_roll=pre_roll_snapshot):
                                # Poll every 100ms for up to 1.6s (16 ticks).
                                # Exit early on stop phrase or confirmed cough.
                                self._barge_transcript = ""
                                for _ in range(16):
                                    time.sleep(0.1)

                                    # Early exit: stop phrase arrived from Deepgram
                                    bt = self._barge_transcript.lower().strip("., !?")
                                    if bt in _DELAY_STOP_WORDS:
                                        print(f"[DBG BARGE] Stop phrase detected early "
                                              f"({bt!r}) — stopping immediately")
                                        _do_real_stop(pre_roll)
                                        return

                                    # Early exit: cough confirmed before full 1.6s
                                    if (self._cough_detector is not None
                                            and self._cough_detector.is_cough_window_open()):
                                        label = self._cough_detector.last_cough_label()
                                        conf  = self._cough_detector._last_cough_conf
                                        print(f"[DBG BARGE] COUGH CONFIRMED early "
                                              f"({label} conf={conf:.2f}) — resuming")
                                        _do_cough_resume()
                                        return

                                # Full 1.6s elapsed — final cough check
                                if (self._cough_detector is not None
                                        and self._cough_detector.is_cough_window_open()):
                                    label = self._cough_detector.last_cough_label()
                                    conf  = self._cough_detector._last_cough_conf
                                    print(f"[DBG BARGE] COUGH CONFIRMED "
                                          f"({label} conf={conf:.2f}) — resuming")
                                    _do_cough_resume()
                                    return

                                # Focus / DND / quiet mode: reaching here means the
                                # 1.6s window elapsed with NO stop phrase and NO
                                # cough. In focus mode that's ambient noise (TV,
                                # people talking past Jarvis), NOT a deliberate
                                # interrupt — so restore volume and keep talking
                                # instead of cutting off. A real "Jarvis stop" still
                                # interrupts immediately via the early stop-phrase
                                # exit above, so focus mode stays interruptible on
                                # purpose — just no longer by noise alone. (Normal
                                # mode is unchanged: it still stops here.)
                                if self.do_not_disturb or self.quiet_mode:
                                    print("[DBG BARGE] Focus/DND: no stop phrase in "
                                          "1.6s window — treating as noise, resuming TTS")
                                    self._barge_fired        = False
                                    self._barge_in_active    = False
                                    self._barge_loud_frames  = 0
                                    self._speaker.was_interrupted = False
                                    try:
                                        self._speaker.soft_resume()
                                    except Exception:
                                        pass
                                    return

                                _do_real_stop(pre_roll)

                            threading.Thread(
                                target=_delayed_stop, daemon=True
                            ).start()
                    else:
                        self._barge_loud_frames = 0
                        # Echo (below the gate) only ever RAISES the gate, never
                        # lowers it — Jarvis's echo swings widely (1–700 RMS), and
                        # a decaying gate would dip during quiet gaps and then trip
                        # on the next loud echo word (self-cutoff). Monotonic gate
                        # stays safely above the loudest echo for this playback.
                        # Only track genuine below-gate echo here — NOT a loud
                        # non-speech frame Silero just vetoed (which would wrongly
                        # inflate the gate on external TV/room noise).
                        if not _rms_hot and rms > self._echo_peak:
                            self._echo_peak = rms
                            self._barge_gate = min(800.0, max(BARGE_IN_RMS, self._echo_peak * BARGE_IN_FACTOR))

                # Send real mic only once barge-in fired; otherwise silence keepalive
                # (keeps Deepgram alive without transcribing Jarvis's own TTS echo).
                if not self._barge_fired:
                    # Save real mic in the pre-roll ring buffer (only armed frames;
                    # grace frames are echo-heavy and not useful for replay).
                    if self._play_frames > GRACE_FRAMES:
                        self._pre_roll.append(data)
                    outgoing = silence
                else:
                    # Barge-in active — accumulate RMS so proximity gate sees the signal
                    self._utterance_rms_frames.append(rms)
                self._was_speaking = True
            else:
                if self._was_speaking:
                    # Barge-in: skip cooldown entirely so Leon's speech isn't swallowed.
                    # Normal end: apply cooldown to suppress Jarvis's reverb tail.
                    self._cooldown_frames = 0 if self._barge_in_active else COOLDOWN_FRAMES
                self._was_speaking = False
                self._barge_fired = False
                self._barge_loud_frames = 0
                self._barge_log_count = 0
                self._play_frames = 0
                self._echo_peak = 0.0
                self._barge_gate = 0.0
                self._pre_roll.clear()   # discard any pre-roll from this playback session

                if self._cooldown_frames > 0:
                    self._cooldown_frames -= 1
                    outgoing = silence     # swallow the reverb tail, don't transcribe it
                elif self._utterance_start:
                    # Accumulate real mic RMS for the proximity gate
                    _rms_now = self._rms(data)
                    self._utterance_rms_frames.append(_rms_now)
                    if _rms_now > VOICED_RMS_FLOOR:
                        self._last_voiced_at = time.time()

            conn = self.dg_connection
            if conn is not None:
                send_ok = False
                try:
                    # v2's send_media() returns None and RAISES on a dead socket,
                    # unlike v1's send(), which swallowed ConnectionClosed and
                    # returned False (the old 1011 log-storm trap). So here an
                    # exception — not a falsy return — is the failure signal. The
                    # _send_failures reconnect safety net below is kept exactly as
                    # it was; only the way we detect a dead socket has changed.
                    conn.send_media(outgoing)
                    send_ok = True
                except Exception:
                    send_ok = False

                if send_ok:
                    self._send_failures = 0
                else:
                    # Safety net: if the Close event was somehow missed, repeated
                    # send failures still trigger a reconnect instead of spamming
                    # a dead socket indefinitely.
                    self._send_failures += 1
                    if (self._send_failures >= SEND_FAILURE_LIMIT
                            and self._running and not self._reconnecting):
                        print(f"[ERR DG] {self._send_failures} consecutive send "
                              f"failures — forcing reconnect")
                        threading.Thread(target=self._reconnect, daemon=True).start()

    @staticmethod
    def _rms(frame: bytes) -> float:
        audio = np.frombuffer(frame, dtype=np.int16)
        if audio.size == 0:
            return 0.0
        return float(np.abs(audio).mean())

    # ── Deepgram event handlers ───────────────────────────────

    def _on_message(self, msg):
        """Flux TurnInfo handler.

        GOTCHA, and it cost an hour: the on(EventType.MESSAGE) callback hands you
        a plain DICT, not the typed model that recv() returns. getattr(msg,"event")
        silently yields None on a dict, so every event looks like a non-event and
        the pipeline goes quiet with no error anywhere. Read it as a mapping.

        Flux's events:
            StartOfTurn    — speech began
            Update         — running transcript, mid-turn
            EagerEndOfTurn — the turn is PROBABLY over (speculative-LLM hook; see below)
            TurnResumed    — false alarm, they kept talking (cancel any speculation)
            EndOfTurn      — the turn IS over, with the complete transcript
        """
        ev = msg.get("event") if isinstance(msg, dict) else getattr(msg, "event", None)
        if not ev:
            return

        if ev == "StartOfTurn":
            if not self._utterance_start:
                self._utterance_start = time.time()
            return

        if ev == "Update":
            interim = (msg.get("transcript") or "").strip() if isinstance(msg, dict) else ""
            if interim:
                print(f'[DBG DG] interim: "{interim}"')
            return

        if ev == "EndOfTurn":
            transcript = (msg.get("transcript") or "").strip()
            if not transcript:
                return
            now = time.time()
            conf = msg.get("end_of_turn_confidence")
            ms = (now - self._utterance_start) * 1000 if self._utterance_start else 0.0
            print(f'[TIMING] Flux EndOfTurn: "{transcript}" — {ms:.0f}ms '
                  f'(conf {conf:.2f})' if conf is not None else '')

            # Flux hands over the WHOLE turn in one transcript, so there is nothing
            # to accumulate. Feed the existing pipeline exactly as UtteranceEnd used
            # to — every downstream guard (hallucination blocklist, filler, cough
            # window, stale-transcript, barge-in, proximity) is preserved untouched.
            self._pending_transcript = transcript
            self._final_time = now
            self._on_utterance_end()
            return

        # EagerEndOfTurn / TurnResumed are deliberately unhandled for now. They are
        # the hook for speculative LLM start (fire Claude at EagerEndOfTurn, cancel
        # on TurnResumed), which would hide most of the 669-1102ms LLM first-token
        # cost that now dominates this pipeline. Real work, and a real correctness
        # problem — a speculative turn that gets cancelled must not have already
        # sent an email — so it is not being smuggled in here.
        return

    def _on_utterance_end(self, *args, **kwargs):
        transcript = self._pending_transcript
        if not transcript:
            return
        self._barge_transcript = transcript  # expose to _delayed_stop polling loop
        self._pending_transcript = None
        t0 = self._final_time
        self._utterance_start = 0.0

        # Snapshot and reset the per-utterance RMS accumulator
        rms_frames = self._utterance_rms_frames[:]
        self._utterance_rms_frames = []
        utterance_rms = float(np.mean(rms_frames)) if rms_frames else 0.0

        lower = transcript.lower()

        matched = next((p for p in _HALLUCINATION_BLOCKLIST if p in lower), None)
        if matched:
            print(f"🔇 Discarded (hallucination): {transcript!r}")
            _log_discard(transcript, f"hallucination_blocklist: '{matched}'", 0.0)
            return

        if _is_all_filler(transcript):
            print(f"🔇 Discarded (filler): {transcript!r}")
            _log_discard(transcript, "filler_only", 0.0)
            return

        if (self._cough_detector is not None
                and self._cough_detector.is_cough_window_open()
                and len(transcript.split()) <= 3):
            print(f"[DBG COUGH] Short utterance during cough window — discarding: {transcript!r}")
            _log_discard(transcript, "cough_window_short", 0.0)
            if self._resume_callback:
                try:
                    self._resume_callback()
                except Exception as e:
                    print(f"[DBG COUGH] resume_callback error: {e}")
            return

        if self._barge_in_active:
            print(f'[DBG BARGE] Barge-in utterance submitted: "{transcript}"')
            self._barge_in_active = False

        age = time.time() - self._final_time
        if age > 3.0 and utterance_rms < 200:
            print(f"[DBG AL] Discarding stale low-RMS transcript ({age:.1f}s, rms={utterance_rms:.0f}): {transcript!r}")
            return

        print(f'[TIMING] routing transcript: "{transcript}"')

        # Open the latency turn here — past every discard guard above, so a
        # hallucination / filler / cough-window reject never counts as a turn and
        # skews the numbers.
        #
        # Under Flux, `final` and `route` are the same instant: EndOfTurn hands us
        # the finished transcript and we route immediately, so the eot_wait span
        # collapses to ~0. Under Nova-2 it was ~1300ms of pure dead air — the
        # transcript sat in _pending_transcript while a silence timer ran out. The
        # real end-of-turn cost now lives in eot_detect (last_voiced → final),
        # which is Flux's own decision latency: ~311ms measured, vs 1600ms before.
        voice_latency.begin(
            transcript,
            provider=getattr(getattr(self, "_speaker", None), "tts_provider", ""),
            last_voiced=self._last_voiced_at,
        )
        voice_latency.mark("final", t0)
        voice_latency.mark("route")

        self._route(transcript, t0, utterance_rms)

    def _on_error(self, *args, **kwargs):
        error = kwargs.get("error") or (args[1] if len(args) > 1 else None) or "unknown"
        print(f"[ERR DG] Deepgram error: {error}")
        if self._running and not self._reconnecting:
            threading.Thread(target=self._reconnect, daemon=True).start()

    def _on_close(self, *args, **kwargs):
        """Deepgram closed the websocket (e.g. 1011 audio timeout). The SDK fires
        Close — NOT Error — for a clean ConnectionClosed, so without this handler
        the listener would keep send()ing into a dead socket forever and never
        reconnect (the 1011 log-spam storm)."""
        print("[DBG DG] Deepgram connection closed")
        if self._running and not self._reconnecting:
            threading.Thread(target=self._reconnect, daemon=True).start()

    def _reconnect(self):
        self._reconnecting = True
        # Detach the dead connection immediately so the mic loop sends to nothing
        # (instead of spamming ConnectionClosed errors) while we reconnect.
        dead = self.dg_connection
        self.dg_connection = None
        try:
            if dead is not None:
                dead.finish()
        except Exception:
            pass
        try:
            for attempt in range(1, MAX_RECONNECT_ATTEMPTS + 1):
                time.sleep(RECONNECT_DELAY_S)
                if not self._running:
                    return
                print(f"[DBG DG] reconnect attempt {attempt}/{MAX_RECONNECT_ATTEMPTS}")
                if self._open_connection():
                    self._send_failures = 0
                    print("✅ Deepgram reconnected")
                    return
            print("Deepgram connection lost — check API key and internet")
        finally:
            self._reconnecting = False

    # ── Routing (unchanged wake-word / conversational-window logic) ──

    def _route(self, transcript: str, t0: float = 0.0, utterance_rms: float = 0.0):
        text = transcript.strip()
        if not text:
            return
        lower = text.lower()

        # If a chat/WebSocket command is being processed right now, the same speech
        # that the browser's SpeechRecognition sent is also arriving here via
        # AlwaysListener. Suppress the AlwaysListener for the window set by the
        # web handler so we don't produce a duplicate response.
        suppress_until = getattr(self, "_chat_suppress_until", 0.0)
        if time.time() < suppress_until:
            print(f"[DBG AL] _route suppressed (chat in-flight): {text!r}")
            return

        print(f"[DBG AL] _route: {text!r}  rms={utterance_rms:.0f}  quiet={self.quiet_mode}  dnd={self.do_not_disturb}")

        # ── Quiet mode: only utterances that include "jarvis" reach the callback ─
        if self.quiet_mode:
            if "jarvis" in lower:
                stripped = self._command_after_wake(text)
                print(f"[DBG AL] Quiet mode — Jarvis addressed, passing through: {stripped!r}")
                self._enqueue(stripped or "", t0)
            else:
                print(f"[DBG AL] Quiet mode — ignored: {text!r}")
            return

        has_wake = "jarvis" in lower
        stripped = self._command_after_wake(text) if has_wake else text
        print(f'[DBG AL] stripped: "{text}" → "{stripped}"')

        # ── Do-not-disturb: window ignored; wake word required ─────────────────
        if self.do_not_disturb and not has_wake:
            print("[DBG AL] do_not_disturb active — wake word required")
            return

        # ── Busy guard: block window commands while VA is processing a request ──
        # Without this, a 20-second web search leaves the conversational window
        # open, and any ambient speech gets routed as a second command in parallel.
        # Wake-word commands always get through (they're explicit interrupts).
        if not has_wake:
            va = getattr(self.callback, "__self__", None)
            if va is not None and getattr(va, "processing", False):
                print(f"[DBG AL] VA busy — discarding non-wake utterance: {text!r}")
                return

        window_open = time.time() - self.last_response_time < self.conversational_window_seconds

        # ── Proximity gate: non-wake utterances outside conversational window ──
        if not has_wake and not window_open:
            if utterance_rms < PROXIMITY_THRESHOLD:
                print(f"[DBG AL] proximity gate: RMS={utterance_rms:.0f} below threshold — discarded")
                return
            else:
                print(f"[DBG AL] proximity gate: RMS={utterance_rms:.0f} passed")

        if has_wake:
            # Wake word present. Bare name (or wake + filler only) → ack;
            # any 1+ meaningful word → pass the remainder as the command.
            if not _meaningful_words(stripped):
                print("[DBG AL] Bare wake word — acknowledging")
                self._enqueue("", t0)
            else:
                # Drop queued follow-ups while VA is processing, except stops
                va = getattr(self.callback, "__self__", None)
                if va is not None and getattr(va, "processing", False):
                    stop_words = {"stop", "stop talking", "shut up", "cancel"}
                    if stripped.lower().strip() not in stop_words:
                        print(f"[DBG AL] VA busy — discarding wake command: {stripped!r}")
                        return
                print(f"[DBG AL] Wake command → {stripped!r}")
                self._enqueue(stripped, t0)
            return

        # No wake word — only respond inside the conversational window, and only
        # to a substantive utterance. Requiring ≥MIN_WINDOW_WORDS meaningful words
        # stops Jarvis answering stray one-word fragments, ambient chatter, and his
        # own echo tail (the "talking to himself" loop).
        if window_open:
            if utterance_rms < 80:
                print(f"[DBG AL] window open but RMS too low ({utterance_rms:.0f}) — ignored")
                return
            if len(_meaningful_words(text)) >= MIN_WINDOW_WORDS:
                print(f"[DBG AL] Conversational window open → {text!r}")
                self._enqueue(text, t0)
            else:
                print(f"[DBG AL] window open but fragment — ignored: {text!r}")
                _log_discard(text, "window_open_fragment", 0.0)
        else:
            print(f"[DBG AL] ignored: {text!r}")
            _log_discard(text, "no_wake_word_window_closed", 0.0)

    def _invoke(self, command: str, t0: float | None = None):
        if not self.callback:
            return
        try:
            self.callback(command, t0 if t0 is not None else 0.0)
        except TypeError:
            # Callback that takes only the command (e.g. simple test harness).
            self.callback(command)
        except Exception as e:
            print(f"⚠️  Command handler error: {e}")

    def _enqueue(self, command: str, t0: float):
        try:
            self._cmd_queue.put_nowait((command, t0))
        except queue.Full:
            print(f"[DBG AL] Command queue full — dropping: {command!r}")

    def _cmd_worker(self):
        while True:
            command, t0 = self._cmd_queue.get()
            try:
                self._invoke(command, t0)
            except Exception as e:
                # Full traceback: this worker is the only thing draining the
                # command queue, so a swallowed error here is invisible and the
                # message alone rarely says where it came from.
                import traceback
                print(f"[DBG AL] cmd_worker error: {e}")
                traceback.print_exc()

    @staticmethod
    def _strip_wake(text: str) -> str:
        """Remove 'jarvis' and 'hey/ok/okay/yo jarvis' anywhere in the text
        (start, middle, or end), returning the bare command."""
        t = re.sub(r'\b(hey|ok|okay|yo)\s+jarvis\b', ' ', text, flags=re.IGNORECASE)
        t = re.sub(r'\bjarvis\b', ' ', t, flags=re.IGNORECASE)
        t = re.sub(r'\s+', ' ', t).strip(" ,.!?")
        return t

    @classmethod
    def _command_after_wake(cls, text: str) -> str:
        """Return the command following the LAST 'jarvis' mention. This drops any
        ambient/TV speech that got glued on before Leon addressed Jarvis (e.g.
        "...murder mystery two. Hey Jarvis, can you check..." → "can you check...").
        If nothing meaningful follows the wake word (wake word at the end), fall
        back to stripping it in place."""
        matches = list(re.finditer(r'\bjarvis\b', text, flags=re.IGNORECASE))
        if matches:
            after = re.sub(r'\s+', ' ', text[matches[-1].end():]).strip(" ,.!?")
            if _meaningful_words(after):
                return after
        return cls._strip_wake(text)


if __name__ == "__main__":
    def on_command(text, t0=0.0):
        print(f"🟢 Command: {text!r}")

    al = AlwaysListener()
    al.start(on_command)
    try:
        while True:
            time.sleep(0.1)
    except KeyboardInterrupt:
        al.stop()
