"""
JARVIS VOICE SPEAKER
ElevenLabs streaming (low-latency) or Mac TTS fallback.
Interruptible at any point — call stop() from any thread.

Number normalisation is applied before every TTS call so digits/symbols
are spoken naturally rather than as literal characters.
"""

import os
import random
import re
import sys
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from config.config import (ELEVENLABS_API_KEY, ELEVENLABS_MODEL,
                           ELEVENLABS_VOICE_ID, VOICE_ENABLED)
from core import voice_latency

try:
    import requests
    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False

_STREAM_BUFFER_BYTES = 3200

# Words that end with a period but are NOT sentence endings
_ABBREVIATIONS = frozenset({
    "dr", "mr", "mrs", "ms", "st", "vs", "etc", "prof",
    "sr", "jr", "no", "fig", "approx", "dept", "ave", "blvd",
})


# ── Number-to-words helpers ───────────────────────────────────

_ONES = [
    "", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen",
]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]

_ORDINALS = {
    1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth",
    6: "sixth", 7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth",
    11: "eleventh", 12: "twelfth", 13: "thirteenth", 14: "fourteenth",
    15: "fifteenth", 16: "sixteenth", 17: "seventeenth", 18: "eighteenth",
    19: "nineteenth", 20: "twentieth",
}


