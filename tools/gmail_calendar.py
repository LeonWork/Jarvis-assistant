"""
JARVIS GMAIL + CALENDAR INTEGRATION
Reads emails, drafts replies, manages calendar.
Run this file once to authenticate with Google.
"""

import os
import sys
import json
import uuid
from pathlib import Path
from datetime import datetime, timedelta, date
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

# Google API
try:
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    import base64
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart
    GOOGLE_AVAILABLE = True
except ImportError:
    GOOGLE_AVAILABLE = False
    print("⚠️  Google libraries not installed.")
    print("Run: pip3 install google-auth google-auth-oauthlib google-auth-httplib2 google-api-python-client")

from memory.memory import log_task

# FIDES turn-taint invariant (Phase 2). Guarded so a core-import problem can
# never break the Gmail router: if it can't load, TurnTaint is None (no turn is
# created) and fides_check fails open (Decision.allowed) exactly as it does for a
# None turn — matching the fail-open philosophy of the Phase-1 firewall helper.
try:
    from core.turn_taint import TurnTaint, fides_check
except Exception:  # pragma: no cover - defensive
    TurnTaint = None

    def fides_check(kind, turn, *, approved=False, args_text=""):
        from dataclasses import dataclass

        @dataclass
        class _D:
            allowed: bool = True
            reason: str = ""

        return _D()


def _guard_scan_email(body: str, source: str = "gmail") -> None:
    """Additive: hand outbound email content to the guardrails security layer
    before it is sent/drafted. WARN mode — detection/logging only, never blocks
    or alters the message. Fully guarded so it can never break the send path."""
    try:
        from core.guardrails import guard_scan
        guard_scan(body, direction="output", source=source)
    except Exception:
        pass


def _firewall_inbound(text: str, source: str = "gmail", turn=None) -> str:
    """Injection defense for INBOUND (untrusted) email content: route it through
    the output firewall before it reaches model context. WARN mode — benign text
    passes through unchanged; text carrying prompt-injection markers is
    neutralized + fenced in <untrusted-content> and a metadata-only
    security_events row is written. Fail-open by design: a firewall error must
    never break an email read.

    Phase 2: when a per-turn ``turn`` (TurnTaint) is supplied, a flagged read
    marks that turn untrusted, so a same-turn gmail_send/gmail_reply staging is
    evaluated by fides_check (see route_gmail_calendar_command). Passing turn=None
    is the Phase-1 behavior (neutralize + log only) — used by callers with no
    send in the same turn (e.g. the /status briefing, proactive alerts)."""
    if not text:
        return text
    try:
        from core.output_firewall import firewall_tool_output
        return firewall_tool_output(text, source=source, turn=turn).clean_text
    except Exception:
        return text


def _fides_stamp(payload: dict, gate) -> str:
    """Apply a FIDES stage-time decision to a pending send/reply.

    On this conversational path the approval_store gate ALREADY requires an
    exact-phrase confirmation for every send/reply, so FIDES does not (and must
    not) change the confirm phrases or TTL. What it adds when the turn is tainted
    (``gate.allowed`` is False — the read consumed injection-flagged content):
      * an auditable ``fides_tainted`` marker + reason recorded on the staged
        payload (persisted in approval_store), and
      * a warning line appended to the confirmation prompt, so the mandatory
        human confirmation is INFORMED that the draft came from flagged content.
    Returns the warning suffix (or "" when the turn is clean)."""
    if gate is None or getattr(gate, "allowed", True):
        return ""
    payload["fides_tainted"] = True
    payload["fides_reason"] = getattr(gate, "reason", "")
    return ("\n\n⚠️ Heads-up: this draft was built from an email that tripped the "
            "injection filter — read it over before you confirm.")


SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    # gmail.modify = label/state changes only (archive, mark read/unread).
    # Broader than readonly but NOT send — it cannot send or alter message
    # content. Added Phase 7 sub-session 3. NOTE: adding a scope means the
    # existing token (granted before this scope existed) must be re-authorized
    # via `python tools/auth_google.py` before modify calls will work.
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
]

CREDENTIALS_PATH = Path(__file__).parent.parent / "config" / "google_credentials.json"
TOKEN_PATH = Path(__file__).parent.parent / "config" / "google_token.json"


# mtime of the token file when a refresh last failed with a permanent error
# (invalid_grant = expired/revoked refresh token). While the file is unchanged
# there is no point re-trying — every retry is a doomed network round-trip plus
# log spam (monitors hit this every few minutes). Re-running tools/auth_google.py
# rewrites the file (new mtime), which clears this automatically.
_refresh_failed_mtime = None


def _load_credentials():
    """Load Google OAuth credentials, refreshing automatically if expired."""
    global _refresh_failed_mtime

    if not GOOGLE_AVAILABLE:
        return None

    if not TOKEN_PATH.exists():
        print("[DBG CAL] Token file not found — re-authentication required")
        return None

    token_mtime = TOKEN_PATH.stat().st_mtime
    if _refresh_failed_mtime == token_mtime:
        # Known-revoked token, file unchanged since the failure — skip silently.
        return None

    try:
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    except Exception as e:
        print(f"[DBG CAL] Failed to load token file: {e}")
        return None

    if creds.expired and creds.refresh_token:
        print("[DBG CAL] Token expired — refreshing...")
        try:
            creds.refresh(Request())
            with open(TOKEN_PATH, "w") as f:
                f.write(creds.to_json())
            print(f"[DBG CAL] Token refreshed and saved — expires {creds.expiry}")
        except Exception as e:
            print(f"[DBG CAL] Token refresh failed — {e}")
            print("[DBG CAL] Re-authentication required: run python tools/auth_google.py")
            if "invalid_grant" in str(e):
                # Permanent failure — remember it so we don't hammer Google's
                # token endpoint on every calendar/gmail call until re-auth.
                _refresh_failed_mtime = token_mtime
            return None
    elif not creds.valid:
        print("[DBG CAL] Token invalid and cannot be refreshed — re-authentication required")
        return None
    else:
        print(f"[DBG CAL] Google credentials valid — expires {creds.expiry}")

    return creds


# Keep old name as alias so nothing outside this file breaks
def get_google_credentials():
    return _load_credentials()


# ── GMAIL ────────────────────────────────────────────────────

