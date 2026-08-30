"""LocalSpeaker — fully-local TTS sink, drop-in for JarvisSpeaker.

Two pieces:
  • ChunkedKokoroPlayer — the low-level engine (P2/P4): split text into CLAUSE
    chunks, synthesize each via Kokoro `create()` in a background worker, push
    audio into a FIFO drained by a sounddevice OutputStream callback so chunk 1
    plays while chunk 2+ still synthesize. First-audio latency = chunk-1 synth
    only. `stop()` aborts mid-chunk within ~one block.
  • LocalSpeaker(JarvisSpeaker) — reuses JarvisSpeaker's gen_id / reset() /
    soft_pause() / soft_resume() / _emit_state() / text-normalisation / listener
    window bookkeeping VERBATIM, and overrides only speak()/speak_stream()/stop()
    to drive the local engine instead of ElevenLabs. soft_pause/soft_resume are
    inherited unchanged because they dip macOS system output volume, which affects
    the Kokoro playback too.

Runs in the main .venv (voice ONNX bundle installed there for the P5 cutover).
Gated behind JARVIS_LOCAL_VOICE — see voice_assistant.py.
"""
from __future__ import annotations

import collections
import queue
import re
import threading
import time
import traceback

import numpy as np

try:
    import sounddevice as sd
except Exception:  # pragma: no cover - only when audio libs missing
    sd = None

from voice.speaker import JarvisSpeaker
from core import voice_latency

TTS_RATE = 24_000  # Kokoro native output rate


def _device_output_rate() -> int:
    """Native sample rate of the current default output device.

    We resample Kokoro's 24 kHz up to THIS and open the stream at THIS, so
    CoreAudio never runs its own output rate converter — that converter, engaged
    whenever we opened at a non-native 24 kHz on a 48 kHz device (and doubly so
    with the 16 kHz mic stream also open on the same device), was the source of
    the intermittent "static". Queried per stream-open so a mid-session device
    change (Bluetooth headphones, etc.) is picked up on the next turn. Falls
    back to Kokoro's own rate if the query fails — never worse than before.
    """
    try:
        info = sd.query_devices(kind="output")
        rate = int(round(float(info["default_samplerate"])))
        return rate if rate > 0 else TTS_RATE
    except Exception:
        return TTS_RATE


