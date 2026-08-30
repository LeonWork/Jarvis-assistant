"""
JARVIS PROACTIVE ALERT ENGINE
=============================
Jarvis speaks up unprompted — exactly like movie JARVIS.

A single async loop ticks every 60 seconds and asks each monitor whether it has
something worth saying. A monitor returns either ``None`` (stay quiet) or an
:class:`Alert`. When an alert fires Jarvis speaks it immediately through the same
TTS pipeline the voice assistant uses (``va.speaker.speak``) — no user command
required — and, where it makes sense, arms a 30-second "Shall I…" follow-up that
the user can accept by voice.

Design notes
------------
* The engine never holds its own copy of the voice assistant. It receives a
  ``get_va`` callable so it survives the voice thread booting after the server.
* Every alert is gated through ``proactive_cooldowns`` so the same thing is never
  said twice inside its cooldown window.
* Alerts are suppressed while Jarvis is already speaking, mid-command, or quiet /
  do-not-disturb is active — we never talk over the user.
* Blocking work (psutil sampling, Google API calls, TTS) runs in worker threads
  so the loop itself never blocks.
"""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection

# Module-level barge-in flag. The listener already keys off speaker.is_speaking,
# but this exposes the proactive-speech state explicitly for the STT pipeline and
# for observability/tests.
jarvis_speaking: bool = False


# ── Cooldown / dedup store ────────────────────────────────────────────────────