class JarvisGmail:
    def __init__(self):
        if not GOOGLE_AVAILABLE:
            print("⚠️  Gmail unavailable — install Google libraries")
            self.service = None
            return

        creds = _load_credentials()
        if creds:
            self.service = build("gmail", "v1", credentials=creds)
            print("📧 Gmail connected")
        else:
            self.service = None
            print("[DBG CAL] Gmail service not initialised — credentials unavailable")

    def get_unread_emails(self, max_results: int = 10, turn=None) -> list:
        """Get unread emails from inbox. ``turn`` (TurnTaint, Phase 2) is
        forwarded to _parse_email so a flagged body taints the current turn."""
        if not self.service:
            return []

        try:
            result = self.service.users().messages().list(
                userId="me",
                labelIds=["INBOX", "UNREAD"],
                maxResults=max_results
            ).execute()

            messages = result.get("messages", [])
            emails = []

            for msg in messages:
                email = self._parse_email(msg["id"], turn=turn)
                if email:
                    emails.append(email)

            return emails

        except Exception as e:
            print(f"Gmail error: {e}")
            return []

    def _parse_email(self, msg_id: str, turn=None) -> dict:
        """Parse a Gmail message into a clean dict. ``turn`` (TurnTaint, Phase 2)
        is passed to the body firewall so a flagged inbound body marks the turn."""
        try:
            msg = self.service.users().messages().get(
                userId="me", id=msg_id, format="full"
            ).execute()

            headers = msg["payload"].get("headers", [])
            header_dict = {h["name"]: h["value"] for h in headers}

            # Get body
            body = ""
            payload = msg["payload"]

            if "parts" in payload:
                for part in payload["parts"]:
                    if part["mimeType"] == "text/plain":
                        data = part["body"].get("data", "")
                        if data:
                            body = base64.urlsafe_b64decode(data).decode("utf-8")
                            break
            elif "body" in payload:
                data = payload["body"].get("data", "")
                if data:
                    body = base64.urlsafe_b64decode(data).decode("utf-8")

            return {
                "id": msg_id,
                "from": header_dict.get("From", "Unknown"),
                "subject": header_dict.get("Subject", "No subject"),
                "date": header_dict.get("Date", ""),
                # Body is untrusted inbound content and is fed to the model by
                # every consumer (read-email response, generate_smart_reply's
                # prompt). Firewall it at this single decode chokepoint so all of
                # them are covered. NOTE: only `body` is firewalled here — the
                # send path reuses `subject`/`from` for the outbound "Re:" line and
                # addressing, so those are left pristine and firewalled instead at
                # the model-facing outputs (summarize_inbox / generate_smart_reply
                # / the read-email branch). Body is never used outbound.
                "body": _firewall_inbound(body[:2000], turn=turn),
                "snippet": msg.get("snippet", ""),
            }

        except Exception as e:
            print(f"Email parse error: {e}")
            return None

    def summarize_inbox(self, turn=None) -> str:
        """Get a Jarvis-style inbox summary. ``turn`` (TurnTaint, Phase 2) taints
        the current turn if any surfaced subject/snippet trips the firewall."""
        emails = self.get_unread_emails(max_results=10, turn=turn)

        if not emails:
            return "Inbox is clear. No unread emails."

        lines = [f"You have {len(emails)} unread email{'s' if len(emails) > 1 else ''}:\n"]

        for i, email in enumerate(emails, 1):
            sender = email["from"].split("<")[0].strip()
            subject = email["subject"][:60]
            snippet = email["snippet"][:100]
            lines.append(f"{i}. From: {sender}")
            lines.append(f"   Subject: {subject}")
            lines.append(f"   {snippet}...")
            lines.append("")

        log_task("gmail", "Checked inbox", f"{len(emails)} unread")
        # Firewall the fully-assembled summary (post-truncation) so injection in a
        # subject/snippet can't reach the model, covering every caller of this
        # function (router, morning briefing, web /status, proactive alerts).
        return _firewall_inbound("\n".join(lines), turn=turn)

    def send_email(self, to: str, subject: str, body: str, confirm: bool = True,
                   request_id: str | None = None) -> str:
        """Send an email. Always confirms first.

        ``request_id`` (Phase 3, #8): an idempotency key stamped on the staged
        payload at confirm time. Gmail's send has no native idempotency token,
        so a crash-retry of the SAME confirmed request could double-send —
        dedup_send records the id + outcome around the real send so a retry
        returns the prior outcome instead of sending twice.
        """
        if confirm:
            return f"CONFIRM_REQUIRED: Send email to {to} — Subject: '{subject}'"

        if not self.service:
            return "Gmail not connected."

        _guard_scan_email(body)

        def _do_send() -> str:
            message = MIMEMultipart()
            message["to"] = to
            message["subject"] = subject
            message.attach(MIMEText(body, "plain"))

            raw = base64.urlsafe_b64encode(
                message.as_bytes()
            ).decode("utf-8")

            self.service.users().messages().send(
                userId="me",
                body={"raw": raw}
            ).execute()

            log_task("gmail", f"Sent email to {to}", subject)
            return f"Email sent to {to}."

        try:
            from tools.gmail_idempotency import dedup_send
            return dedup_send(request_id, "gmail_send", _do_send)
        except Exception as e:
            return f"Failed to send email: {str(e)}"

    def draft_reply(self, email: dict, reply_body: str) -> str:
        """Create a draft reply to an email."""
        if not self.service:
            return "Gmail not connected."

        _guard_scan_email(reply_body)
        try:
            message = MIMEText(reply_body)
            message["to"] = email["from"]
            message["subject"] = f"Re: {email['subject']}"

            raw = base64.urlsafe_b64encode(
                message.as_bytes()
            ).decode("utf-8")

            self.service.users().drafts().create(
                userId="me",
                body={"message": {"raw": raw}}
            ).execute()

            return f"Draft created — reply to {email['from']}"

        except Exception as e:
            return f"Draft failed: {str(e)}"

    def generate_smart_reply(self, email: dict, turn=None) -> str:
        """Use the GPT-primary model seam to draft a smart email reply. ``turn``
        (TurnTaint, Phase 2): drafting a reply reads the inbound email straight
        into an LLM prompt, so a flagged subject/body taints this turn, which
        gmail_reply staging then checks via fides_check."""
        try:
            from core.api_client import call_model
            from config.config import MODEL_SIMPLE as MODEL_NORMAL

            # `body` arrives already firewalled from _parse_email; `subject` is
            # kept raw on the dict for the send path, so neutralize it here before
            # it enters the drafting prompt (this is a direct email→LLM surface).
            # Pass `turn` so a flagged subject marks the turn tainted. Also
            # re-run the (already-fenced) body through the firewall with `turn`
            # so body-borne injection — detected at _parse_email time without a
            # turn — still surfaces into THIS turn's taint at draft time.
            _firewall_inbound(email.get("body", ""), turn=turn)
            prompt = (
                f"You are drafting a reply on behalf of the user to the following email.\n\n"
                f"FROM: {email['from']}\n"
                f"SUBJECT: {_firewall_inbound(email['subject'], turn=turn)}\n"
                f"DATE: {email['date']}\n\n"
                f"EMAIL BODY:\n{email['body']}\n\n"
                f"Write a concise, professional reply. Be natural and direct. "
                f"Do not include a subject line or greeting header — just the body text. "
                f"Do not add placeholder text like [Your Name] — just write the reply."
            )

            response = call_model(
                model=MODEL_NORMAL,
                max_tokens=512,
                system="You are JARVIS, drafting email replies for your user. Be concise, professional, and natural.",
                messages=[{"role": "user", "content": prompt}],
            )
            return response.content[0].text.strip()
        except Exception as e:
            return f"Could not generate reply: {e}"

    def send_reply(self, email: dict, reply_body: str, confirm: bool = True,
                   request_id: str | None = None) -> str:
        """Send a reply to an email.

        ``request_id`` (Phase 3, #8): idempotency key — see send_email. A
        crash-retry of the same confirmed reply returns the prior outcome
        instead of re-sending.
        """
        sender = email["from"].split("<")[0].strip()
        if confirm:
            preview = reply_body[:120].replace("\n", " ")
            return f"CONFIRM_REQUIRED: Send reply to {sender} — \"{preview}...\""

        if not self.service:
            return "Gmail not connected."

        _guard_scan_email(reply_body)

        def _do_send() -> str:
            message = MIMEText(reply_body, "plain")
            message["to"] = email["from"]
            message["subject"] = f"Re: {email['subject']}"

            raw = base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")
            self.service.users().messages().send(
                userId="me", body={"raw": raw}
            ).execute()

            log_task("gmail", f"Sent reply to {email['from']}", email["subject"])
            return f"Reply sent to {sender}."

        try:
            from tools.gmail_idempotency import dedup_send
            return dedup_send(request_id, "gmail_reply", _do_send)
        except Exception as e:
            return f"Failed to send reply: {str(e)}"