def _num_to_words(n: int) -> str:
    """Convert a non-negative integer to English words."""
    if n < 0:
        return "negative " + _num_to_words(-n)
    if n == 0:
        return "zero"
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens = _TENS[n // 10]
        ones = _ONES[n % 10]
        return tens + (" " + ones if ones else "")
    if n < 1000:
        h = _ONES[n // 100] + " hundred"
        rest = n % 100
        return h + (" " + _num_to_words(rest) if rest else "")
    if n < 1_000_000:
        th = _num_to_words(n // 1000) + " thousand"
        rest = n % 1000
        return th + (" " + _num_to_words(rest) if rest else "")
    if n < 1_000_000_000:
        m = _num_to_words(n // 1_000_000) + " million"
        rest = n % 1_000_000
        return m + (" " + _num_to_words(rest) if rest else "")
    return str(n)


def _dollars_to_words(n: int) -> str:
    """
    Convert integer dollar amount to natural English.
    Special-cases the colloquial 'X hundred' form for round hundreds ≤ 1900.
    """
    if n == 0:
        return "zero"
    if n == 100:
        return "a hundred"
    # 200–900 exact: "two hundred", "nine hundred", …
    if 200 <= n <= 900 and n % 100 == 0:
        return _ONES[n // 100] + " hundred"
    # 1100–1900 exact: "eleven hundred", "nineteen hundred", …
    if 1100 <= n <= 1900 and n % 100 == 0:
        return _ONES[n // 100] + " hundred"
    return _num_to_words(n)


def _time_to_words(h: str, m: str, suffix: str = "") -> str:
    """Convert "HH:MM [am/pm]" components to spoken English."""
    hour = int(h)
    minute = int(m)
    if hour <= 19:
        h_words = _ONES[hour]
    else:
        h_words = _TENS[hour // 10] + (" " + _ONES[hour % 10] if hour % 10 else "")
    if minute == 0:
        m_words = "o'clock"
    elif minute < 10:
        m_words = "oh " + _ONES[minute]
    elif minute < 20:
        m_words = _ONES[minute]
    else:
        m_words = _TENS[minute // 10] + (" " + _ONES[minute % 10] if minute % 10 else "")
    result = h_words + " " + m_words
    if suffix:
        # UPPERCASE, not lower. Kokoro's espeak-ng G2P resolves the two
        # spellings differently: "am" is a real English word and comes out as
        # /æm/ ("I *am*"), while "AM" is read as the abbreviation /ˌeɪˈɛm/
        # ("ay-em"). "pm" is safe either way, but keep both consistent.
        result += " " + suffix.upper()
    return result


# ── Filler ACKs ───────────────────────────────────────────────────────────────
# Claude's first token is the dominant cost of a spoken turn — measured live at
# 2159ms, ~56% of a 3845ms voice-to-voice reply. No amount of STT or TTS work
# touches it. A short ack, played into the silence while Claude thinks, is what
# actually makes the assistant feel responsive: time-to-first-SOUND drops to
# roughly end-of-turn + TTS (~700ms) even though the ANSWER still takes ~3.8s.
#
# This is a real pipeline stage, not a trick: the ack is written into the SAME
# ffplay process that will play the answer, so Jarvis speaks once, continuously.
# That matters for more than smoothness — is_speaking stays True across the whole
# span, so the barge-in monitor's echo-learning grace window runs ONCE. Playing
# the ack as its own utterance would toggle is_speaking, reset _echo_peak /
# _barge_gate / _play_frames in the mic loop, and re-run GRACE_FRAMES — leaving a
# second window in which Leon could not interrupt.
FILLER_ACK_ENABLED  = os.getenv("JARVIS_FILLER_ACK", "1").strip().lower() not in ("0", "false", "no")
FILLER_ACK_DELAY_MS = int(os.getenv("JARVIS_FILLER_ACK_DELAY_MS", "600"))
FILLER_ACK_PHRASES  = ("Mm-hm.", "One moment.", "Let me check.", "Sure.")
_ACK_CACHE_DIR      = Path(__file__).resolve().parent.parent / "cache" / "acks"


class JarvisSpeaker:
    def __init__(self):
        self.elevenlabs_key = os.getenv("ELEVENLABS_API_KEY", "")
        self.voice_id       = os.getenv("ELEVENLABS_VOICE_ID", "")
        self.use_elevenlabs = bool(
            self.elevenlabs_key and self.voice_id
            and not self.elevenlabs_key.startswith("your_")
        )

        self.is_speaking      = False
        self.was_interrupted  = False

        # Optional hook: set by server.py to push speaking/idle transitions to
        # the UI orb. Signature: state_callback(state: str, volume=None).
        self.state_callback   = None

        # Set by VoiceAssistant — the always-listener whose conversational
        # window opens each time Jarvis finishes speaking.
        self.listener         = None

        self._tts_t0          = 0.0   # set when an ElevenLabs request starts (timing)
        self.tts_provider     = "elevenlabs"   # stamped on every latency record

        # Filler ACKs — pre-rendered MP3 bytes, keyed by phrase. Rendered once in
        # the background at startup and cached to disk; a filler that had to be
        # synthesised on demand would cost exactly the latency it exists to hide.
        self._acks: list[bytes] = []
        if FILLER_ACK_ENABLED and self.use_elevenlabs:
            threading.Thread(target=self._preload_acks, daemon=True).start()

        self._proc            = None
        self._active_stream   = None
        self._stop_event      = threading.Event()
        self._gen_id          = 0
        self._gen_lock        = threading.Lock()
        self._pre_pause_volume = 50
        self._is_soft_paused   = False

        if self.use_elevenlabs:
            player = self._get_stream_player_cmd()
            player_name = player[0] if player else "afplay (batch fallback)"
            print(f"🔊 Voice: ElevenLabs streaming — player: {player_name}")
            print(f"[DBG SPK] ElevenLabs key: ...{self.elevenlabs_key[-6:]!r}  "
                  f"voice_id: {self.voice_id!r}")
            # Phase 2.5: pre-warm ElevenLabs TLS connection at startup
            threading.Thread(target=self._warmup_elevenlabs, daemon=True).start()
        else:
            print("🔊 Voice: Mac native TTS (set ElevenLabs keys for premium voice)")
            print(f"[DBG SPK] ElevenLabs disabled — key={'set' if self.elevenlabs_key else 'MISSING'}  "
                  f"voice_id={'set' if self.voice_id else 'MISSING'}")

    # ── ElevenLabs cold-start warmup ──────────────────────────

    def _warmup_elevenlabs(self):
        """
        Send a silent 1-char warmup request to pre-warm the TLS connection.
        Audio is discarded immediately — this only establishes the TCP/TLS session.
        """
        try:
            url = f"https://api.elevenlabs.io/v1/text-to-speech/{self.voice_id}/stream"
            payload = {
                "text": ".",
                "model_id": ELEVENLABS_MODEL,
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
            }
            headers = {
                "Content-Type": "application/json",
                "xi-api-key": self.elevenlabs_key,
            }
            r = requests.post(url, json=payload, headers=headers, stream=True, timeout=10)
            # Drain and discard — we only care that the connection was established
            for _ in r.iter_content(chunk_size=4096):
                break
            r.close()
            print("✅ ElevenLabs connection warmed")
        except Exception as e:
            print(f"⚠️  ElevenLabs warmup failed: {e}")

    # ── Public API ────────────────────────────────────────────

    def reset(self) -> int:
        with self._gen_lock:
            self._gen_id += 1
            gid = self._gen_id
        self._stop_event.clear()
        self.was_interrupted = False
        return gid

    def _emit_state(self, state: str):
        """Best-effort push of speaking/idle to the UI orb (server-injected)."""
        if self.state_callback:
            try:
                self.state_callback(state)
            except Exception:
                pass

    def speak(
        self,
        text: str,
        gen_id: int | None = None,
        on_audio_start=None,
    ) -> bool:
        print(f"[DBG SPK] speak() called — gen_id={gen_id}  text={text[:60]!r}")

        if gen_id is not None:
            with self._gen_lock:
                current = self._gen_id
            if gen_id != current:
                print(f"[DBG SPK] stale gen_id: requested={gen_id} current={current} — skipping")
                return False

        if not VOICE_ENABLED:
            if on_audio_start:
                on_audio_start()
            print(f"Jarvis: {text}")
            return True

        if not text or not text.strip():
            print("[DBG SPK] empty text — skipping")
            return True

        if self._stop_event.is_set():
            print("[DBG SPK] WARNING — stop_event was set; clearing so speech can proceed")
            self._stop_event.clear()

        print(f"[DBG SPK] proceeding — use_elevenlabs={self.use_elevenlabs}  "
              f"requests={REQUESTS_AVAILABLE}  stop_event={self._stop_event.is_set()}")

        self.was_interrupted = False
        self.is_speaking     = True
        self._emit_state("speaking")

        try:
            raw_clean  = self._strip_markdown(text)
            clean      = self._normalise_for_speech(raw_clean)
            print(f"[DBG SPK] TTS — pre-norm: {raw_clean[:60]!r}")
            print(f"[DBG SPK] TTS — post-norm: {clean[:60]!r}")
            if self.use_elevenlabs and REQUESTS_AVAILABLE:
                print("[DBG SPK] calling ElevenLabs streaming…")
                el_ok = self._speak_elevenlabs_streaming(clean, on_audio_start)
                print(f"[DBG SPK] ElevenLabs returned: {el_ok}")
                if not el_ok:
                    print("[DBG SPK] falling back to Mac TTS")
                    self._speak_mac(clean, on_audio_start)
            else:
                print("[DBG SPK] using Mac TTS directly")
                self._speak_mac(clean, on_audio_start)
        finally:
            self.is_speaking    = False
            self._proc          = None
            self._active_stream = None
            self._emit_state("idle")

        # Open the conversational window once Jarvis actually finished speaking
        # (not when barge-in cut it off).
        if self.listener is not None and not self.was_interrupted:
            try:
                self.listener.update_last_response_time()
            except Exception:
                pass

        return not self.was_interrupted

    def soft_pause(self, gentle: bool = False):
        """Drop system volume while we wait for cough / stop-phrase confirmation.
        Call soft_resume() to restore, or stop() followed by soft_resume() to kill.

        gentle=True → a soft, clearly-audible dip (~60% of current, floored) used
        in focus/DND mode, where most talking-over is NOT a stop request and we
        resume rather than stop — so a near-silent drop would feel like Jarvis
        cutting out every time you speak near him. Still quiet enough to help
        Deepgram catch a real "Jarvis stop". Normal mode keeps the near-zero drop
        (barge there ends in a stop, so the dip is never heard).
        """
        try:
            result = subprocess.run(
                ["osascript", "-e", "output volume of (get volume settings)"],
                capture_output=True, text=True, timeout=2,
            )
            self._pre_pause_volume = int(result.stdout.strip() or "50")
            target = (max(20, int(self._pre_pause_volume * 0.6)) if gentle else 8)
            subprocess.run(
                ["osascript", "-e", f"set volume output volume {target}"],
                capture_output=True, timeout=2,
            )
            self._is_soft_paused = True
            print(f"[DBG SPK] Soft pause — volume {target} "
                  f"({'gentle' if gentle else 'full'}, was {self._pre_pause_volume})")
        except Exception as e:
            print(f"[DBG SPK] Soft pause failed: {e}")
            self._pre_pause_volume = 50
            self._is_soft_paused = False

    def soft_resume(self):
        """Restore system volume after a soft pause."""
        if not self._is_soft_paused:
            return
        try:
            vol = self._pre_pause_volume
            subprocess.run(
                ["osascript", "-e", f"set volume output volume {vol}"],
                capture_output=True, timeout=2,
            )
            self._is_soft_paused = False
            print(f"[DBG SPK] Soft resume — volume restored to {vol}")
        except Exception as e:
            print(f"[DBG SPK] Soft resume failed: {e}")

    def stop(self):
        self._stop_event.set()
        self.was_interrupted = True
        self.is_speaking     = False

        stream = self._active_stream
        if stream is not None:
            self._active_stream = None
            try:
                stream.close()
            except Exception:
                pass

        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

        print("🛑 Speech interrupted")

    # ── ElevenLabs streaming ──────────────────────────────────

    def _speak_elevenlabs_streaming(self, text: str, on_audio_start=None) -> bool:
        if self._stop_event.is_set():
            return True

        self._tts_t0 = time.time()
        voice_latency.mark("tts_request", self._tts_t0)
        print("[TIMING] ElevenLabs TTS start")

        url = f"https://api.elevenlabs.io/v1/text-to-speech/{self.voice_id}/stream"
        payload = {
            "text": text,
            "model_id": ELEVENLABS_MODEL,
            "voice_settings": {
                "stability":        0.75,
                "similarity_boost": 0.85,
                "style":            0.2,
                "use_speaker_boost": True,
            },
        }
        headers = {
            "Content-Type": "application/json",
            "xi-api-key": self.elevenlabs_key,
        }

        try:
            r = requests.post(
                url, json=payload, headers=headers,
                stream=True, timeout=15,
            )
            self._active_stream = r

            if self._stop_event.is_set():
                r.close()
                return True

            if r.status_code != 200:
                reason = ""
                raw_body = ""
                try:
                    raw_body = r.text[:400]
                    detail = r.json().get("detail", {})
                    code = detail.get("code") or detail.get("status") or ""
                    msg = detail.get("message", "")
                    reason = f" [{code}] {msg}".rstrip()
                except Exception:
                    reason = f" {raw_body}"
                print(f"⚠️  ElevenLabs error {r.status_code}{reason}")
                print(f"[DBG SPK] ElevenLabs full body: {raw_body!r}")
                print("[DBG SPK] falling back to Mac TTS after ElevenLabs error")
                if r.status_code == 401 and "quota" in reason.lower():
                    self.use_elevenlabs = False
                    print("🔇 ElevenLabs quota exhausted — switching to Mac voice for "
                          "the rest of this session. Top up credits + restart to restore it.")
                return False

            player_cmd = self._get_stream_player_cmd()
            if player_cmd:
                return self._stream_via_stdin(r, player_cmd, on_audio_start)
            else:
                return self._stream_via_tempfile(r, on_audio_start)

        except Exception as e:
            print(f"ElevenLabs streaming error: {e} — falling back to Mac TTS")
            return False

    def _get_stream_player_cmd(self) -> list | None:
        if shutil.which("ffplay"):
            return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-i", "pipe:0"]
        if shutil.which("mpg123"):
            return ["mpg123", "-q", "-"]
        return None

    def _stream_via_stdin(self, response, cmd: list, on_audio_start=None) -> bool:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._proc = proc

        pre_buffer       = bytearray()
        playback_started = False

        try:
            for chunk in response.iter_content(chunk_size=4096):
                if self._stop_event.is_set():
                    proc.kill()
                    return True

                if not chunk:
                    continue

                # The vendor's true first byte — before our pre-buffer. Billed to
                # the vendor; everything after this until playback starts is ours.
                voice_latency.mark("tts_first_byte")

                if not playback_started:
                    pre_buffer.extend(chunk)
                    if len(pre_buffer) >= _STREAM_BUFFER_BYTES:
                        print(f"[TIMING] TTS playback start — "
                              f"{(time.time()-self._tts_t0)*1000:.0f}ms "
                              f"(incl. {_STREAM_BUFFER_BYTES}B pre-buffer)")
                        voice_latency.mark("tts_first_audio")
                        voice_latency.finish()
                        if on_audio_start:
                            on_audio_start()
                        proc.stdin.write(bytes(pre_buffer))
                        proc.stdin.flush()
                        pre_buffer.clear()
                        playback_started = True
                else:
                    proc.stdin.write(chunk)
                    proc.stdin.flush()

            if pre_buffer and not self._stop_event.is_set():
                # Short utterance: the whole clip arrived without ever reaching
                # _STREAM_BUFFER_BYTES, so playback starts here instead.
                if not playback_started:
                    voice_latency.mark("tts_first_audio")
                    voice_latency.finish()
                    if on_audio_start:
                        on_audio_start()
                proc.stdin.write(bytes(pre_buffer))

            try:
                proc.stdin.close()
            except Exception:
                pass

            while proc.poll() is None:
                if self._stop_event.is_set():
                    proc.kill()
                    break
                time.sleep(0.05)

            return True

        except BrokenPipeError:
            return True
        except Exception as e:
            print(f"Streaming playback error: {e}")
            try:
                proc.kill()
            except Exception:
                pass
            return False

    def _stream_via_tempfile(self, response, on_audio_start=None) -> bool:
        chunks = []
        for chunk in response.iter_content(chunk_size=4096):
            if self._stop_event.is_set():
                return True
            if chunk:
                chunks.append(chunk)

        if self._stop_event.is_set():
            return True

        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            f.write(b"".join(chunks))
            path = f.name

        voice_latency.mark("tts_first_audio")
        voice_latency.finish()
        if on_audio_start:
            on_audio_start()
        self._proc = subprocess.Popen(["afplay", path])
        while self._proc.poll() is None:
            if self._stop_event.is_set():
                self._proc.kill()
                break
            time.sleep(0.05)

        try:
            os.unlink(path)
        except Exception:
            pass

        return True

    # ── Mac TTS fallback ──────────────────────────────────────

    def _speak_mac(self, text: str, on_audio_start=None):
        if self._stop_event.is_set():
            return
        if on_audio_start:
            on_audio_start()
        self._proc = subprocess.Popen(["say", "-v", "Daniel", "-r", "185", text])
        while self._proc.poll() is None:
            if self._stop_event.is_set():
                self._proc.kill()
                return
            time.sleep(0.05)

    # ── Streaming TTS ─────────────────────────────────────────

    def _find_sentence_end(self, buf: str) -> int:
        """
        Return the exclusive split index if a sentence boundary is found in buf,
        or -1 to keep accumulating.  Skips abbreviations and decimal numbers.
        """
        if '\n' in buf:
            return buf.index('\n') + 1
        if len(buf) > 180:
            for i in range(len(buf) - 1, max(0, len(buf) - 60), -1):
                if buf[i] in '.!?':
                    return i + 1
            return len(buf)
        # Ellipsis → treat as pause
        ep = buf.find('...')
        if ep >= 0:
            return ep + 3
        # Period/!/? followed by whitespace
        for m in re.finditer(r'(?<=[.!?])\s', buf):
            sentence = buf[:m.start()]  # text up to and including punctuation
            words = sentence.split()
            if not words:
                continue
            last = re.sub(r'[.!?,;:]+$', '', words[-1]).lower()
            if last in _ABBREVIATIONS:
                continue
            if re.fullmatch(r'\d+', last):
                continue
            return m.end()
        return -1

    def _preload_acks(self):
        """Render the filler phrases once and cache them to disk.

        Runs in a background thread at startup so it never blocks a turn. On any
        failure the ack list simply stays empty and the feature no-ops — a filler
        is a nicety, and it must never be able to break or delay a real reply.
        """
        try:
            _ACK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            loaded = []
            for phrase in FILLER_ACK_PHRASES:
                # Cache key includes the voice+model: change either and the old
                # renders are stale, and a filler in the wrong voice is worse than
                # no filler at all.
                key = f"{ELEVENLABS_MODEL}_{self.voice_id}_{phrase}".replace(" ", "_").replace(".", "")
                path = _ACK_CACHE_DIR / f"{key}.mp3"
                if path.exists() and path.stat().st_size > 0:
                    loaded.append(path.read_bytes())
                    continue
                audio = self._fetch_el_chunk(phrase)
                if audio:
                    path.write_bytes(audio)
                    loaded.append(audio)
            self._acks = loaded
            if loaded:
                print(f"[DBG SPK] filler ACKs ready ({len(loaded)} cached)")
        except Exception as e:
            print(f"[DBG SPK] filler ACK preload failed (feature disabled): {e}")
            self._acks = []

    def _el_request(self, text: str):
        """POST one sentence to ElevenLabs. Returns a STREAMING response whose body
        has not been read yet (or None). Shared by both fetch paths below."""
        if self._stop_event.is_set() or not text.strip():
            return None
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{self.voice_id}/stream"
        payload = {
            "text": text,
            "model_id": ELEVENLABS_MODEL,
            "voice_settings": {
                "stability": 0.75,
                "similarity_boost": 0.85,
                "style": 0.2,
                "use_speaker_boost": True,
            },
        }
        headers = {
            "Content-Type": "application/json",
            "xi-api-key": self.elevenlabs_key,
        }
        try:
            # Marked here, not at speak_stream's _tts_t0 — that is set when the
            # player subprocess opens, which is *before* Claude has emitted a
            # single token, so timing TTS from there would silently bill the LLM's
            # latency to the TTS vendor. First-write-wins, so the first sentence's
            # request is the one that counts; later sentences are prefetched under
            # the cover of sentence 1 playing and cost the user nothing.
            voice_latency.mark("tts_request")
            r = requests.post(url, json=payload, headers=headers,
                              stream=True, timeout=15)
            if r.status_code != 200:
                reason = ""
                try:
                    detail = r.json().get("detail", {})
                    reason = f" [{detail.get('code','')}] {detail.get('message','')}".rstrip()
                except Exception:
                    pass
                print(f"⚠️  ElevenLabs chunk error {r.status_code}{reason}")
                if r.status_code in (401, 403):
                    self.use_elevenlabs = False
                r.close()
                return None
            return r
        except Exception as e:
            print(f"[DBG SPK] EL request error: {e}")
            return None

    def _open_el_stream(self, text: str):
        """FIRST sentence: hand the caller a live streaming response so it can pipe
        bytes to the player the moment they arrive.

        This is the only sentence whose synthesis time the user actually waits
        through — every later sentence is synthesised while sentence 1 is playing.
        Draining it first (as _fetch_el_chunk does) cost a measured 379ms on a
        40-word opener while ElevenLabs' own time-to-first-byte stayed flat at
        ~300ms: the vendor was streaming fine, we were sitting on the bytes.
        """
        return self._el_request(text)

    def _fetch_el_chunk(self, text: str) -> bytes | None:
        """LATER sentences: drain to bytes, as before.

        Deliberately NOT streamed. These are prefetched in parallel and then sit
        in the drain queue while earlier sentences play — a streaming response
        left unread for tens of seconds invites a vendor-side timeout, and buys
        nothing, since their latency is already hidden behind playback.
        """
        r = self._el_request(text)
        if r is None:
            return None
        try:
            audio = bytearray()
            for chunk in r.iter_content(4096):
                if self._stop_event.is_set():
                    return None
                if chunk:
                    audio.extend(chunk)
            return bytes(audio) if audio else None
        except Exception as e:
            print(f"[DBG SPK] EL chunk fetch error: {e}")
            return None
        finally:
            r.close()

    def speak_stream(
        self,
        token_iterator,
        gen_id: int | None = None,
        on_audio_start=None,
    ) -> tuple[bool, str]:
        """
        Consume a Claude token stream, split into sentences, fetch each from
        ElevenLabs in a pre-fetch thread, and play via a single ffplay process.

        ElevenLabs request N+1 is in-flight while sentence N is playing, so
        there is no audible gap between sentences.

        Returns (completed: bool, full_text: str).
        Mac TTS fallback: collects all tokens then speaks synchronously.
        """
        print(f"[DBG SPK] speak_stream() called — gen_id={gen_id}")

        if gen_id is not None:
            with self._gen_lock:
                current = self._gen_id
            if gen_id != current:
                print(f"[DBG SPK] speak_stream stale gen_id {gen_id} vs {current} — skipping")
                return False, ""

        if not VOICE_ENABLED:
            full = "".join(token_iterator)
            if on_audio_start:
                on_audio_start()
            print(f"Jarvis: {full}")
            return True, full

        if self._stop_event.is_set():
            self._stop_event.clear()

        self.was_interrupted = False
        self.is_speaking = True
        self._emit_state("speaking")

        try:
            player_cmd = self._get_stream_player_cmd()

            # ── Mac TTS / no-player fallback: collect tokens first ──────────
            if not (self.use_elevenlabs and REQUESTS_AVAILABLE) or not player_cmd:
                parts = []
                for token in token_iterator:
                    if self._stop_event.is_set():
                        break
                    parts.append(token)
                full_text = "".join(parts)
                clean = self._normalise_for_speech(self._strip_markdown(full_text))
                if clean.strip():
                    self._speak_mac(clean, on_audio_start)
                if self.listener and not self.was_interrupted:
                    self.listener.update_last_response_time()
                return not self.was_interrupted, full_text

            # ── ElevenLabs streaming path ────────────────────────────────────
            proc = subprocess.Popen(
                player_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._proc = proc
            self._tts_t0 = time.time()

            executor = ThreadPoolExecutor(max_workers=3)
            futures_ordered: list = []   # (future, sentence_text) in assembly order
            full_text_parts: list[str] = []
            buf = ""

            # ── Filler ACK ───────────────────────────────────────────────────
            # Claude's first token is ~2.1s of dead silence. Fill it. The ack goes
            # into THIS player's stdin, so it is the same continuous utterance as
            # the answer that follows — see the note by FILLER_ACK_ENABLED for why
            # a separate utterance would break barge-in.
            _ack_lock = threading.Lock()
            _ack = {"done": False, "cancelled": False}

            def _play_filler_ack():
                if not self._acks or self._stop_event.is_set():
                    return
                with _ack_lock:
                    if _ack["cancelled"] or _ack["done"]:
                        return          # real audio beat us to it — stay quiet
                    try:
                        proc.stdin.write(random.choice(self._acks))
                        proc.stdin.flush()
                        _ack["done"] = True
                        voice_latency.mark("first_sound")
                        print(f"[TIMING] filler ACK at "
                              f"{(time.time()-self._tts_t0)*1000:.0f}ms")
                    except Exception:
                        pass            # a broken ack must never break the reply

            _ack_timer = None
            if FILLER_ACK_ENABLED and self._acks:
                _ack_timer = threading.Timer(
                    FILLER_ACK_DELAY_MS / 1000.0, _play_filler_ack
                )
                _ack_timer.daemon = True
                _ack_timer.start()

            # Consume the token stream, split into sentences, pre-fetch in parallel.
            # The first token out of this iterator IS Claude's first token, so the
            # LLM span can be closed here without touching voice_assistant.py's
            # twenty-odd speak() call sites.
            _first_token_seen = False
            for token in token_iterator:
                if not _first_token_seen:
                    voice_latency.mark("llm_first_token")
                    _first_token_seen = True
                if self._stop_event.is_set():
                    break
                buf += token
                full_text_parts.append(token)

                split_at = self._find_sentence_end(buf)
                while split_at > 0:
                    sentence_raw = buf[:split_at].strip()
                    buf = buf[split_at:]
                    if sentence_raw:
                        norm = self._normalise_for_speech(
                            self._strip_markdown(sentence_raw)
                        )
                        if norm.strip():
                            # Sentence 1 streams straight to the player; the rest
                            # are drained to bytes in the background (see the two
                            # fetchers). Only sentence 1's synthesis is on the
                            # user's critical path.
                            _fetch = (self._open_el_stream if not futures_ordered
                                      else self._fetch_el_chunk)
                            futures_ordered.append(executor.submit(_fetch, norm))
                    split_at = self._find_sentence_end(buf)

            # Flush any remaining buffer
            if buf.strip() and not self._stop_event.is_set():
                norm = self._normalise_for_speech(self._strip_markdown(buf.strip()))
                if norm.strip():
                    _fetch = (self._open_el_stream if not futures_ordered
                              else self._fetch_el_chunk)
                    futures_ordered.append(executor.submit(_fetch, norm))

            full_text = "".join(full_text_parts)
            on_started = False

            def _begin_playback():
                """Fires exactly once, on the first byte of the ANSWER's audio.
                This is when Jarvis actually answers, so it is when the
                voice-to-voice clock stops — a filler ack does not stop it."""
                nonlocal on_started
                # Close the ack window under the lock BEFORE writing any real
                # audio, so a timer firing right now cannot interleave an ack into
                # the middle of the answer's MP3 stream.
                if _ack_timer is not None:
                    _ack_timer.cancel()
                with _ack_lock:
                    _ack["cancelled"] = True
                on_started = True
                print(f"[TIMING] TTS playback start (stream) — "
                      f"{(time.time()-self._tts_t0)*1000:.0f}ms")
                voice_latency.mark("tts_first_audio")
                voice_latency.mark("first_sound")   # no-op if the ack already set it
                voice_latency.finish()
                if on_audio_start:
                    on_audio_start()

            # Drain futures in order → write each sentence's audio to proc.stdin.
            # Sentence 1 arrives as a live streaming Response and is piped through
            # byte-by-byte; later sentences arrive already drained to bytes.
            for future in futures_ordered:
                if self._stop_event.is_set():
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    break
                try:
                    audio = future.result()
                except Exception:
                    continue

                if audio is None or self._stop_event.is_set():
                    if self._stop_event.is_set():
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    break

                try:
                    if isinstance(audio, bytes):
                        if not on_started:
                            _begin_playback()
                        proc.stdin.write(audio)
                        proc.stdin.flush()
                    else:
                        # Live streaming response (sentence 1).
                        try:
                            for chunk in audio.iter_content(4096):
                                if self._stop_event.is_set():
                                    proc.kill()
                                    break
                                if not chunk:
                                    continue
                                voice_latency.mark("tts_first_byte")
                                if not on_started:
                                    _begin_playback()
                                proc.stdin.write(chunk)
                                proc.stdin.flush()
                        finally:
                            audio.close()
                except BrokenPipeError:
                    break

            # Barge-in / early exit: kill any pending ack so it cannot fire into a
            # player that is already dead, or speak after Leon has cut Jarvis off.
            if _ack_timer is not None:
                _ack_timer.cancel()
            with _ack_lock:
                _ack["cancelled"] = True

            executor.shutdown(wait=False)

            try:
                proc.stdin.close()
            except Exception:
                pass

            while proc.poll() is None:
                if self._stop_event.is_set():
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    break
                time.sleep(0.05)

            if self.listener and not self.was_interrupted:
                self.listener.update_last_response_time()

            return not self.was_interrupted, full_text

        finally:
            self.is_speaking = False
            self._proc = None
            self._emit_state("idle")

    # ── Text cleaning ─────────────────────────────────────────

    def _strip_markdown(self, text: str) -> str:
        """Remove markdown formatting."""
        text = re.sub(r'\*+', '', text)
        text = re.sub(r'#+\s', '', text)
        text = re.sub(r'^\s*[-•]\s', '', text, flags=re.MULTILINE)
        text = re.sub(r'```[\s\S]*?```', '', text)
        text = re.sub(r'https?://\S+', '', text)
        text = re.sub(r'[^\x00-\x7F]+', '', text)
        text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
        return re.sub(r'\s+', ' ', text).strip()

    def _normalise_for_speech(self, text: str) -> str:
        """
        Convert digits, symbols, and abbreviations into spoken English so
        ElevenLabs/say reads them naturally.
        Applied before every TTS call.
        """
        # ── Abbreviations ─────────────────────────────────────
        abbrevs = [
            (r'\bDr\.', 'Doctor'),
            (r'\bMr\.', 'Mister'),
            (r'\bMrs\.', 'Misses'),
            (r'\bMs\.', 'Miss'),
            (r'\bSt\.', 'Street'),
            (r'\bAve\.', 'Avenue'),
            (r'\betc\.', 'etcetera'),
            (r'\be\.g\.', 'for example'),
            (r'\bi\.e\.', 'that is'),
            (r'\bvs\.', 'versus'),
            (r'\bapprox\.', 'approximately'),
        ]
        for pattern, replacement in abbrevs:
            text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)

        # ── Ordinals: 1st → first … 20th → twentieth ─────────
        def _ordinal_replace(m):
            n = int(m.group(1))
            return _ORDINALS.get(n, m.group(0))

        text = re.sub(r'\b(\d+)(st|nd|rd|th)\b', _ordinal_replace, text, flags=re.IGNORECASE)

        # ── Times: 3:15pm → "three fifteen pm" ───────────────
        def _time_replace(m):
            h, mn, suffix = m.group(1), m.group(2), m.group(3) or ""
            return _time_to_words(h, mn, suffix.strip())

        text = re.sub(
            r'\b(\d{1,2}):(\d{2})\s*(am|pm|AM|PM)?\b',
            _time_replace, text
        )

        # ── Dollar amounts ────────────────────────────────────
        def _money_replace(m):
            digits = m.group(1).replace(',', '')
            if '.' in digits:
                dollars, cents = digits.split('.', 1)
                d_words = _dollars_to_words(int(dollars)) + " dollar" + ("s" if int(dollars) != 1 else "")
                if cents and int(cents) > 0:
                    c_words = _num_to_words(int(cents)) + " cent" + ("s" if int(cents) != 1 else "")
                    return d_words + " and " + c_words
                return d_words
            n = int(digits)
            return _dollars_to_words(n) + (" dollar" if n == 1 else " dollars")

        text = re.sub(r'\$([\d,]+(?:\.\d{1,2})?)', _money_replace, text)

        # ── Percentages: 85% → "eighty five percent" ─────────
        def _pct_replace(m):
            n = int(m.group(1))
            return _num_to_words(n) + " percent"

        text = re.sub(r'\b(\d+)%', _pct_replace, text)

        # ── Large numbers with commas: 10,000 → "ten thousand" ─
        def _comma_num_replace(m):
            n = int(m.group(0).replace(',', ''))
            return _num_to_words(n)

        text = re.sub(r'\b\d{1,3}(?:,\d{3})+\b', _comma_num_replace, text)

        return text

    # Legacy alias kept for backward compatibility
    def _clean_for_speech(self, text: str) -> str:
        return self._normalise_for_speech(self._strip_markdown(text))


if __name__ == "__main__":
    s = JarvisSpeaker()
    s.speak("Systems online. Ready for your command.")