def resample_to_device(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """High-quality resample of float32 audio, no-op when rates already match.
    Uses soxr — the same resampler the mic path uses — so quality is
    deterministic rather than dependent on CoreAudio's device state."""
    if dst_rate == src_rate:
        return samples
    import soxr
    return np.asarray(soxr.resample(samples, src_rate, dst_rate), dtype=np.float32)

# Clause-level chunking (P4): cut at . ! ? , ; : boundaries, forward-merge any
# chunk shorter than MIN_CHUNK_WORDS so no tiny fragment synthesizes alone. This
# is what lets a long comma-spliced reply start speaking after ~1 clause instead
# of after the whole sentence (P3 finding; P4 measured 3183ms→1329ms first audio).
MIN_CHUNK_WORDS = 4
_CHUNK_END = re.compile(r"[.!?,;:]['\")\]]?(?=\s|$)")

# Seconds of ZERO progress (no samples synthesized, none played) before we call
# the output device dead and abandon the utterance.
#
# This exists because of the 2026-07-24 hang: a PortAudio output stream can stop
# invoking its callback without raising — a macOS output-device change mid-
# playback does it — and wait() used to spin on that forever. speak() then never
# returned, LocalSpeaker.is_speaking stayed True, and LocalListener._proc_loop
# (which routes frames to barge-in instead of the segmenter while is_speaking)
# never transcribed again. The assistant went deaf with the mic still open, at
# ~3.4% CPU, with no exception anywhere.
#
# Keyed on lack of PROGRESS, not on elapsed time, so a legitimately long reply is
# never cut off — only a device that has genuinely stopped moving audio.
STALL_TIMEOUT = 5.0


# ── espeak's spurious word-final /h/ ─────────────────────────────────────────
# English has no word-final /h/ phoneme — /h/ only occurs syllable-initially —
# but espeak-ng emits one for interjections, most importantly "yeah":
#
#     "Yeah?" -> jˈɛh?        "Yes?" -> jˈɛs?
#
# Kokoro renders that trailing h as a distinct post-vowel aspiration, so the
# bare-wake ack came out as "yeahhuh": its energy envelope decayed to rms 0.0722
# at 0.36s then rose back to 0.1402 at 0.40s — a whole second vocalisation
# tacked onto the end of the word, 100% reproducible because it is baked into
# the phoneme string.
#
# Anchored to real word ends (end-of-string, whitespace, punctuation) rather
# than "not followed by a vowel": the looser rule also ate the legitimate
# mid-word /h/ in "ahead" (ɐhˈɛd), whose h is followed by a stress mark.
_VOWEL_PHONEMES = "ɛɑɔʊʌəɐæɪiuɜoeaː"
_WORD_FINAL_H = re.compile(
    f"(?<=[{_VOWEL_PHONEMES}])h(?=$|[\\s,.;:!?…\\-)\\]\"'])"
)


def repair_word_final_h(phonemes: str) -> str:
    """Drop word-final /h/ from an espeak phoneme string. No-op when there is
    none, which is the overwhelming majority of real replies."""
    return _WORD_FINAL_H.sub("", phonemes)


def _wordcount(s: str) -> int:
    return len(s.split())


def split_chunks(text: str, min_words: int = MIN_CHUNK_WORDS) -> list[str]:
    text = text.strip()
    chunks: list[str] = []
    pos = 0
    carry = ""
    for m in _CHUNK_END.finditer(text):
        seg = (carry + text[pos:m.end()]).strip()
        pos = m.end()
        if _wordcount(seg) >= min_words:
            chunks.append(seg)
            carry = ""
        else:
            carry = seg + " "
    tail = (carry + text[pos:]).strip()
    if tail:
        if chunks and _wordcount(tail) < min_words:
            chunks[-1] = chunks[-1] + " " + tail
        else:
            chunks.append(tail)
    return chunks or ([text] if text else [])


class ChunkedKokoroPlayer:
    """Gapless clause-chunked Kokoro playback with immediate stop().

    Lifecycle: start() → feed(text)…/finish()  (or speak(text)) → wait().
    Thread model (P2 GIL finding): the sounddevice callback is a Python function
    sharing the GIL with the synth worker, so the output stream is opened only
    AFTER chunk 1 is buffered (full-chunk lead) — never spins on an empty buffer.
    """

    def __init__(self, kokoro, voice: str, lang: str, blocksize: int = 512):
        self._kok = kokoro
        self._voice = voice
        self._lang = lang
        self._blocksize = blocksize
        # Device-native output rate; resolved at start() so it tracks the live
        # default device. Kokoro's 24 kHz is resampled up to this, and the
        # stream opens at this, so CoreAudio never resamples the output.
        self._device_rate = TTS_RATE

        self._buf: collections.deque[np.ndarray] = collections.deque()
        self._lock = threading.Lock()
        self._chunk_q: queue.Queue[str] = queue.Queue()
        self._pending = ""

        self._stream = None
        self._synth_thread: threading.Thread | None = None
        self._synth_active = threading.Event()
        self._feed_done = threading.Event()
        self._stop_flag = threading.Event()

        self.underruns = 0
        self.samples_synth = 0
        self.samples_played = 0
        self.stalled = False          # output device stopped moving audio
        self.synth_error: str | None = None
        self.ttfa_ms: float | None = None
        self._t_start = 0.0
        self._first_audio_seen = False
        self._on_first_audio = None  # called once, from the audio callback

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            buffered = sum(len(b) for b in self._buf)
        return self._synth_active.is_set() or buffered > 0

    # ── playback callback (PortAudio thread) ─────────────────
    def _callback(self, outdata, frames, time_info, status):  # noqa: ANN001
        if self._stop_flag.is_set():
            outdata.fill(0)
            raise sd.CallbackStop
        out = np.zeros(frames, dtype=np.float32)
        got = 0
        with self._lock:
            while got < frames and self._buf:
                blk = self._buf[0]
                take = min(len(blk), frames - got)
                out[got:got + take] = blk[:take]
                got += take
                if take == len(blk):
                    self._buf.popleft()
                else:
                    self._buf[0] = blk[take:]
        outdata[:, 0] = out
        if got > 0:
            if self.ttfa_ms is None:
                self.ttfa_ms = (time.perf_counter() - self._t_start) * 1000.0
                cb = self._on_first_audio
                if cb is not None:
                    self._on_first_audio = None
                    try:
                        cb()
                    except Exception:
                        pass
            self._first_audio_seen = True
            self.samples_played += got
        if got < frames and self._first_audio_seen and self._synth_active.is_set():
            self.underruns += 1
        if got == 0 and not self._synth_active.is_set():
            raise sd.CallbackStop

    def _synth(self, chunk: str):
        """Synthesize one chunk, repairing espeak's spurious word-final /h/.

        Falls through to the plain text path whenever the repair changes
        nothing, so ordinary replies synthesize exactly as they did before —
        the phoneme path is engaged only for the utterances that need it.
        """
        tok = getattr(self._kok, "tokenizer", None)
        if tok is not None:
            try:
                phonemes = tok.phonemize(chunk)
                fixed = repair_word_final_h(phonemes)
                if fixed != phonemes:
                    return self._kok.create(fixed, voice=self._voice,
                                            lang=self._lang, is_phonemes=True)
            except Exception as e:
                # Never let a pronunciation nicety cost us the utterance.
                print(f"[DBG LOCAL-TTS] phoneme repair skipped for "
                      f"{chunk[:40]!r}: {e}")
        return self._kok.create(chunk, voice=self._voice, lang=self._lang)

    def _open_stream(self):
        self._stream = sd.OutputStream(
            samplerate=self._device_rate, channels=1, dtype="float32",
            blocksize=self._blocksize, callback=self._callback,
        )
        self._stream.start()

    def _synth_worker(self):
        # Everything is inside try/finally: _synth_active MUST be cleared even if
        # this thread dies, because the player's is_speaking is derived from it
        # and a stranded flag deafens the whole assistant (see STALL_TIMEOUT).
        # _open_stream() in particular used to sit outside any try, so a failing
        # output device killed the thread before the trailing clear() ran.
        try:
            while True:
                try:
                    chunk = self._chunk_q.get(timeout=0.02)
                except queue.Empty:
                    if self._feed_done.is_set() and self._chunk_q.empty():
                        break
                    continue
                if self._stop_flag.is_set():
                    break
                try:
                    samples, src_rate = self._synth(chunk)
                except Exception as e:
                    print(f"[DBG LOCAL-TTS] synth failed for {chunk[:40]!r}: {e}")
                    continue
                samples = np.asarray(samples, dtype=np.float32)
                # Resample to the device rate HERE, so the buffer, callback, and
                # stream all speak the device's native rate and CoreAudio does no
                # resampling of its own.
                samples = resample_to_device(samples, src_rate, self._device_rate)
                with self._lock:
                    self._buf.append(samples)
                self.samples_synth += len(samples)
                if self._stream is None and not self._stop_flag.is_set():
                    try:
                        self._open_stream()  # open only after chunk 1 buffered (GIL lead)
                    except Exception as e:
                        # Can't play — drop the audio so wait() doesn't sit on a
                        # buffer nothing will ever drain.
                        self.synth_error = f"output device failed: {e}"
                        print(f"[ERR LOCAL-TTS] {self.synth_error}")
                        traceback.print_exc()
                        with self._lock:
                            self._buf.clear()
                        break
        except Exception as e:  # pragma: no cover - defensive
            self.synth_error = f"synth worker crashed: {e}"
            print(f"[ERR LOCAL-TTS] {self.synth_error}")
            traceback.print_exc()
        finally:
            self._synth_active.clear()

    def start(self, on_first_audio=None):
        self._t_start = time.perf_counter()
        self._on_first_audio = on_first_audio
        self._device_rate = _device_output_rate()
        self._synth_active.set()
        self._feed_done.clear()
        self._stop_flag.clear()
        self._first_audio_seen = False
        self._synth_thread = threading.Thread(target=self._synth_worker, daemon=True)
        self._synth_thread.start()

    def feed(self, text: str):
        self._pending += text
        while True:
            cut = None
            for m in _CHUNK_END.finditer(self._pending):
                if _wordcount(self._pending[:m.end()]) >= MIN_CHUNK_WORDS:
                    cut = m.end()
                    break
            if cut is None:
                break
            chunk = self._pending[:cut].strip()
            self._pending = self._pending[cut:]
            if chunk:
                self._chunk_q.put(chunk)

    def finish(self):
        tail = self._pending.strip()
        if tail:
            self._chunk_q.put(tail)
        self._pending = ""
        self._feed_done.set()

    def speak(self, text: str, on_first_audio=None):
        self.start(on_first_audio=on_first_audio)
        self.feed(text)
        self.finish()

    def wait(self, stop_event: threading.Event | None = None,
             stall_timeout: float | None = None):
        """Block until playback finishes, the caller stops us, or the output
        device stops making progress for stall_timeout seconds.

        The stall arm is what keeps a dead audio device from deafening the whole
        assistant — see STALL_TIMEOUT. It watches counters rather than the clock,
        so a long reply that is still genuinely playing is never truncated.
        """
        if stall_timeout is None:
            stall_timeout = STALL_TIMEOUT
        last_progress = time.monotonic()
        seen = (self.samples_synth, self.samples_played)
        while self.is_speaking and not self._stop_flag.is_set():
            if stop_event is not None and stop_event.is_set():
                break
            time.sleep(0.01)
            now_seen = (self.samples_synth, self.samples_played)
            if now_seen != seen:
                seen = now_seen
                last_progress = time.monotonic()
            elif time.monotonic() - last_progress > stall_timeout:
                self.stalled = True
                with self._lock:
                    stranded = sum(len(b) for b in self._buf)
                print(f"[ERR LOCAL-TTS] output device stalled — no progress for "
                      f"{stall_timeout:.1f}s ({stranded} samples stranded, "
                      f"played={self.samples_played}). Abandoning this utterance "
                      f"so the listener isn't deafened.")
                self.stop()
                break
        self._close()

    def stop(self):
        self._stop_flag.set()
        with self._lock:
            self._buf.clear()
        if self._stream is not None:
            try:
                self._stream.abort()  # PortAudio: discard buffered frames, stop now
            except Exception:
                pass
        self._synth_active.clear()
        self._feed_done.set()

    def _close(self):
        if self._stream is not None:
            try:
                # stop() drains what's still buffered — which is exactly what a
                # stalled device will never do, so don't ask it to. stop() has
                # already aborted in that case; just release the handle.
                if not self.stalled:
                    self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


class LocalSpeaker(JarvisSpeaker):
    """Drop-in for JarvisSpeaker using local Kokoro TTS. Inherits reset(),
    soft_pause(), soft_resume(), _emit_state(), text normalisation, gen_id
    machinery, listener-window bookkeeping; overrides the transport."""

    def __init__(self, kokoro_tts=None):
        super().__init__()  # empty ElevenLabs keys → use_elevenlabs=False, no warmups
        self.use_elevenlabs = False
        self.tts_provider = "kokoro-local"
        if kokoro_tts is None:
            from voice.local_voice import KokoroTTS
            kokoro_tts = KokoroTTS()
        self._tts = kokoro_tts
        self._player: ChunkedKokoroPlayer | None = None
        # warm Kokoro so the first real turn isn't a cold synth
        try:
            self._tts._kokoro.create("Warm up.", voice=self._tts.voice, lang=self._tts.lang)
            print("🔊 Voice: Kokoro local TTS (bm_george) — warmed")
        except Exception as e:
            print(f"[DBG LOCAL-TTS] warmup failed: {e}")

    def _new_player(self) -> ChunkedKokoroPlayer:
        return ChunkedKokoroPlayer(self._tts._kokoro, self._tts.voice, self._tts.lang)

    # ── speak(): non-streaming reply ─────────────────────────
    def speak(self, text: str, gen_id: int | None = None, on_audio_start=None) -> bool:
        if gen_id is not None:
            with self._gen_lock:
                if gen_id != self._gen_id:
                    print(f"[DBG LOCAL-TTS] stale gen_id {gen_id} vs {self._gen_id} — skipping")
                    return False
        if not text or not text.strip():
            return True
        self._stop_event.clear()
        self.was_interrupted = False
        self.is_speaking = True
        self._emit_state("speaking")
        clean = self._normalise_for_speech(self._strip_markdown(text))
        try:
            self._player = self._new_player()
            self._player.speak(clean, on_first_audio=on_audio_start)
            self._player.wait(stop_event=self._stop_event)
        finally:
            self.is_speaking = False
            self._player = None
            self._emit_state("idle")
        if self.listener is not None and not self.was_interrupted:
            try:
                self.listener.update_last_response_time()
            except Exception:
                pass
        return not self.was_interrupted

    # ── speak_stream(): stream LLM tokens straight into clause-chunked TTS ──
    def speak_stream(self, token_iterator, gen_id: int | None = None,
                     on_audio_start=None) -> tuple[bool, str]:
        if gen_id is not None:
            with self._gen_lock:
                if gen_id != self._gen_id:
                    print(f"[DBG LOCAL-TTS] speak_stream stale gen_id — skipping")
                    return False, ""
        self._stop_event.clear()
        self.was_interrupted = False
        self.is_speaking = True
        self._emit_state("speaking")
        player = self._new_player()
        self._player = player
        parts: list[str] = []
        first_token_seen = False
        try:
            player.start(on_first_audio=on_audio_start)
            for token in token_iterator:
                if not first_token_seen:
                    voice_latency.mark("llm_first_token")
                    first_token_seen = True
                if self._stop_event.is_set():
                    break
                parts.append(token)
                # feed post-normalisation so digits/markdown speak correctly
                player.feed(self._normalise_for_speech(self._strip_markdown(token)))
            player.finish()
            player.wait(stop_event=self._stop_event)
        finally:
            self.is_speaking = False
            self._player = None
            self._emit_state("idle")
        full_text = "".join(parts)
        if self.listener is not None and not self.was_interrupted:
            try:
                self.listener.update_last_response_time()
            except Exception:
                pass
        return not self.was_interrupted, full_text

    # ── stop(): immediate mid-chunk halt (barge-in) ──────────
    def stop(self):
        self._stop_event.set()
        self.was_interrupted = True
        self.is_speaking = False
        player = self._player
        if player is not None:
            player.stop()
        print("🛑 Speech interrupted (local)")