# ── GOOGLE CALENDAR ──────────────────────────────────────────

class JarvisCalendar:
    def __init__(self):
        if not GOOGLE_AVAILABLE:
            print("⚠️  Calendar unavailable — install Google libraries")
            self.service = None
            return

        creds = _load_credentials()
        if creds:
            self.service = build("calendar", "v3", credentials=creds)
            print("📅 Calendar connected")
        else:
            self.service = None
            print("[DBG CAL] Calendar service not initialised — credentials unavailable")

    def _get_service(self):
        """Return a calendar service built from fresh (auto-refreshed) credentials."""
        creds = _load_credentials()
        if not creds:
            return None
        return build("calendar", "v3", credentials=creds)

    def get_todays_events(self) -> str:
        """Get all events for today."""
        print("[DBG CAL] get_todays_events() called")

        service = self._get_service()
        if not service:
            print("[DBG CAL] get_todays_events() — no service available")
            return "Calendar not connected."

        try:
            print("[DBG CAL] fetching events...")
            now = datetime.utcnow()
            start = now.replace(hour=0, minute=0, second=0).isoformat() + "Z"
            end = now.replace(hour=23, minute=59, second=59).isoformat() + "Z"

            events_result = service.events().list(
                calendarId="primary",
                timeMin=start,
                timeMax=end,
                singleEvents=True,
                orderBy="startTime"
            ).execute()

            events = events_result.get("items", [])
            print(f"[DBG CAL] events returned: {len(events)}")

            if not events:
                result = "You're clear today, nothing on the calendar."
                print(f"[DBG CAL] result: {result!r}")
                return result

            lines = [f"You have {len(events)} event{'s' if len(events) > 1 else ''} today:\n"]

            for event in events:
                start_time = event["start"].get("dateTime", event["start"].get("date", ""))
                if "T" in start_time:
                    dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
                    time_str = dt.strftime("%I:%M %p")
                else:
                    time_str = "All day"

                summary = event.get("summary", "Untitled event")
                location = event.get("location", "")
                lines.append(f"• {time_str} — {summary}")
                if location:
                    lines.append(f"  📍 {location}")

            log_task("calendar", "Checked today's events", f"{len(events)} events")
            result = "\n".join(lines)
            print(f"[DBG CAL] result: {result[:100]!r}")
            return result

        except Exception as e:
            import traceback
            print(f"[DBG CAL] get_todays_events() exception: {e}")
            traceback.print_exc()
            return f"Calendar error: {str(e)}"

    def get_upcoming_events(self, days: int = 7) -> str:
        """Get events for the next N days."""
        if not self.service:
            return "Calendar not connected."

        try:
            now = datetime.utcnow().isoformat() + "Z"
            end = (datetime.utcnow() + timedelta(days=days)).isoformat() + "Z"

            events_result = self.service.events().list(
                calendarId="primary",
                timeMin=now,
                timeMax=end,
                maxResults=20,
                singleEvents=True,
                orderBy="startTime"
            ).execute()

            events = events_result.get("items", [])

            if not events:
                return f"Nothing scheduled in the next {days} days."

            lines = [f"Next {days} days — {len(events)} event{'s' if len(events) > 1 else ''}:\n"]

            current_date = None
            for event in events:
                start_time = event["start"].get("dateTime", event["start"].get("date", ""))
                if "T" in start_time:
                    dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
                    date_str = dt.strftime("%A, %b %d")
                    time_str = dt.strftime("%I:%M %p")
                else:
                    dt = datetime.fromisoformat(start_time)
                    date_str = dt.strftime("%A, %b %d")
                    time_str = "All day"

                if date_str != current_date:
                    lines.append(f"\n{date_str}:")
                    current_date = date_str

                summary = event.get("summary", "Untitled")
                lines.append(f"  • {time_str} — {summary}")

            return "\n".join(lines)

        except Exception as e:
            return f"Calendar error: {str(e)}"

    def create_event(self, title: str, start: str, end: str,
                     description: str = "", confirm: bool = True) -> str:
        """Create a calendar event."""
        if confirm:
            return f"CONFIRM_REQUIRED: Create event '{title}' at {start}"

        if not self.service:
            return "Calendar not connected."

        try:
            event = {
                "summary": title,
                "description": description,
                "start": {"dateTime": start, "timeZone": "America/Edmonton"},
                "end": {"dateTime": end, "timeZone": "America/Edmonton"},
            }

            created = self.service.events().insert(
                calendarId="primary", body=event
            ).execute()

            log_task("calendar", f"Created event: {title}", start)
            return f"Event created: {title} at {start}"

        except Exception as e:
            return f"Failed to create event: {str(e)}"

    def find_conflicts(self, start: str, end: str) -> list:
        """Return existing timed events that overlap the proposed [start, end)
        window. `start`/`end` are naive local ISO strings (the same format
        create_event() consumes). A real Google Calendar read — used by the
        create path to surface double-books before inserting. Touching events
        (one ends exactly when the next begins) are NOT treated as conflicts.
        On any error or no-service, returns [] (fail-open: never block a create
        because the conflict probe failed)."""
        service = self._get_service()
        if not service:
            return []
        try:
            start_dt = datetime.fromisoformat(start)
            end_dt = datetime.fromisoformat(end)
            # Attach the local tz so the RFC3339 bounds carry the right offset
            # (system tz is America/Edmonton, matching create_event's timeZone).
            tmin = start_dt.astimezone().isoformat()
            tmax = end_dt.astimezone().isoformat()
            res = service.events().list(
                calendarId="primary", timeMin=tmin, timeMax=tmax,
                singleEvents=True, orderBy="startTime", maxResults=10,
            ).execute()
            conflicts = []
            for ev in res.get("items", []):
                s = ev["start"].get("dateTime")
                e = ev["end"].get("dateTime")
                if not s or not e:
                    continue  # ignore all-day events for overlap purposes
                es = datetime.fromisoformat(s).astimezone()
                ee = datetime.fromisoformat(e).astimezone()
                # Strict overlap — exclude back-to-back (touching) events.
                if es < end_dt.astimezone() and ee > start_dt.astimezone():
                    conflicts.append({
                        "summary": ev.get("summary", "Untitled"),
                        "time": es.strftime("%-I:%M %p"),
                    })
            return conflicts
        except Exception as e:
            print(f"[DBG CAL] find_conflicts error: {e}")
            return []


