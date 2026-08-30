"""
CoughDetector — wraps the sound_classifier Swift binary.
Starts the binary as a subprocess, reads JSON lines from stdout,
and maintains a cough-suppression window so barge-in ignores coughs.
"""

import json
import subprocess
import threading
import time
from pathlib import Path

COUGH_WINDOW_SECONDS = 3.0


class CoughDetector:
    def __init__(self, binary_path: str | None = None):
        if binary_path is None:
            binary_path = str(Path(__file__).parent / "sound_classifier")
        self._binary = binary_path
        self._proc: subprocess.Popen | None = None
        self._cough_window_until: float = 0.0
        self._last_cough_label: str = ""
        self._last_cough_conf: float = 0.0
        self._thread: threading.Thread | None = None
        self._running = False

    def start(self) -> bool:
        if not Path(self._binary).exists():
            print(f"[CoughDetector] Binary not found: {self._binary} — disabled")
            return False
        try:
            self._proc = subprocess.Popen(
                [self._binary],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=1,
                text=True,
            )
            self._running = True
            self._thread = threading.Thread(target=self._reader, daemon=True)
            self._thread.start()
            print("✅ Cough detector started")
            return True
        except Exception as e:
            print(f"[CoughDetector] Failed to start: {e}")
            return False

    def stop(self):
        self._running = False
        if self._proc:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None

    def is_cough_window_open(self) -> bool:
        return time.time() < self._cough_window_until

    def last_cough_label(self) -> str:
        return self._last_cough_label

    def time_since_last_cough(self) -> float:
        """Seconds since last cough was detected. Returns 999.0 if never detected."""
        if self._cough_window_until == 0.0:
            return 999.0
        return max(0.0, time.time() - (self._cough_window_until - COUGH_WINDOW_SECONDS))

    def _reader(self):
        proc = self._proc
        if not proc or not proc.stdout:
            return
        try:
            for line in proc.stdout:
                if not self._running:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                    confidence = evt.get("confidence", 0)
                    sound_type = evt.get("type", "")
                    self._last_cough_label = sound_type
                    self._last_cough_conf = float(confidence)
                    self._cough_window_until = time.time() + COUGH_WINDOW_SECONDS
                    print(
                        f"[CoughDetector] Cough detected ({sound_type}, "
                        f"conf={confidence:.2f}) — suppressing barge-in "
                        f"for {COUGH_WINDOW_SECONDS:.0f}s"
                    )
                except json.JSONDecodeError:
                    pass
        except Exception:
            pass
