"""
JARVIS WAKE WORD DETECTOR
Continuous sounddevice stream — switches between detect/record mode
so commands said in the same breath as "Hey Jarvis" are captured.

BUG FIX (2026-06-05): Added speech_detected flag so silence counting
only begins after the user's voice is actually detected. Previously,
silent_ms accumulated from the moment recording started; in a quiet room
where the activation chime doesn't bleed into the mic the recording
terminated after ~1 s of pre-speech silence and was discarded as empty,
leaving Leon's command unheard.
"""

import numpy as np
import threading
import subprocess
import tempfile
import wave
import os
import re
import time
import sys
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from config.config import WHISPER_MODEL

# Silero VAD — speech/non-speech confirmation on frames that already cleared the
# RMS gate, so loud non-speech doesn't count as speech onset / a follow-up
# command. Falls back to pure RMS when disabled/unavailable (returns None).
from voice import silero_vad

try:
    import sounddevice as sd
    SOUNDDEVICE_AVAILABLE = True
except ImportError:
    SOUNDDEVICE_AVAILABLE = False
    print("⚠️  sounddevice not installed")

try:
    from openwakeword.model import Model
    WAKE_WORD_AVAILABLE = True
except ImportError:
    WAKE_WORD_AVAILABLE = False
    print("⚠️  openwakeword not installed")

SAMPLE_RATE    = 16000
CHUNK_SIZE     = 1280
SILENCE_THRESH = 300      # RMS below this = silence
SILENCE_DUR    = 1.0      # seconds of silence to stop recording
MAX_RECORD_S   = 12       # hard ceiling
DETECT_THRESH  = 0.85     # wake word confidence threshold
MIN_SPEECH_MS  = 400      # discard recordings shorter than this after speech detection

# ── STT hallucination filters ────────────────────────────────

_NO_SPEECH_THRESHOLD = 0.60   # lowered from 0.80 — tiny.en passes junk at 0.50–0.79

_HALLUCINATION_BLOCKLIST: frozenset[str] = frozenset({
    "thank you for watching",
    "thanks for watching",
    "please subscribe",
    "like and subscribe",
    "don't forget to subscribe",
    "subscribe to my channel",
    "hit the like button",
    "see you in the next video",
    "click the bell",
    "for more videos",
    "in the next video",
    "comment down below",
    "smash the like",
})

_FILLER_SOUNDS: frozenset[str] = frozenset({
    "mm", "mmm", "mmmm", "mhm", "mhmm", "mmhmm", "hmm", "hmmm", "hm",
    "um", "umm", "ummm", "uh", "uhh", "uhhuh", "uhuh",
    "ah", "ahh", "ahhh", "er", "err", "errr", "erm",
    "oh", "ohh", "huh", "eh", "ew", "ow", "ugh", "meh",
})

# Words that are wake-word noise, not meaningful commands
_WAKE_WORD_NOISE: frozenset[str] = frozenset({
    "jarvis", "hey", "ok", "okay", "hi", "yo",
})

# Wake-word-only transcripts that should be silently discarded
_WAKE_WORD_DISCARD: frozenset[str] = frozenset({
    "jarvis", "hey jarvis", "hey", "ok jarvis", "okay jarvis",
    "ok", "okay", "yo jarvis", "hi jarvis", "hi",
    "jarvis.", "hey jarvis.", "ok jarvis.", "okay jarvis.",
})


def _is_filler_only(text: str) -> bool:
    words = re.sub(r"[^a-z\s''-]", "", text.lower()).split()
    meaningful = [
        w for w in words
        if w not in _FILLER_SOUNDS
        and w not in _WAKE_WORD_NOISE
        and len(w) > 1
    ]
    return len(meaningful) < 2


# ── Discard logging ───────────────────────────────────────────

_discard_table_ready = False