# ── Natural-language event date/time parsing ─────────────────
# Shared by the create branch below. The guiding rule (see the brief / report):
# NEVER silently default to today when a date reference is present but
# unresolved — return a clarify message instead, so "I created the event" always
# means the date was actually resolved, not guessed.

import re as _re

_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4,
    "saturday": 5, "sunday": 6,
    "mon": 0, "tues": 1, "tue": 1, "wed": 2, "weds": 2, "thurs": 3, "thur": 3,
    "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}
_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12, "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
# Tokens that mean "the user referred to a date" — used only to decide, when no
# concrete date parsed, whether to ask for clarification (a date word was there
# but we couldn't resolve it) versus default to today (no date word at all).
_DATE_HINT_RE = _re.compile(
    r'\b(' + "|".join(_WEEKDAYS) + "|" + "|".join(_MONTHS) +
    r'|next|week|weeks|month|months|tomorrow|today|tonight|day after|'
    r'\d{1,2}(?:st|nd|rd|th)|\d{1,2}/\d{1,2}|\d{4}-\d{1,2}-\d{1,2})\b', _re.I)


def _resolve_event_date(lower: str, today: date) -> tuple:
    """Resolve a spoken/typed date reference to a concrete date.

    Returns (date_or_None, clarify_or_None):
      - (date, None)  → resolved confidently.
      - (None, str)   → a date reference was present but ambiguous/unparseable;
                        the str is a clarifying question to ask the user.
      - (None, None)  → no date reference at all (caller may default to today).

    Weekday rule (documented): "this <day>" / bare "<day>" = the next upcoming
    occurrence, counting today (so "Tuesday" said on a Tuesday = today). "next
    <day>" = the same nearest upcoming occurrence, EXCEPT when today already IS
    that weekday, in which case it jumps a full week out. This matches the
    common reading where, mid-week, "next Tuesday" is simply the coming Tuesday.
    """
    # ── Explicit ISO date: 2026-06-30 ──
    m = _re.search(r'\b(\d{4})-(\d{1,2})-(\d{1,2})\b', lower)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3])), None
        except ValueError:
            return None, "that date doesn't look like a real one — what date did you mean?"

    # ── Numeric M/D or M/D/Y (US month-first): 6/30, 06/30/2026 ──
    m = _re.search(r'\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b', lower)
    if m:
        mo, d = int(m[1]), int(m[2])
        yr = m[3]
        if yr:
            yr = int(yr) + (2000 if int(yr) < 100 else 0)
        else:
            yr = today.year
        try:
            cand = date(yr, mo, d)
        except ValueError:
            return None, "that date doesn't look like a real one — what date did you mean?"
        if not m[3] and cand < today:        # bare M/D already past → next year
            try:
                cand = cand.replace(year=yr + 1)
            except ValueError:
                pass
        return cand, None

    # ── Month name + day (either order): "june 30", "30th of june" ──
    mon_pat = "|".join(_MONTHS)
    m = (_re.search(rf'\b({mon_pat})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b', lower)
         or None)
    md = None
    if m:
        md = (_MONTHS[m[1]], int(m[2]))
    else:
        m2 = _re.search(rf'\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({mon_pat})\b', lower)
        if m2:
            md = (_MONTHS[m2[2]], int(m2[1]))
    if md:
        mo, d = md
        try:
            cand = date(today.year, mo, d)
        except ValueError:
            return None, "that date doesn't look like a real one — what date did you mean?"
        if cand < today:
            cand = cand.replace(year=today.year + 1)
        return cand, None

    # ── Relative day words ──
    if "day after tomorrow" in lower:
        return today + timedelta(days=2), None
    if "tomorrow" in lower:
        return today + timedelta(days=1), None
    if _re.search(r'\b(today|tonight|this evening|this afternoon|this morning)\b', lower):
        return today, None

    # "in N days" / "in N weeks" / "in a week"
    m = _re.search(r'\bin\s+(\d+|a|an|one|two|three|four|five)\s+(day|week)s?\b', lower)
    if m:
        word_n = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
        n = word_n.get(m[1], None)
        if n is None:
            n = int(m[1])
        return today + timedelta(days=n * (7 if m[2] == "week" else 1)), None

    # Named weekday (with optional this/next modifier)
    wd_pat = "|".join(_WEEKDAYS)
    m = _re.search(rf'\b(this|next)?\s*({wd_pat})\b', lower)
    if m:
        modifier = (m[1] or "").strip()
        target = _WEEKDAYS[m[2]]
        nearest = (target - today.weekday()) % 7   # 0..6, 0 = today
        if modifier == "next":
            days_ahead = 7 if nearest == 0 else nearest
        else:                                       # "this <day>" / bare
            days_ahead = nearest                    # 0 → today
        return today + timedelta(days=days_ahead), None

    # "next week" with no weekday → Monday of next week (documented default)
    if _re.search(r'\bnext\s+week\b', lower):
        monday = today + timedelta(days=(7 - today.weekday()))
        return monday, None

    # ── No concrete date parsed. Was a date word even present? ──
    if _DATE_HINT_RE.search(lower):
        return None, ("I couldn't pin down the date — could you give me a specific "
                      "day, like \"next Tuesday\" or \"June 30\"?")
    return None, None   # no date reference at all → caller may default to today