def _ensure_cooldown_table() -> None:
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS proactive_cooldowns (
            monitor_name TEXT NOT NULL,
            key          TEXT NOT NULL,
            last_fired   DATETIME NOT NULL,
            PRIMARY KEY (monitor_name, key)
        )
    """)
    conn.commit()
    conn.close()


def _claim_cooldown(monitor_name: str, key: str, cooldown_seconds: int) -> bool:
    """Atomically check-and-set a cooldown.

    Returns True if the alert is clear to fire (and records the fire time);
    False if it is still inside its cooldown window.
    """
    _ensure_cooldown_table()
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT last_fired FROM proactive_cooldowns WHERE monitor_name = ? AND key = ?",
            (monitor_name, key),
        ).fetchone()
        now = datetime.now()
        if row:
            try:
                last = datetime.fromisoformat(row["last_fired"])
            except Exception:
                last = None
            if last and (now - last).total_seconds() < cooldown_seconds:
                return False
        conn.execute("""
            INSERT INTO proactive_cooldowns (monitor_name, key, last_fired)
            VALUES (?, ?, ?)
            ON CONFLICT(monitor_name, key)
            DO UPDATE SET last_fired = excluded.last_fired
        """, (monitor_name, key, now.isoformat()))
        conn.commit()
        return True
    finally:
        conn.close()


# ── Alert payload ─────────────────────────────────────────────────────────────

@dataclass
class Alert:
    """What a monitor wants Jarvis to say."""
    speech: str                                   # spoken text (1-2 sentences)
    cooldown_key: str                             # dedup key within the monitor
    ui_text: Optional[str] = None                 # richer text for the UI (defaults to speech)
    on_accept: Optional[Callable[[], Optional[str]]] = None  # run if user says yes <30s

    def __str__(self) -> str:  # so loose `str(alert)` / truthiness reads naturally
        return self.speech


# ── Monitors ──────────────────────────────────────────────────────────────────

class CalendarMonitor:
    """Speaks up ~10 minutes before a calendar event starts."""
    name = "calendar"
    cooldown = 5 * 60  # per-event

    def __init__(self, calendar=None, research=None):
        self._calendar = calendar
        self._research = research

    @property
    def calendar(self):
        if self._calendar is None:
            try:
                from tools.gmail_calendar import JarvisCalendar
                self._calendar = JarvisCalendar()
            except Exception:
                self._calendar = None
        return self._calendar

    def check(self) -> Optional[Alert]:
        cal = self.calendar
        if not cal:
            return None
        svc = cal._get_service()
        if not svc:
            return None
        from datetime import timedelta
        now_utc = datetime.utcnow()
        result = svc.events().list(
            calendarId="primary",
            timeMin=now_utc.isoformat() + "Z",
            timeMax=(now_utc + timedelta(minutes=12)).isoformat() + "Z",
            maxResults=5,
            singleEvents=True,
            orderBy="startTime",
        ).execute()

        for event in result.get("items", []):
            start_str = event["start"].get("dateTime", event["start"].get("date", ""))
            if "T" not in start_str:  # all-day event — skip the 10-min nudge
                continue
            dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
            local_dt = dt.astimezone().replace(tzinfo=None)
            minutes_away = int((local_dt - datetime.now()).total_seconds() / 60)
            if 0 <= minutes_away <= 10:
                title = event.get("summary", "an event")
                event_id = event.get("id", title)
                when = "in a moment" if minutes_away <= 1 else f"in {minutes_away} minutes"
                return Alert(
                    speech=(
                        f"Sir, you have {title} {when}. "
                        "Would you like me to pull up any prep materials?"
                    ),
                    cooldown_key=event_id,
                    on_accept=self._make_prep(title),
                )
        return None

    def _make_prep(self, title: str):
        def _prep():
            if self._research is not None:
                try:
                    notes = self._research.search(f"quick prep brief for: {title}")
                    return str(notes)[:400]
                except Exception:
                    pass
            return f"I'll pull up what I have on {title}, sir."
        return _prep


class EmailMonitor:
    """Speaks up when a fresh unread email lands from a real sender."""
    name = "email"
    cooldown = 30 * 60  # per-sender

    # Senders we never proactively announce (newsletters, automation, etc.).
    _MUTED_HINTS = ("no-reply", "noreply", "no_reply", "donotreply",
                    "notifications@", "mailer-daemon", "newsletter")

    def __init__(self, gmail=None):
        self._gmail = gmail

    @property
    def gmail(self):
        if self._gmail is None:
            try:
                from tools.gmail_calendar import JarvisGmail
                self._gmail = JarvisGmail()
            except Exception:
                self._gmail = None
        return self._gmail

    def check(self) -> Optional[Alert]:
        gm = self.gmail
        if not gm or not getattr(gm, "service", None):
            return None
        # Only unread mail that arrived in the last ~5 minutes.
        listing = gm.service.users().messages().list(
            userId="me",
            labelIds=["INBOX", "UNREAD"],
            q="newer_than:5m",
            maxResults=5,
        ).execute()
        messages = listing.get("messages", [])
        if not messages:
            return None

        for msg in messages:
            email = gm._parse_email(msg["id"])
            if not email:
                continue
            raw_from = email.get("from", "") or ""
            if any(h in raw_from.lower() for h in self._MUTED_HINTS):
                continue
            sender_name = raw_from.split("<")[0].strip().strip('"') or raw_from
            sender_key = (raw_from.split("<")[-1].rstrip(">").strip().lower()
                          or sender_name.lower())
            subject = email.get("subject", "no subject")
            known = self._looks_like_a_name(sender_name)
            if known:
                speech = (
                    f"Sir, you have a new email from {sender_name} — {subject}. "
                    "Shall I read it?"
                )
            else:
                speech = (
                    f"Sir, you've received a message from someone claiming to be "
                    f"{sender_name} — {subject}. Shall I read it?"
                )
            return Alert(
                speech=speech,
                cooldown_key=sender_key,
                on_accept=self._make_reader(email),
            )
        return None

    @staticmethod
    def _looks_like_a_name(sender: str) -> bool:
        s = sender.strip()
        return bool(s) and "@" not in s and any(c.isalpha() for c in s)

    def _make_reader(self, email: dict):
        def _read():
            body = (email.get("body") or email.get("snippet") or "").strip()
            sender = (email.get("from", "") or "").split("<")[0].strip() or "They"
            if not body:
                return "There's no readable body, sir — only a subject line."
            return f"{sender} writes: {body[:400]}. Shall I draft a reply?"
        return _read


class SystemMonitor:
    """Watches CPU (sustained), RAM, and disk pressure."""
    name = "system"
    cooldown = 10 * 60  # per-resource

    CPU_THRESHOLD = 85.0
    CPU_SUSTAIN_SECONDS = 120
    RAM_THRESHOLD = 90.0
    DISK_THRESHOLD = 95.0

    def __init__(self):
        self._cpu_high_since: Optional[float] = None

    def check(self) -> Optional[Alert]:
        try:
            import psutil
        except Exception:
            return None

        cpu = psutil.cpu_percent(interval=1.0)
        now = time.time()
        if cpu >= self.CPU_THRESHOLD:
            if self._cpu_high_since is None:
                self._cpu_high_since = now
            elif now - self._cpu_high_since >= self.CPU_SUSTAIN_SECONDS:
                return Alert(
                    speech=(
                        f"Your MacBook is running hot — CPU at {int(cpu)} percent for "
                        "a couple of minutes now. Want me to check what's causing it?"
                    ),
                    cooldown_key="cpu",
                    on_accept=self._top_processes,
                )
        else:
            self._cpu_high_since = None

        ram = psutil.virtual_memory().percent
        if ram >= self.RAM_THRESHOLD:
            return Alert(
                speech=(
                    f"Sir, memory is at {int(ram)} percent. "
                    "Want me to check what's causing it?"
                ),
                cooldown_key="ram",
                on_accept=self._top_processes,
            )

        try:
            disk = psutil.disk_usage("/").percent
        except Exception:
            disk = 0.0
        if disk >= self.DISK_THRESHOLD:
            return Alert(
                speech=(
                    f"Sir, your startup disk is {int(disk)} percent full. "
                    "Shall I look for what's taking up the space?"
                ),
                cooldown_key="disk",
            )
        return None

    @staticmethod
    def _top_processes():
        try:
            import psutil
        except Exception:
            return "I can't reach the process table, sir."
        procs = []
        for p in psutil.process_iter(["name", "cpu_percent"]):
            try:
                procs.append((p.info["name"] or "?", p.info["cpu_percent"] or 0.0))
            except Exception:
                continue
        procs.sort(key=lambda x: x[1], reverse=True)
        top = ", ".join(f"{n}" for n, _ in procs[:3]) or "nothing obvious"
        # Killing is destructive — name the offenders and let Leon decide.
        return f"The heaviest consumers are {top}. Tell me which to quit, sir."


class WeatherMonitor:
    """Once each morning (~8am), warns if rain/snow is likely in Calgary."""
    name = "weather"
    cooldown = 24 * 60 * 60

    # Calgary, AB
    LAT, LON = 51.0447, -114.0719
    PRECIP_THRESHOLD = 50

    def __init__(self, research=None):
        self._research = research

    def check(self) -> Optional[Alert]:
        now = datetime.now()
        if not (now.hour == 8 and now.minute < 10):
            return None
        try:
            import requests
        except Exception:
            return None
        try:
            resp = requests.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": self.LAT,
                    "longitude": self.LON,
                    "hourly": "precipitation_probability,weathercode",
                    "forecast_days": 1,
                    "timezone": "America/Edmonton",
                },
                timeout=10,
            )
            data = resp.json()
        except Exception:
            return None

        hourly = data.get("hourly", {})
        probs = [p for p in hourly.get("precipitation_probability", []) if p is not None]
        codes = hourly.get("weathercode", [])
        if not probs:
            return None
        max_prob = max(probs)
        if max_prob < self.PRECIP_THRESHOLD:
            return None
        condition = self._condition(codes)
        return Alert(
            speech=f"Heads up, sir — there's a {int(max_prob)} percent chance of {condition} today.",
            cooldown_key=now.strftime("%Y-%m-%d"),
        )

    @staticmethod
    def _condition(codes) -> str:
        snow = {71, 73, 75, 77, 85, 86}
        rain = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82}
        storm = {95, 96, 99}
        cset = {c for c in codes if c is not None}
        if cset & storm:
            return "thunderstorms"
        if cset & snow:
            return "snow"
        if cset & rain:
            return "rain"
        return "precipitation"


class MorningBriefingMonitor:
    """Fires the daily briefing at the configured time (default 08:00 Calgary)."""
    name = "morning_briefing"
    cooldown = 24 * 60 * 60

    def __init__(self, va=None):
        self._va = va

    def check(self) -> Optional[Alert]:
        try:
            import config.config as cfg
            enabled = getattr(cfg, "MORNING_BRIEFING_ENABLED", True)
            briefing_time = getattr(cfg, "MORNING_BRIEFING_TIME", "08:00")
            target_h, target_m = map(int, briefing_time.split(":"))
        except Exception:
            return None
        if not enabled:
            return None
        now = datetime.now()
        # Fire inside the minute window the loop can actually hit (ticks ~60s).
        if not (now.hour == target_h and target_m <= now.minute < target_m + 2):
            return None

        va = self._va
        parts = []
        if va is not None:
            if getattr(va, "research", None):
                try:
                    parts.append(f"WEATHER:\n{va.research.get_weather()}")
                except Exception:
                    pass
            if getattr(va, "calendar", None):
                try:
                    parts.append(f"TODAY:\n{va.calendar.get_todays_events()}")
                except Exception:
                    pass
            if getattr(va, "gmail", None):
                try:
                    parts.append(f"INBOX:\n{va.gmail.summarize_inbox()}")
                except Exception:
                    pass
            if getattr(va, "mission_manager", None):
                try:
                    parts.append(f"MONEY MOVE:\n{va.mission_manager.daily_money_move()}")
                except Exception:
                    pass

        try:
            from core.commitment_tracker import morning_commitments_line
            cline = morning_commitments_line()
            if cline:
                parts.append(f"COMMITMENTS:\n{cline}")
        except Exception:
            pass

        ui_text = "Good morning, sir. Here's your briefing.\n\n" + "\n\n".join(parts)
        spoken = (
            f"Good morning, sir. It's {now.strftime('%A %B %d')}. "
            + " ".join(parts)[:500]
        )
        return Alert(
            speech=spoken,
            ui_text=ui_text,
            cooldown_key=now.strftime("%Y-%m-%d"),
        )


class CommitmentDebriefMonitor:
    """9pm accountability check-in. Speaks open commitments, then (on yes) hands
    off to the voice pipeline's one-by-one review."""
    name = "commitment_debrief"
    cooldown = 20 * 60 * 60

    # Fire window (24h clock). Overridable for testing.
    FIRE_HOUR = 21
    FIRE_MINUTE = 0

    def __init__(self, va=None):
        self._va = va

    def check(self) -> Optional[Alert]:
        now = datetime.now()
        if not (now.hour == self.FIRE_HOUR
                and self.FIRE_MINUTE <= now.minute < self.FIRE_MINUTE + 5):
            return None
        try:
            from core.commitment_tracker import build_debrief
            debrief = build_debrief()
        except Exception:
            return None
        if not debrief:
            return None  # nothing open → stay quiet
        speech, items = debrief
        va = self._va
        on_accept = None
        if va is not None and hasattr(va, "_start_commitment_review"):
            on_accept = lambda items=items: va._start_commitment_review(items)
        return Alert(
            speech=speech,
            cooldown_key=now.strftime("%Y-%m-%d"),
            on_accept=on_accept,
        )


