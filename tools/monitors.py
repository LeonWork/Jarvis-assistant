"""
JARVIS PROACTIVE MONITORS
Background daemon threads that watch for events and notify Leon when
something needs attention.
"""

import re
import sys
import time
import threading
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection

JARVIS_DIR = Path.home() / "Documents" / "jarvis"
ERROR_LOG   = JARVIS_DIR / "logs" / "jarvis_error.log"

URGENT_KEYWORDS = [
    "deadline", "urgent", "asap", "invoice", "overdue",
    "payment", "immediately", "critical", "action required",
]


def _ensure_monitor_table():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS monitor_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.commit()
    conn.close()


def _get_state(key: str) -> str | None:
    conn = get_connection()
    row = conn.execute("SELECT value FROM monitor_state WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else None


def _set_state(key: str, value: str):
    conn = get_connection()
    conn.execute("""
        INSERT INTO monitor_state (key, value, updated_at)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
    """, (key, value))
    conn.commit()
    conn.close()


class ProactiveMonitor:
    def __init__(self, notify_fn, gmail=None, calendar=None):
        _ensure_monitor_table()
        self.notify = notify_fn   # voice_ui_emit(role, text) or lambda text: ...
        self.gmail = gmail
        self.calendar = calendar

    def _notify(self, text: str):
        """Push a notification through the UI and voice pipeline."""
        try:
            if callable(self.notify):
                # voice_ui_emit takes (role, content)
                import inspect
                sig = inspect.signature(self.notify)
                if len(sig.parameters) >= 2:
                    self.notify("jarvis", text)
                else:
                    self.notify(text)
        except Exception as e:
            print(f"[Monitor] notify failed: {e}")

    def start_all(self):
        # NOTE: email + calendar are now handled by the proactive *voice* engine
        # (core/proactive_alerts.py), which speaks alerts aloud. Only the unique
        # log-error watcher remains here to avoid duplicate notifications.
        monitors = [
            (self._log_error_monitor, 5 * 60,  "log-error"),
        ]
        for fn, interval, name in monitors:
            t = threading.Thread(
                target=self._run_loop,
                args=(fn, interval, name),
                daemon=True,
            )
            t.start()
            print(f"✅ Monitor started: {name} (every {interval//60}m)")

    def _run_loop(self, fn, interval: int, name: str):
        # Stagger startup so all three don't hit at once
        time.sleep(30)
        while True:
            try:
                fn()
            except Exception as e:
                print(f"[Monitor {name}] Error: {e}")
            time.sleep(interval)

    # ── Monitor 1: Email urgency ─────────────────────────────

    def _email_urgency_monitor(self):
        if not self.gmail:
            return
        try:
            emails = self.gmail.get_unread_emails(max_results=10)
            if not emails:
                return
            notified_key = "email_notified_ids"
            notified_raw = _get_state(notified_key) or ""
            notified_ids = set(notified_raw.split(",")) if notified_raw else set()

            new_notified = set()
            for email in emails:
                msg_id = email.get("id", "")
                if msg_id in notified_ids:
                    new_notified.add(msg_id)
                    continue

                subject = (email.get("subject") or "").lower()
                body    = (email.get("snippet") or "").lower()
                text    = subject + " " + body

                if any(kw in text for kw in URGENT_KEYWORDS):
                    sender  = email.get("from", "someone")
                    subj    = email.get("subject", "no subject")
                    self._notify(
                        f"Heads up — urgent email from {sender}: '{subj}'. "
                        "Want me to read it?"
                    )
                    new_notified.add(msg_id)
                else:
                    new_notified.add(msg_id)

            _set_state(notified_key, ",".join(new_notified))
        except Exception as e:
            print(f"[Monitor email] {e}")

    # ── Monitor 2: Calendar upcoming ────────────────────────

    def _calendar_upcoming_monitor(self):
        if not self.calendar:
            return
        try:
            notified_key = "calendar_notified_events"
            notified_raw = _get_state(notified_key) or ""
            notified_ids = set(notified_raw.split(",")) if notified_raw else set()

            now = datetime.utcnow()
            window_end = now + timedelta(minutes=30)
            t_min = now.isoformat() + "Z"
            t_max = window_end.isoformat() + "Z"

            svc = self.calendar._get_service()
            if not svc:
                return
            result = svc.events().list(
                calendarId="primary",
                timeMin=t_min,
                timeMax=t_max,
                maxResults=5,
                singleEvents=True,
                orderBy="startTime",
            ).execute()

            new_notified = set(notified_ids)
            for event in result.get("items", []):
                event_id = event.get("id", "")
                if event_id in notified_ids:
                    continue

                title = event.get("summary", "an event")
                start_str = event["start"].get("dateTime", event["start"].get("date", ""))
                if "T" in start_str:
                    from datetime import timezone
                    dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
                    # Convert to local naive for display
                    local_dt = dt.astimezone().replace(tzinfo=None)
                    minutes_away = int((local_dt - datetime.now()).total_seconds() / 60)
                    if 20 <= minutes_away <= 30:
                        self._notify(f"You have '{title}' in about {minutes_away} minutes.")
                        new_notified.add(event_id)
                    elif minutes_away >= 0:
                        # Track it anyway so we don't fire repeatedly
                        new_notified.add(event_id)

            _set_state(notified_key, ",".join(new_notified))
        except Exception as e:
            print(f"[Monitor calendar] {e}")

    # ── Monitor 3: Log error ─────────────────────────────────

    def _log_error_monitor(self):
        try:
            if not ERROR_LOG.exists():
                return

            last_check_str = _get_state("log_monitor_last_check")
            now_ts = time.time()

            if last_check_str:
                last_check = float(last_check_str)
            else:
                # First run — baseline without notifying
                _set_state("log_monitor_last_check", str(now_ts))
                return

            # Read new lines added since last check
            content = ERROR_LOG.read_text(encoding="utf-8", errors="ignore")
            lines = content.splitlines()

            # Find lines with recent timestamps or just count new error lines
            # Simple approach: look for "ERROR" or "Traceback" in the last 20 lines
            new_errors = []
            for line in lines[-20:]:
                if any(kw in line for kw in ("ERROR", "Traceback", "Exception", "CRITICAL")):
                    new_errors.append(line)

            # Only notify if there's something new we haven't seen
            last_notified_hash = _get_state("log_monitor_last_hash") or ""
            current_hash = str(hash("".join(new_errors[-3:])))

            if new_errors and current_hash != last_notified_hash:
                # Extract the most recent error line for the notification
                error_preview = ""
                for line in reversed(lines[-20:]):
                    if any(kw in line for kw in ("ERROR", "Traceback", "Exception", "CRITICAL")):
                        # Clean up the line — strip timestamps and log prefixes
                        clean = re.sub(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[,\d]* ', '', line)
                        clean = re.sub(r'^(ERROR|WARNING|CRITICAL):?\s*', '', clean).strip()
                        if clean and len(clean) > 5:
                            error_preview = clean[:120]
                            break

                msg = (
                    f"Error detected: {error_preview}. "
                    f"Say 'Jarvis fix yourself' to patch it."
                    if error_preview
                    else "I found an error in my logs. Say 'Jarvis fix yourself' to fix it."
                )
                self._notify(msg)
                _set_state("log_monitor_last_hash", current_hash)

            _set_state("log_monitor_last_check", str(now_ts))
        except Exception as e:
            print(f"[Monitor logs] {e}")