def _resolve_event_time(lower: str) -> tuple:
    """Resolve a spoken/typed time to (hour, minute, assumed_note_or_None,
    had_time_bool).

    AM/PM inference (documented): when no am/pm is given — 8–11 → AM, 12 → noon,
    1–7 → PM (so "meeting at 3" = 3 PM, "at 9" = 9 AM). `assumed_note` is set
    ("AM"/"PM") only when we had to infer, so the caller can say so explicitly.
    """
    if "noon" in lower:
        return 12, 0, None, True
    if "midnight" in lower:
        return 0, 0, None, True

    # Pass 1: an explicit am/pm anywhere ("3pm", "10:30 a.m.")
    m = _re.search(r'\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\b', lower)
    if m:
        hour, minute = int(m[1]), int(m[2] or 0)
        if m[3] == "p" and hour != 12:
            hour += 12
        elif m[3] == "a" and hour == 12:
            hour = 0
        return hour, minute, None, True

    # Pass 2: an "at <n>" with no am/pm → infer daytime
    m = _re.search(r'\bat\s+(\d{1,2})(?::(\d{2}))?\b', lower)
    if m:
        hour, minute = int(m[1]), int(m[2] or 0)
        note = None
        if hour == 12:
            note = "PM"            # noon
        elif 1 <= hour <= 7:
            hour += 12
            note = "PM"
        elif 8 <= hour <= 11:
            note = "AM"
        return hour, minute, note, True

    return 9, 0, None, False        # no time given → default 09:00


def _fmt_day(d: date) -> str:
    return d.strftime("%A, %b %d").replace(" 0", " ")