# ── Engine ────────────────────────────────────────────────────────────────────

class ProactiveAlertEngine:
    """Async loop that polls every monitor and speaks the first alert per tick."""

    def __init__(self, get_va: Callable[[], object], interval: int = 60):
        self.get_va = get_va
        self.interval = interval
        self.monitors: list = []
        self._built = False
        _ensure_cooldown_table()

    def _build_monitors(self, va) -> None:
        self.monitors = [
            MorningBriefingMonitor(va=va),
            CommitmentDebriefMonitor(va=va),
            CalendarMonitor(calendar=getattr(va, "calendar", None),
                            research=getattr(va, "research", None)),
            EmailMonitor(gmail=getattr(va, "gmail", None)),
            WeatherMonitor(research=getattr(va, "research", None)),
            SystemMonitor(),
        ]
        self._built = True

    @staticmethod
    def _is_silenced(va) -> bool:
        listener = getattr(va, "listener", None)
        if listener is not None:
            if getattr(listener, "quiet_mode", False):
                return True
            if getattr(listener, "do_not_disturb", False):
                return True
        # Meeting guard: never fire proactive alerts while Leon is in a call.
        try:
            import core.ambient_context as ambient
            if ambient.is_in_meeting():
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def _is_busy(va) -> bool:
        if getattr(va, "processing", False):
            return True
        speaker = getattr(va, "speaker", None)
        if speaker is not None and getattr(speaker, "is_speaking", False):
            return True
        return False

    async def run(self) -> None:
        print("🔔 Proactive alert engine running (tick every "
              f"{self.interval}s)")
        try:
            while True:
                try:
                    await self._tick()
                except Exception as e:  # never let one tick kill the loop
                    print(f"[Proactive] tick error: {e}")
                await asyncio.sleep(self.interval)
        except asyncio.CancelledError:
            print("🔕 Proactive alert engine stopped")
            raise

    async def _tick(self) -> None:
        va = self.get_va()
        if va is None:
            return
        if self._is_silenced(va) or self._is_busy(va):
            return
        if not self._built:
            self._build_monitors(va)

        for mon in self.monitors:
            try:
                alert = await asyncio.to_thread(mon.check)
            except Exception as e:
                print(f"[Proactive] {mon.name} check failed: {e}")
                continue
            if not alert:
                continue
            if not _claim_cooldown(mon.name, alert.cooldown_key, mon.cooldown):
                continue
            await self._fire(va, alert)
            return  # one alert per tick — never dogpile

    async def _fire(self, va, alert: Alert) -> None:
        global jarvis_speaking
        # Mirror to the UI first (richer text if provided).
        ui_emit = getattr(va, "ui_emit", None)
        if callable(ui_emit):
            try:
                ui_emit("jarvis", alert.ui_text or alert.speech)
            except Exception:
                pass

        speaker = getattr(va, "speaker", None)
        if speaker is None:
            return
        jarvis_speaking = True
        try:
            gen_id = speaker.reset()
            await asyncio.to_thread(speaker.speak, alert.speech, gen_id)
        finally:
            jarvis_speaking = False

        # Arm the 30-second "Shall I…" follow-up.
        if alert.on_accept is not None:
            try:
                va._pending_proactive = {
                    "on_accept": alert.on_accept,
                    "expires": time.time() + 30,
                }
            except Exception:
                pass


async def start_monitor_loop(get_va: Callable[[], object], interval: int = 60) -> None:
    """Entrypoint: build the engine and run its loop (await this in a task)."""
    engine = ProactiveAlertEngine(get_va=get_va, interval=interval)
    await engine.run()