def _ensure_discard_table():
    global _discard_table_ready
    if _discard_table_ready:
        return
    try:
        sys.path.append(str(Path(__file__).parent.parent))
        from memory.memory import get_connection
        conn = get_connection()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stt_discards (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp       TEXT    NOT NULL,
                transcript      TEXT    NOT NULL,
                reason          TEXT    NOT NULL,
                no_speech_prob  REAL    NOT NULL DEFAULT 0.0
            )
        """)
        conn.commit()
        conn.close()
        _discard_table_ready = True
    except Exception:
        pass


def _log_discard(transcript: str, reason: str, no_speech_prob: float = 0.0):
    _ensure_discard_table()
    try:
        from memory.memory import get_connection
        conn = get_connection()
        conn.execute(
            "INSERT INTO stt_discards (timestamp, transcript, reason, no_speech_prob) "
            "VALUES (?, ?, ?, ?)",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), transcript, reason, no_speech_prob),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def _strip_wake_word(text: str) -> str:
    # Strip "hey/ok/okay jarvis" prefix
    text = re.sub(r'^(hey|ok|okay)[\s,]*jarvis[\s,]*', '', text.strip(), flags=re.IGNORECASE).strip()
    # Also strip bare "jarvis" prefix (Whisper often transcribes the wake word itself)
    text = re.sub(r'^jarvis[\s,]+', '', text, flags=re.IGNORECASE).strip()
    return text


class JarvisWakeWord:
    def __init__(self):
        self.model    = None
        self.callback = None
        self._speaker = None

        if not WAKE_WORD_AVAILABLE or not SOUNDDEVICE_AVAILABLE:
            print("⚠️  Wake word unavailable")
            return

        self._conv_until: float = 0.0
        self._whisper = None
        self._enter_record_after_stop = False

        try:
            self.model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
            print("✅ Wake word 'Hey Jarvis' ready")
        except Exception as e:
            print(f"⚠️  hey_jarvis load error: {e}")
            try:
                self.model = Model(inference_framework="onnx")
                print("✅ Wake word ready (default model)")
            except Exception as e2:
                print(f"⚠️  Wake word model error: {e2}")

    def start(self, callback, speaker=None) -> threading.Thread | None:
        if not self.model:
            print("Wake word unavailable — skipping")
            return None
        self.callback = callback
        self._speaker = speaker
        threading.Thread(target=self._get_whisper, daemon=True).start()
        t = threading.Thread(target=self._listen_loop, daemon=True)
        t.start()
        return t

    def _listen_loop(self):
        chunk_ms = (CHUNK_SIZE / SAMPLE_RATE) * 1000  # ms per chunk (~80 ms)

        state = {
            'mode':            'detect',
            'frames':          [],
            'silent_ms':       0.0,
            'speech_detected': False,   # KEY FIX: True once RMS >= speech_rms_thresh seen in record mode
            'record_skip_ms':  0.0,     # blank buffer after tink — skip this many ms before recording
            'speech_rms_thresh': float(SILENCE_THRESH),  # adaptive: calibrated from wake word chunk RMS
            'stop_frames':     [],
            'stop_ms':         0.0,
            'speech_started':  0.0,
            't0':              0.0,
            '_dbg_frame':      0,       # debug frame counter
        }

        def audio_callback(indata, frames, time_info, status):
            audio = np.frombuffer(indata, dtype=np.int16)
            state['_dbg_frame'] += 1

            if state['mode'] == 'detect':
                if self._speaker and self._speaker.is_speaking:
                    if state['speech_started'] == 0.0:
                        state['speech_started'] = time.time()
                    elif time.time() - state['speech_started'] > 2.0:
                        state['stop_frames'].append(audio.copy())
                        state['stop_ms'] += chunk_ms
                        if state['stop_ms'] >= 400:
                            frames_copy = state['stop_frames'][:]
                            state['stop_frames'] = []
                            state['stop_ms'] = 0.0
                            threading.Thread(
                                target=self._check_stop,
                                args=(frames_copy,),
                                daemon=True
                            ).start()
                else:
                    state['speech_started'] = 0.0
                    state['stop_frames'] = []
                    state['stop_ms'] = 0.0

                    # After an interrupt, open a clean record window
                    if self._enter_record_after_stop:
                        self._enter_record_after_stop = False
                        print("[DBG WW] Entering record mode after interrupt")
                        state['mode']            = 'record'
                        state['frames']          = []
                        state['silent_ms']       = 0.0
                        state['speech_detected'] = False
                        return

                    # Conversational mode: higher RMS threshold to avoid TV bleed,
                    # plus Silero confirmation so non-speech bleed above the RMS
                    # threshold isn't treated as a follow-up command (None → RMS
                    # only, as before).
                    if time.time() < self._conv_until:
                        rms = float(np.abs(audio).mean())
                        if rms > 600 and silero_vad.is_speech(audio.tobytes()) is not False:
                            print(f"[DBG WW] Follow-up command detected (RMS: {rms:.0f})")
                            self._conv_until = 0.0
                            state['mode']            = 'record'
                            state['frames']          = [audio.copy()]
                            state['silent_ms']       = 0.0
                            state['speech_detected'] = True  # already speaking
                            return

                # Normal wake word detection
                prediction = self.model.predict(audio)
                for ww, score in prediction.items():
                    if score > DETECT_THRESH:
                        print(f"🎤 Wake word detected! ({ww}: {score:.2f})")
                        self._conv_until = 0.0
                        if self._speaker and self._speaker.is_speaking:
                            self._speaker.stop()
                        # Calibrate speech threshold from the actual wake word chunk RMS
                        ww_rms = float(np.abs(audio).mean())
                        adaptive_thresh = max(20.0, ww_rms * 0.40)
                        print(f"[DBG WW] Wake word RMS: {ww_rms:.0f} → adaptive speech thresh: {adaptive_thresh:.0f}")
                        state['mode']              = 'record'
                        state['frames']            = []
                        state['silent_ms']         = 0.0
                        state['speech_detected']   = False
                        state['record_skip_ms']    = 300.0  # 300ms blank buffer — let tink play out
                        state['speech_rms_thresh'] = adaptive_thresh
                        threading.Thread(target=self._chime, daemon=True).start()
                        print("[DBG WW] Recording started — 300ms blank, then waiting for speech")
                        break

            elif state['mode'] == 'record':
                # Blank buffer: discard audio during chime/tink window
                if state['record_skip_ms'] > 0:
                    state['record_skip_ms'] = max(0.0, state['record_skip_ms'] - chunk_ms)
                    return

                state['frames'].append(audio.copy())
                rms = float(np.abs(audio).mean())

                # Debug: log RMS every ~1 s
                if len(state['frames']) % 13 == 1:
                    print(f"[DBG MIC] frame={len(state['frames'])} RMS={rms:.0f} "
                          f"speech_detected={state['speech_detected']} "
                          f"silent_ms={state['silent_ms']:.0f}")

                # Detect speech onset using adaptive threshold (calibrated from
                # wake word RMS), then confirm it's actually SPEECH with Silero so
                # loud non-speech (TV/music) doesn't start/extend a recording.
                # is_speech()==None (VAD off/unavailable) → trust RMS as before.
                _rms_hot = rms >= state['speech_rms_thresh']
                _is_speech_frame = _rms_hot
                if _rms_hot and silero_vad.is_speech(audio.tobytes()) is False:
                    _is_speech_frame = False
                if _is_speech_frame:
                    if not state['speech_detected']:
                        print(f"[DBG VAD] Speech start detected (RMS: {rms:.0f} ≥ thresh {state['speech_rms_thresh']:.0f})")
                    state['speech_detected'] = True
                    state['silent_ms'] = 0.0
                elif state['speech_detected']:
                    # Only count silence AFTER speech has started
                    state['silent_ms'] += chunk_ms

                total_ms = len(state['frames']) * chunk_ms

                if state['speech_detected'] and state['silent_ms'] >= SILENCE_DUR * 1000 and total_ms > 400:
                    print(f"[DBG VAD] Speech end — {total_ms:.0f}ms recorded, "
                          f"{state['silent_ms']:.0f}ms silence — triggering Whisper")
                    state['mode'] = 'process'
                    state['t0']   = time.time()
                elif total_ms >= MAX_RECORD_S * 1000:
                    if state['speech_detected']:
                        print(f"[DBG VAD] Max record time ({MAX_RECORD_S}s) — triggering Whisper")
                        state['mode'] = 'process'
                        state['t0']   = time.time()
                    else:
                        # No speech in MAX_RECORD_S seconds: discard, don't waste Whisper
                        print(f"[DBG VAD] Max record time ({MAX_RECORD_S}s) — NO speech detected, discarding")
                        state['frames']          = []
                        state['silent_ms']       = 0.0
                        state['speech_detected'] = False
                        state['mode']            = 'detect'
                        try:
                            self.model.reset()
                        except Exception:
                            pass

        try:
            with sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype=np.int16,
                blocksize=CHUNK_SIZE,
                callback=audio_callback,
            ):
                print("👂 Listening for 'Hey Jarvis'...")
                while self.model:
                    if state['mode'] == 'process':
                        frames = state['frames'][:]
                        t0     = state['t0']
                        state['frames']          = []
                        state['silent_ms']       = 0.0
                        state['speech_detected'] = False
                        state['mode']            = 'detect'
                        try:
                            self.model.reset()
                        except Exception:
                            pass
                        threading.Thread(
                            target=self._handle_command,
                            args=(frames, t0),
                            daemon=True
                        ).start()
                        print("👂 Listening for 'Hey Jarvis'...")
                    time.sleep(0.05)
        except Exception as e:
            print(f"⚠️  Wake word stream error: {e}")

    def _handle_command(self, frames: list, t0: float = 0.0):
        """Transcribe captured audio, apply hallucination filters, invoke callback."""
        duration_ms = len(frames) * (CHUNK_SIZE / SAMPLE_RATE) * 1000
        print(f"[DBG WW] _handle_command() — {len(frames)} frames "
              f"({duration_ms:.0f}ms audio)")
        if not frames:
            print("[DBG WW] No frames — returning")
            return
        # Reject clips that are too short to contain a real command
        if duration_ms < MIN_SPEECH_MS:
            print(f"[DBG WW] Too short ({duration_ms:.0f}ms < {MIN_SPEECH_MS}ms) — discarding")
            return

        audio_data = np.concatenate(frames).astype(np.int16)
        print(f"[DBG WW] Whisper transcription triggered — "
              f"{len(audio_data) / SAMPLE_RATE:.1f}s audio")
        t_whisper = time.time()
        text, no_speech_prob = self._transcribe(audio_data)
        print(f"[DBG WW] Transcription result: {text!r}  "
              f"no_speech_prob={no_speech_prob:.3f}  "
              f"({(time.time()-t_whisper)*1000:.0f}ms)")
        if not text:
            print("[DBG WW] Empty transcript — discarding")
            return

        text = _strip_wake_word(text)
        if not text or len(text) < 2:
            print(f"[DBG WW] Text too short after strip — discarding")
            return

        lower = text.lower()

        # Discard if the entire transcript is just wake-word noise (e.g. "Jarvis." "Hey.")
        if lower.strip("., ") in _WAKE_WORD_DISCARD:
            print(f"[DBG WW] Wake-word-only transcript — discarding: {text!r}")
            _log_discard(text, "wake_word_only", no_speech_prob)
            return

        if no_speech_prob > _NO_SPEECH_THRESHOLD:
            reason = f"no_speech_prob={no_speech_prob:.3f} > {_NO_SPEECH_THRESHOLD}"
            print(f"🔇 Discarded (silence): {text!r}  [{reason}]")
            _log_discard(text, reason, no_speech_prob)
            return

        matched = next((p for p in _HALLUCINATION_BLOCKLIST if p in lower), None)
        if matched:
            reason = f"hallucination_blocklist: matched '{matched}'"
            print(f"🔇 Discarded (hallucination): {text!r}")
            _log_discard(text, reason, no_speech_prob)
            return

        if _is_filler_only(text):
            reason = "filler_only: fewer than 2 meaningful words"
            print(f"🔇 Discarded (filler): {text!r}")
            _log_discard(text, reason, no_speech_prob)
            return

        print(f"📝 Heard: {text!r}")
        print(f"[DBG WW] Calling voice callback with: {text!r}")
        if self.callback:
            try:
                self.callback(text, t0=t0)
            except Exception as e:
                print(f"⚠️  Command handler error: {e}")
            if self._conv_until >= 0 and not (self._speaker and self._speaker._stop_event.is_set()):
                self._conv_until = time.time() + 8
                print("💬 Conversational mode — 8s window")

    def _check_stop(self, frames: list):
        """Energy-based interrupt — stop speech, open clean record window."""
        audio_data = np.concatenate(frames).astype(np.int16)
        rms = float(np.abs(audio_data).mean())
        if rms > 800:
            print(f"🛑 Voice interrupt (RMS: {rms:.0f}) — speak your command now")
            self._conv_until = -1.0
            if self._speaker:
                self._speaker.stop()
            self._enter_record_after_stop = True

    def _get_whisper(self):
        if self._whisper is None:
            import whisper
            print(f"🎤 Loading Whisper {WHISPER_MODEL} — this takes a moment...")
            self._whisper = whisper.load_model(WHISPER_MODEL)
            print(f"✅ Whisper {WHISPER_MODEL} ready")
        return self._whisper

    def _transcribe(self, audio: np.ndarray) -> tuple[str, float]:
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                with wave.open(f.name, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(SAMPLE_RATE)
                    wf.writeframes(audio.tobytes())
                path = f.name
            model = self._get_whisper()
            result = model.transcribe(path, language="en")
            os.unlink(path)
            text = result["text"].strip()
            segments = result.get("segments") or []
            no_speech_prob = max(
                (s.get("no_speech_prob", 0.0) for s in segments),
                default=0.0,
            )
            return text, no_speech_prob
        except Exception as e:
            print(f"⚠️  Transcription error: {e}")
            return "", 0.0

    def _chime(self):
        # Tink/chime removed — the always-listening pipeline has no activation
        # sound. Kept as a no-op so any legacy caller stays harmless.
        return

    def stop(self):
        self.model = None


if __name__ == "__main__":
    def on_command(text):
        print(f"🟢 Command: {text}")

    ww = JarvisWakeWord()
    ww.start(on_command)
    try:
        while True:
            time.sleep(0.1)
    except KeyboardInterrupt:
        ww.stop()