def _fmt_time(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


# ── Natural Language Router ──────────────────────────────────

# ── Compose-and-send parsing (new email, not a reply) ─────────────────────────
import re as _compose_re

_EMAIL_RE = _compose_re.compile(r'[\w.+-]+@[\w-]+\.[\w][\w.-]*')

# Body markers consume an optional leading "and" so "...and say hello" /
# "...and body hello" don't leave a dangling "and" on the subject.
_BODY_MARKERS = (
    r'(?:\band\s+)?(?:saying|that says|which says|and say|and says|'
    r'with the message|with the body|with body|the body is|body is|body|'
    r'message body|telling (?:him|her|them) that|telling (?:him|her|them)|'
    r'tell (?:him|her|them) that|tell (?:him|her|them))'
)
_SUBJECT_MARKERS = (
    r'(?:with the subject|with subject|subject line|subject|'
    r'titled|title|regarding|about|re)'
)

# Phrases that signal "compose a NEW email" (as opposed to read/reply/inbox).
_COMPOSE_PHRASES = (
    "send an email", "send a email", "send an e-mail", "send a e-mail",
    "send email", "compose", "write an email", "write a email",
    "write an e-mail", "shoot an email", "shoot an e-mail", "send a note",
    "draft an email", "draft a email", "email to", "send him an email",
    "send her an email", "send them an email", "fire off an email",
)


def _parse_compose_email(command: str) -> dict | None:
    """Parse a compose-and-send utterance into {to, subject, body}.

    Returns:
      - {"to","subject","body"} when fully parsed,
      - {"ask": "recipient"} when no email address could be found (we never
        send to an unresolved name — the address must be explicit),
      - {"ask": "body", ...} when the recipient is known but no body was given.
    Only ever returns a recipient that is a real, explicit email address.
    """
    m = _EMAIL_RE.search(command)
    if not m:
        return {"ask": "recipient"}
    to = m.group(0).strip(' .,"\'')
    # Remove the address so it can't bleed into subject/body extraction.
    rest = (command[:m.start()] + " " + command[m.end():]).strip()

    # Body = everything after the first body marker.
    body = None
    bm = _compose_re.search(_BODY_MARKERS + r'\s+(.+)$', rest, _compose_re.I)
    if bm:
        body = bm.group(1).strip(' .,"\'')
        rest = rest[:bm.start()].strip()

    # Subject = text after a subject marker in what's left (pre-body) text.
    subject = None
    sm = _compose_re.search(_SUBJECT_MARKERS + r'\s+(.+)$', rest, _compose_re.I)
    if sm:
        subject = sm.group(1).strip(' .,"\'')
        # Trim a trailing "and" left when the body clause followed the subject.
        subject = _compose_re.sub(r'\s+and$', '', subject, flags=_compose_re.I).strip()

    if not body:
        return {"ask": "body", "to": to, "subject": subject}
    if not subject:
        subject = "(no subject)"
    return {"to": to, "subject": subject, "body": body}


def route_gmail_calendar_command(command: str, gmail: JarvisGmail,
                                  calendar: JarvisCalendar,
                                  assistant=None, turn=None) -> str | None:
    """Route a Gmail/Calendar utterance.

    `assistant` is the VoiceAssistant instance (passed from both web/server.py and
    voice/voice_assistant.py). Gmail reply staging is routed through its unified
    `_pending_message` dispatch-by-kind gate (kind="gmail_reply") so the send is
    confirmed by the same disciplined exact-phrase + TTL logic that iMessage uses.
    There is deliberately NO send branch in this function any more — the old
    `_pending_reply` substring-match auto-send was the security hole this replaces.
    """
    print(f'[DBG CAL] route_gmail_calendar_command() called: "{command}"')
    print(f'[DBG CAL] calendar instance: {bool(calendar)}')
    lower = command.lower()

    # FIDES turn boundary (Phase 2). Threaded into the Gmail reads below; a
    # flagged/neutralized read marks the turn untrusted, which the
    # gmail_send/gmail_reply staging then checks via fides_check. The exact-phrase
    # confirm + TTL of the approval_store gate are unchanged — FIDES only adds a
    # precondition/record on top.
    #
    # Phase 3: prefer a turn threaded in by the CALLER. Both surfaces (the /ws
    # loop and the voice utterance path) now own the turn boundary, and one
    # utterance can touch Gmail more than once — creating a fresh turn here would
    # discard taint from an earlier read in the same utterance. Fall back to a
    # locally-created turn so every other caller (tests, the __main__ self-test,
    # any path not yet threaded) behaves exactly as before.
    if turn is None:
        turn = TurnTaint() if TurnTaint is not None else None

    # ── Compose-and-send a NEW email (runs first so "send an email…" wins) ──
    # Staged through the SAME unified _pending_message gate as gmail_reply
    # (kind="gmail_send"): the actual send happens only after an exact-phrase
    # confirmation routed by _pending_message_check → _confirm_pending_send,
    # under the shared 120s/4-turn TTL. There is no auto-send path here.
    _is_reply = any(w in lower for w in ["reply", "respond", "write back", "forward"])
    _has_addr = bool(_EMAIL_RE.search(command))
    _compose_intent = not _is_reply and (
        any(p in lower for p in _COMPOSE_PHRASES)
        or (_has_addr and any(v in lower for v in
                              ("send", "email", "e-mail", "compose", "write", "shoot")))
    )
    if _compose_intent:
        parsed = _parse_compose_email(command)
        if parsed.get("ask") == "recipient":
            return ("Who should I send it to? Say the full email address "
                    "(I can only send to an explicit address).")
        if parsed.get("ask") == "body":
            return f"What should the email to {parsed['to']} say?"
        to, subject, body = parsed["to"], parsed["subject"], parsed["body"]
        if assistant is not None and hasattr(assistant, "_stage_pending_message"):
            # FIDES precondition (Phase 2). Compose reads no inbound email, so the
            # turn is normally untainted and this is allowed; wired for symmetry
            # with gmail_reply and to cover a future case where composed content
            # could originate from a tainted read.
            gate = fides_check("gmail_send", turn, approved=False)
            # Idempotency key (Phase 3): stamped now, persisted with the staged
            # payload in approval_store, and passed to send_email at confirm time
            # so a crash-retry of THIS confirmed send can't double-send.
            payload = {"kind": "gmail_send", "to": to, "subject": subject,
                       "body": body, "request_id": uuid.uuid4().hex}
            warn = _fides_stamp(payload, gate)
            assistant._stage_pending_message(payload)
            return (
                f'Ready to email {to} — subject "{subject}". '
                f'Say "send it" to send, or "cancel" to discard.{warn}\n\n'
                f'Body:\n{body}'
            )
        # No assistant/gate available (e.g. the __main__ self-test): show the
        # draft but do NOT auto-send — there is no confirmation path without it.
        return (
            f'Composed an email to {to} — subject "{subject}", but the send gate '
            f'is unavailable in this context, so I have not sent it.\n\n'
            f'Body:\n{body}'
        )

    # ── Calendar event CREATION (must run before read branches) ──────────
    # Trigger (Part 4 — loosened): a create verb PLUS either an explicit
    # calendar noun (event/meeting/appointment/calendar) OR a concrete time/day
    # anchor ("schedule lunch with Bob at noon"). Reminders, workflow/job
    # scheduling, and questions are excluded so unrelated "schedule…"/"add…"
    # phrasings don't get swept into a calendar create.
    import re as _re
    _create_verbs = ("create ", "schedule ", "add ", "book ", "set up ",
                     "new event", "put ", "pencil in", "pencil me in")
    _has_verb = any(v in lower for v in _create_verbs)
    _has_noun = any(n in lower for n in ("event", "meeting", "appointment", "calendar"))
    _is_reminder = ("remind" in lower or "reminder" in lower
                    or _re.search(r'\bremind me\b', lower))
    _is_workflow = any(w in lower for w in (
        "workflow", "cron", "automation", " job", "pipeline", "deploy",
        "backup", "script", "task to run", "run a task"))
    _is_question = ("what" in lower or "do i have" in lower or "am i" in lower
                    or "when is" in lower or "when's" in lower)
    # Probe the time/day anchors up front (also reused for the actual schedule).
    _day, _day_clarify = _resolve_event_date(lower, datetime.now().date())
    _hour, _minute, _ampm_note, _had_time = _resolve_event_time(lower)
    _has_anchor = _had_time or _day is not None or _day_clarify is not None
    if (_has_verb and not _is_reminder and not _is_workflow and not _is_question
            and (_has_noun or _has_anchor)):
        # If a date word was present but couldn't be resolved, ASK — never
        # silently fall back to today (the core behavioural fix).
        if _day is None and _day_clarify is not None:
            return _day_clarify

        # Title: prefer "called/named/titled X", else text after the verb.
        title = None
        m = _re.search(r'(?:called|named|titled)\s+(.+?)(?:\s+(?:tomorrow|today|tonight|on|at|for|this|next|from|in)\b|$)', command, _re.I)
        if m:
            title = m.group(1).strip()
        else:
            m = _re.search(r'(?:add|schedule|create|book|put|pencil in|pencil me in)\s+(?:an?\s+)?(?:event\s+|meeting\s+)?(.+?)(?:\s+(?:to|on|in)\s+(?:my\s+|the\s+)?calendar|\s+(?:tomorrow|today|tonight|at|on|for|this|next)\b|$)', command, _re.I)
            if m:
                title = m.group(1).strip()
        title = (title or "New event").strip(" .,")
        title = _re.sub(r'^(?:an?\s+|event\s+|meeting\s+)', '', title, flags=_re.I).strip() or "New event"

        base = _day or datetime.now().date()      # no date word → today
        start_dt = datetime(base.year, base.month, base.day, _hour, _minute)
        end_dt = start_dt + timedelta(hours=1)
        start = start_dt.strftime("%Y-%m-%dT%H:%M:%S")
        end = end_dt.strftime("%Y-%m-%dT%H:%M:%S")

        # Build an explicit confirmation that states the resolved day/time and
        # surfaces any assumption that had to be made.
        notes = []
        if _day is None:
            notes.append("assumed today")
        if _ampm_note:
            notes.append(f"assumed {_ampm_note}")
        if not _had_time:
            notes.append("assumed 9 AM — say a time to change it")
        note_str = f" ({'; '.join(notes)})" if notes else ""
        success_msg = (f"Added '{title}' for {_fmt_day(base)} at "
                       f"{_fmt_time(start_dt)}{note_str}.")

        # ── Part 3: conflict / double-book detection ──
        conflicts = calendar.find_conflicts(start, end)
        if conflicts:
            clash = "; ".join(f"{c['summary']} at {c['time']}" for c in conflicts)
            payload = {"kind": "calendar_create", "title": title,
                       "start": start, "end": end, "description": "",
                       "success_msg": success_msg}
            if assistant is not None and hasattr(assistant, "_stage_pending_action"):
                if assistant._stage_pending_action(payload):
                    return (f"Heads up — you already have {clash} then. Want me to "
                            f"book '{title}' at {_fmt_time(start_dt)} anyway? "
                            f"Say \"go ahead\" to double-book, or \"cancel\".")
                return ("You've got another event confirmation pending — sort that "
                        "out first, then ask me again.")
            # No gate available (self-test / no assistant): warn but don't auto-book.
            return (f"That clashes with {clash}. I didn't book it — the confirm "
                    f"path isn't available here.")

        # No conflict — create directly (explicit user command, no round-trip).
        result = calendar.create_event(title, start, end, confirm=False)
        print(f'[DBG CAL] create_event result: "{str(result)[:100]}"')
        if isinstance(result, str) and result.startswith("Failed"):
            return result
        return success_msg

    # ── Prioritized inbox triage (read-only) ────────────────────────────
    # "anything important in my email", "what's in my inbox", "check my email",
    # "triage my inbox" → ranked summary of threads that look like they need
    # attention. Runs before the generic read/inbox branches so the priority
    # phrasing wins. Read-only; no approval gate (mirrors calendar reads).
    if (any(w in lower for w in ["email", "inbox", "mail", "emails"])
            and any(p in lower for p in [
                "important", "priorit", "needs attention", "need attention",
                "need my attention", "anything important", "what needs",
                "triage", "urgent", "what's in my inbox", "whats in my inbox",
                "check my email", "check email", "anything in my email",
                "anything in email", "what's in my email", "whats in my email",
            ])):
        from tools.gmail import summarize_priority_inbox
        return summarize_priority_inbox(turn=turn)

    # ── Gmail archive / mark read-unread (reversible writes, gmail.modify) ──
    # Single-thread actions execute immediately — reversible and low-risk, so
    # NO approval gate. Bulk "clean up my inbox" uses handle_modify_command's own
    # lightweight two-step confirm (_pending_bulk), NOT the voice assistant's
    # _pending_message dispatch table. _pending_bulk_active() lets a bare
    # "go ahead" reach the handler when a bulk archive is staged.
    from tools.gmail import handle_modify_command, _pending_bulk_active
    if (_pending_bulk_active()
            or (any(w in lower for w in ["archive", "mark", "clean up", "clean out"])
                and any(w in lower for w in [
                    "email", "emails", "mail", "inbox", "newsletter", "newsletters",
                    "read", "unread", "that", "this", "it", "promo", "promotional",
                    "them", "those", "junk", "marketing",
                ]))):
        r = handle_modify_command(command, assistant=assistant)
        if r is not None:
            return r

    # Read specific email by sender
    if any(w in lower for w in ["read", "open", "show", "what does", "what did"]):
        if any(w in lower for w in ["email", "message", "mail"]):
            # Check if they want a specific email or general inbox
            if any(w in lower for w in ["latest", "recent", "new", "inbox", "emails", "all", "my"]) and not any(w in lower for w in ["from", "claude", "github", "rbc", "anthropic", "uber"]):
                return gmail.summarize_inbox(turn=turn)
            emails = gmail.get_unread_emails(max_results=10, turn=turn)
            for email in emails:
                sender = email["from"].lower()
                subject = email["subject"].lower()
                # Check if sender name is mentioned
                for word in lower.split():
                    if len(word) > 3 and (word in sender or word in subject):
                        # body is already firewalled at _parse_email; subject is
                        # kept raw on the dict for the send path, so firewall it
                        # here before it enters the model-facing response.
                        return (
                            f"Email from {email['from']}\n"
                            f"Subject: {_firewall_inbound(email['subject'], turn=turn)}\n"
                            f"Date: {email['date']}\n\n"
                            f"{email['body']}"
                        )
            return "Couldn't find that specific email. Try saying the sender's name more clearly."

    # Draft (do NOT send): "draft a reply to X" / "save a draft reply".
    # Placed BEFORE the reply branch because "draft a reply…" also contains
    # "reply". Confirming stages kind="gmail_draft", whose confirm handler calls
    # users().drafts().create — a real, visible Gmail draft, NOT a send.
    if "draft" in lower and any(w in lower for w in [
        "email", "message", "mail", "reply", "respond",
        "that", "it", "them", "him", "her",
    ]):
        # Reading the inbound email taints this turn if it trips the firewall,
        # which the gmail_draft staging then records via fides_check.
        emails = gmail.get_unread_emails(max_results=10, turn=turn)
        if not emails:
            return "No unread emails to draft a reply to."

        target = emails[0]  # default: most recent
        for email in emails:
            sender_lower = email["from"].lower()
            subject_lower = email["subject"].lower()
            for word in lower.split():
                if (len(word) > 3 and word not in ("draft", "reply", "respond")
                        and (word in sender_lower or word in subject_lower)):
                    target = email
                    break

        reply_body = gmail.generate_smart_reply(target, turn=turn)
        if reply_body.startswith("Could not generate"):
            return reply_body

        sender_name = target["from"].split("<")[0].strip()

        # Stage through the same unified gate as the send kinds. On confirm, the
        # gmail_draft handler creates a real server-side draft (no send). FIDES
        # (Phase 2): stamp the payload + warn if the read tainted the turn.
        if assistant is not None and hasattr(assistant, "_stage_pending_message"):
            gate = fides_check("gmail_draft", turn, approved=False)
            payload = {"kind": "gmail_draft", "email": target, "body": reply_body}
            warn = _fides_stamp(payload, gate)
            assistant._stage_pending_message(payload)
            return (
                f'Drafted a reply to {sender_name} re: "{target["subject"]}". '
                f'Say "confirm" to save it to your Gmail drafts, or "cancel" to '
                f'discard.{warn}\n\nDraft:\n{reply_body}'
            )

        # No assistant/gate (e.g. the __main__ self-test): show the draft text but
        # do NOT create a server-side draft — there is no confirmation path.
        return (
            f'Drafted a reply to {sender_name} re: "{target["subject"]}", but the '
            f'draft-save gate is unavailable in this context, so nothing was saved.'
            f'\n\nDraft:\n{reply_body}'
        )

    # Smart reply: "reply to [sender]" / "reply to that email"
    if any(w in lower for w in ["reply", "respond", "write back"]):
        if any(w in lower for w in ["email", "message", "mail", "that", "it", "them", "him", "her"]):
            # Thread `turn`: reading the inbound email (below) taints this turn if
            # it trips the firewall, which the gmail_reply staging then checks.
            emails = gmail.get_unread_emails(max_results=10, turn=turn)
            if not emails:
                return "No unread emails to reply to."

            target = emails[0]  # default: most recent
            # Try to find a specific sender mentioned in the command
            for email in emails:
                sender_lower = email["from"].lower()
                subject_lower = email["subject"].lower()
                for word in lower.split():
                    if len(word) > 3 and (word in sender_lower or word in subject_lower):
                        target = email
                        break

            reply_body = gmail.generate_smart_reply(target, turn=turn)
            if reply_body.startswith("Could not generate"):
                return reply_body

            sender_name = target["from"].split("<")[0].strip()

            # Stage the reply through the unified pending-message gate. The actual
            # send happens only after an exact-phrase confirmation routed by
            # _pending_message_check → _confirm_pending_send (kind="gmail_reply").
            # FIDES (Phase 2): if reading/ drafting from this email tainted the
            # turn, stamp the payload + warn — the exact-phrase confirm itself is
            # unchanged (defense-in-depth on top of the always-present gate).
            if assistant is not None and hasattr(assistant, "_stage_pending_message"):
                gate = fides_check("gmail_reply", turn, approved=False)
                payload = {"kind": "gmail_reply", "email": target, "body": reply_body,
                           "request_id": uuid.uuid4().hex}
                warn = _fides_stamp(payload, gate)
                assistant._stage_pending_message(payload)
                return (
                    f'Drafted a reply to {sender_name} re: "{target["subject"]}". '
                    f'Say "send it" to send, or "cancel" to discard.{warn}\n\n'
                    f'Draft:\n{reply_body}'
                )

            # No assistant/gate available (e.g. the __main__ self-test): show the
            # draft but do NOT auto-send — there is no confirmation path without it.
            return (
                f'Drafted a reply to {sender_name} re: "{target["subject"]}", but the '
                f'send gate is unavailable in this context, so I have not sent it.\n\n'
                f'Draft:\n{reply_body}'
            )

    # Check inbox
    if any(w in lower for w in ["email", "inbox", "emails", "mail", "unread"]):
        if any(w in lower for w in ["check", "any", "show", "what", "summarize", "list"]):
            return gmail.summarize_inbox(turn=turn)

    # Calendar
    if any(w in lower for w in [
        "calendar", "schedule", "agenda", "event", "events",
        "meeting", "meetings", "busy", "free", "appointment",
    ]):
        print("[DBG CAL] fetching events...")
        if "today" in lower:
            result = calendar.get_todays_events()
        elif "tomorrow" in lower:
            # Tight 2-day window so today's leftovers + tomorrow are covered
            # without a full week of noise.
            result = calendar.get_upcoming_events(days=2)
        else:
            result = calendar.get_upcoming_events(days=7)
        print(f'[DBG CAL] result: "{str(result)[:100]}"')
        return result

    if "what do i have" in lower or "what's on" in lower:
        print("[DBG CAL] fetching events (what's-on branch)...")
        if "today" in lower:
            result = calendar.get_todays_events()
            print(f'[DBG CAL] result: "{str(result)[:100]}"')
            return result
        result = calendar.get_upcoming_events()
        print(f'[DBG CAL] result: "{str(result)[:100]}"')
        return result

    if ("briefing" in lower or "good morning" in lower) and "news" not in lower:
        email_summary = gmail.summarize_inbox(turn=turn)
        calendar_summary = calendar.get_todays_events()
        return f"MORNING BRIEFING\n\n📧 INBOX:\n{email_summary}\n\n📅 TODAY:\n{calendar_summary}"

    print("[DBG CAL] route_gmail_calendar_command() — no pattern matched, returning None")
    return None


if __name__ == "__main__":
    print("Testing Gmail + Calendar connection...")
    gmail = JarvisGmail()
    calendar = JarvisCalendar()

    print("\n--- INBOX ---")
    print(gmail.summarize_inbox())

    print("\n--- TODAY ---")
    print(calendar.get_todays_events())
