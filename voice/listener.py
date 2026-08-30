"""
JARVIS VOICE LISTENER
Converts your speech to text using Whisper (runs locally, free).
Supports push-to-talk and wake word detection.
"""

import os
import sys
import threading
import tempfile
import wave
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from config.config import WAKE_WORD, WHISPER_MODEL

# Silero VAD — keeps record_until_silence from ending on soft speech and from
# treating loud non-speech as "still talking". Falls back to pure RMS when
# disabled/unavailable (returns None).
from voice import silero_vad

# Dependencies — install via requirements.txt
try:
    import pyaudio
    import whisper
    import numpy as np
    VOICE_AVAILABLE = True
except ImportError:
    VOICE_AVAILABLE = False
    print("⚠️  Voice dependencies not installed. Run: pip install pyaudio openai-whisper numpy")


class JarvisListener:
    def __init__(self):
        if not VOICE_AVAILABLE:
            print("⚠️  Voice input unavailable — running in text mode")
            return

        print("🎤 Loading Whisper model...")
        self.model = whisper.load_model(WHISPER_MODEL)
        self.audio = pyaudio.PyAudio()

        # Audio settings
        self.sample_rate = 16000
        self.chunk_size = 1024
        self.channels = 1
        self.format = pyaudio.paInt16

        # Recording state
        self.is_recording = False
        self.wake_word = WAKE_WORD.lower()

        print(f"✅ Voice listener ready. Wake word: '{self.wake_word}'")

    def record_until_silence(self, silence_threshold=500, silence_duration=2.0) -> bytes:
        """
        Record audio until the user stops speaking.
        Returns raw audio bytes.
        """
        stream = self.audio.open(
            format=self.format,
            channels=self.channels,
            rate=self.sample_rate,
            input=True,
            frames_per_buffer=self.chunk_size
        )

        print("🔴 Listening...")
        frames = []
        silent_chunks = 0
        max_silent_chunks = int(silence_duration * self.sample_rate / self.chunk_size)

        while True:
            data = stream.read(self.chunk_size, exception_on_overflow=False)
            frames.append(data)

            # Check for silence. A chunk is silence when it's below the RMS
            # threshold AND Silero doesn't hear speech — so soft speech (Silero
            # True, RMS low) won't prematurely end the recording. is_speech()==
            # None (VAD off/unavailable) → pure RMS, exactly as before.
            audio_data = np.frombuffer(data, dtype=np.int16)
            volume = np.abs(audio_data).mean()

            _is_silent = (volume < silence_threshold) and (silero_vad.is_speech(data) is not True)
            if _is_silent:
                silent_chunks += 1
                if silent_chunks >= max_silent_chunks and len(frames) > 10:
                    break
            else:
                silent_chunks = 0

        stream.stop_stream()
        stream.close()
        print("⏹️  Done listening")

        return b"".join(frames)

    def transcribe(self, audio_bytes: bytes) -> str:
        """Convert audio bytes to text using Whisper."""
        # Save to temp file (Whisper needs a file)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            with wave.open(tmp.name, "wb") as wav_file:
                wav_file.setnchannels(self.channels)
                wav_file.setsampwidth(self.audio.get_sample_size(self.format))
                wav_file.setframerate(self.sample_rate)
                wav_file.writeframes(audio_bytes)
            tmp_path = tmp.name

        try:
            result = self.model.transcribe(tmp_path, language="en")
            text = result["text"].strip()
            print(f"📝 Heard: {text}")
            return text
        finally:
            os.unlink(tmp_path)

    def listen_once(self) -> str:
        """Record one utterance and return transcribed text."""
        if not VOICE_AVAILABLE:
            return input("You (text mode): ").strip()

        audio_bytes = self.record_until_silence()
        return self.transcribe(audio_bytes)

    def listen_for_command(self) -> str:
        """Record one utterance and return transcribed text. Used by VoiceAssistant."""
        if not VOICE_AVAILABLE:
            return input("You (text mode): ").strip()
        print("🎤 Listening for command...")
        audio_bytes = self.record_until_silence(
            silence_threshold=500,
            silence_duration=1.5
        )
        return self.transcribe(audio_bytes)

    def listen_for_wake_word(self, callback):
        """
        Continuously listen for wake word, then trigger callback.
        Runs in background thread.
        Usage: listener.listen_for_wake_word(lambda text: jarvis.think(text))
        """
        if not VOICE_AVAILABLE:
            print("⚠️  Wake word detection unavailable in text mode")
            return

        def _loop():
            print(f"👂 Listening for wake word: '{self.wake_word}'")
            while True:
                try:
                    audio_bytes = self.record_until_silence(silence_duration=1.0)
                    text = self.transcribe(audio_bytes)

                    if self.wake_word in text.lower():
                        # Remove wake word from the command
                        command = text.lower().replace(self.wake_word, "").strip()

                        if command:
                            # Command was in the same utterance
                            callback(command)
                        else:
                            # Wait for the actual command
                            print("🟢 Jarvis activated — speak your command")
                            command_audio = self.record_until_silence()
                            command_text = self.transcribe(command_audio)
                            if command_text:
                                callback(command_text)

                except Exception as e:
                    print(f"Listener error: {e}")
                    continue

        thread = threading.Thread(target=_loop, daemon=True)
        thread.start()
        return thread

    def push_to_talk(self) -> str:
        """
        Press Enter to start recording, release to stop.
        Good for testing without wake word.
        """
        input("Press Enter to speak to Jarvis...")
        return self.listen_once()

    def cleanup(self):
        if VOICE_AVAILABLE:
            self.audio.terminate()


if __name__ == "__main__":
    listener = JarvisListener()
    print("Testing voice input — speak after the prompt")
    text = listener.push_to_talk()
    print(f"You said: {text}")
