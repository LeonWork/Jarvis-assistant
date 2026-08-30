"""
JARVIS iMESSAGE INTEGRATION
Read, draft, send, and schedule iMessages via AppleScript + chat.db.

Permissions required:
  Read messages : Full Disk Access  (System Settings → Privacy → Full Disk Access)
  Send messages : Automation        (System Settings → Privacy → Automation → Messages)
"""

import difflib
import re
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
import sys

from dotenv import load_dotenv
load_dotenv(Path(__file__).parent.parent / ".env")

sys.path.append(str(Path(__file__).parent.parent))
from memory.memory import get_connection, log_task

CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"


def _extract_blob_text(blob: bytes | None) -> str | None:
    """Extract plain text from a streamtyped NSMutableAttributedString blob.

    Newer macOS stores message text in attributedBody (old-style NSCoder
    'streamtyped' archive) when the text column is NULL.
    Scans for length-prefixed UTF-8 strings and skips NSCoder metadata.
    """
    if not blob:
        return None
    _SKIP = ('NS', 'streamtyped', '$', '__kIM', 'IMTranscript')
    # U+FFFD = replacement char (bad decode), U+FFFC = object replacement char (attachment)
    _BAD = {'�', '￼'}
    for i in range(len(blob) - 1):
        n = blob[i]
        if n < 3 or i + 1 + n > len(blob):
            continue
        candidate = blob[i + 1: i + 1 + n]
        try:
            text = candidate.decode('utf-8')
        except (UnicodeDecodeError, ValueError):
            continue
        if not text.strip():
            continue
        if any(text.startswith(p) for p in _SKIP):
            continue
        if any(c in _BAD for c in text):
            continue
        if all(c >= '\x20' or c in '\n\r\t' for c in text):
            return text
    return None


# Set by voice_assistant.__init__ so the scheduler can speak notifications.
_notify_hook = None


def set_notify_hook(fn):
    global _notify_hook
    _notify_hook = fn


def _notify(text: str):
    if _notify_hook:
        try:
            _notify_hook(text)
        except Exception as e:
            print(f"[DBG iMSG] Notify hook error: {e}")


# ── Scheduled messages table ─────────────────────────────────

def _init_scheduled_table():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scheduled_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            contact TEXT NOT NULL,
            message TEXT NOT NULL,
            send_at TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT (datetime('now')),
            sent_at TEXT
        )
    """)
    # Migrations: add platform and recipient_id columns if they don't exist yet
    for alter_sql in [
        "ALTER TABLE scheduled_messages ADD COLUMN platform TEXT DEFAULT 'imessage'",
        "ALTER TABLE scheduled_messages ADD COLUMN recipient_id TEXT",
    ]:
        try:
            conn.execute(alter_sql)
        except Exception:
            pass  # column already exists

    conn.execute("""
        CREATE TABLE IF NOT EXISTS contacts_cache (
            name TEXT PRIMARY KEY,
            phone TEXT,
            cached_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.commit()
    conn.close()


_init_scheduled_table()


# ── Contact resolution ───────────────────────────────────────

def _resolve_contact_phone(name: str) -> str | None:
    """Look up phone number or email for a contact name via Contacts app.
    Results are cached in jarvis.db for 7 days to avoid repeated popups."""
    # Check DB cache first
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT phone, cached_at FROM contacts_cache WHERE name = ? COLLATE NOCASE",
            (name,),
        ).fetchone()
        conn.close()
        if row:
            cached_at = datetime.fromisoformat(row["cached_at"])
            if datetime.now() - cached_at < timedelta(days=7):
                cached_phone = row["phone"] if row["phone"] else None
                print(f"[DBG iMSG] Cache hit for '{name}' → {cached_phone!r}")
                return cached_phone
    except Exception as e:
        print(f"[DBG iMSG] Cache read failed: {e}")

    safe_name = name.replace('"', '\\"')
    script = f'''
tell application "Contacts"
    set thePeople to (every person whose name contains "{safe_name}")
    if thePeople is {{}} then return ""
    set thePerson to item 1 of thePeople
    set thePhones to phones of thePerson
    if thePhones is not {{}} then
        repeat with thePhone in thePhones
            set theLabel to label of thePhone
            if theLabel is "mobile" or theLabel is "iPhone" then
                return value of thePhone
            end if
        end repeat
        return value of item 1 of thePhones
    end if
    set theEmails to emails of thePerson
    if theEmails is not {{}} then
        return value of item 1 of theEmails
    end if
    return ""
end tell
'''
    phone: str | None = None
    lookup_ran = False  # True only if AppleScript executed cleanly (rc == 0)
    try:
        result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            lookup_ran = True
            val = result.stdout.strip()
            if val:
                phone = val
        else:
            # e.g. -600 "Application isn't running" (Contacts not launched) or a
            # -1743 Automation-permission error. Surface it and — critically — do
            # NOT cache: a transient failure must never poison the cache with an
            # empty result for 7 days, which is what made lookups "permanently"
            # fail after one bad run.
            print(f"[DBG iMSG] Contacts lookup error (rc={result.returncode}) "
                  f"for {name!r}: {result.stderr.strip()!r}")
    except Exception as e:
        print(f"[DBG iMSG] Contacts lookup failed: {e}")

    # Cache only a result from a lookup that actually ran. An empty string from a
    # successful run is a legitimate "no such contact" and worth caching; an
    # errored run is not.
    if lookup_ran:
        try:
            conn = get_connection()
            conn.execute(
                "INSERT OR REPLACE INTO contacts_cache (name, phone, cached_at) "
                "VALUES (?, ?, datetime('now'))",
                (name, phone or ""),
            )
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[DBG iMSG] Cache write failed: {e}")

    return phone


def _looks_like_phone_or_email(contact: str) -> bool:
    return bool(re.match(r'^[\+\d\(\)\-\s]+$', contact)) or '@' in contact


def _normalize_phone(phone: str) -> str:
    """Strip formatting from phone numbers, keeping leading +."""
    if phone.startswith('+'):
        return '+' + re.sub(r'[^\d]', '', phone[1:])
    return re.sub(r'[^\d]', '', phone)


# ── Fuzzy contact matching ───────────────────────────────────

# Simple time-based cache so we don't enumerate Contacts on every call.
_contacts_cache: list[str] = []
_contacts_cache_time: float = 0.0


def _norm(s: str) -> str:
    """Lowercase and strip separators for fuzzy comparison."""
    return re.sub(r'[\s._\-]', '', s.lower())


def _get_all_contact_names() -> list[str]:
    """Fetch every contact's display name from the macOS Contacts app (5-min cache)."""
    global _contacts_cache, _contacts_cache_time
    if _contacts_cache and time.time() - _contacts_cache_time < 300:
        return _contacts_cache
    script = '''
tell application "Contacts"
    set nameList to {}
    repeat with p in every person
        set pName to (name of p)
        if pName is not "" then set end of nameList to pName
    end repeat
    set AppleScript's text item delimiters to "\\n"
    set nameStr to nameList as text
    set AppleScript's text item delimiters to ""
    return nameStr
end tell
'''
    try:
        result = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=20
        )
        if result.returncode == 0 and result.stdout.strip():
            _contacts_cache = [n.strip() for n in result.stdout.strip().split("\n") if n.strip()]
            _contacts_cache_time = time.time()
            print(f"[DBG iMSG] Contacts cache refreshed — {len(_contacts_cache)} names")
        else:
            if result.returncode != 0:
                print(f"[DBG iMSG] Contacts AppleScript error: {result.stderr.strip()}")
            # Back off 30 s on failure so we don't hammer AppleScript every call
            _contacts_cache_time = time.time() - 270
    except Exception as e:
        print(f"[DBG iMSG] _get_all_contact_names failed: {e}")
        _contacts_cache_time = time.time() - 270  # retry in 30 s
    return _contacts_cache


def _cached_contact_names() -> list[str]:
    """Fallback contact-name pool from the DB cache (valid phones only).
    Used when the Contacts app is unavailable (e.g. not running) so fuzzy
    matching and 'did you mean?' suggestions still work."""
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT DISTINCT name FROM contacts_cache "
            "WHERE phone IS NOT NULL AND phone != ''"
        ).fetchall()
        conn.close()
        return [r["name"] for r in rows if r["name"]]
    except Exception:
        return []


def _build_candidates(names: list[str]) -> dict[str, str]:
    """
    Build a {normalized_key: original_name} mapping.
    Adds both full-name and first-name-only entries so "Rika" matches "Rika Johnson".
    """
    candidates: dict[str, str] = {}
    for n in names:
        candidates[_norm(n)] = n
        parts = n.split()
        if len(parts) > 1:
            fn = _norm(parts[0])
            if fn not in candidates:
                candidates[fn] = n
    return candidates


def _fuzzy_resolve_contact(name: str) -> tuple[str, str | None]:
    """
    Fuzzy-match a name against all Contacts.
    Returns (matched_display_name, phone_or_email) or (original_name, None).
    """
    all_names = _get_all_contact_names() or _cached_contact_names()
    if not all_names:
        return name, None

    candidates = _build_candidates(all_names)

    # Try full input first, then first word only ("Rika Johnson" → "Rika")
    queries = [_norm(name)]
    if ' ' in name.strip():
        queries.append(_norm(name.strip().split()[0]))

    for query in queries:
        matches = difflib.get_close_matches(query, list(candidates.keys()), n=1, cutoff=0.6)
        if matches:
            matched_name = candidates[matches[0]]
            if _norm(matched_name) != _norm(name):
                print(f'[DBG iMSG] Fuzzy match: "{name}" → "{matched_name}"')
            phone = _resolve_contact_phone(matched_name)
            return matched_name, phone

    return name, None


def get_contact_suggestion(name: str) -> str | None:
    """
    Return the closest contact name for 'Did you mean?' UX.
    Uses a lower cutoff (0.4) than fuzzy resolution so we surface suggestions
    even for fairly different names.
    """
    all_names = _get_all_contact_names() or _cached_contact_names()
    if not all_names:
        return None
    candidates = _build_candidates(all_names)
    queries = [_norm(name)]
    if ' ' in name.strip():
        queries.append(_norm(name.strip().split()[0]))
    for query in queries:
        matches = difflib.get_close_matches(query, list(candidates.keys()), n=1, cutoff=0.4)
        if matches:
            return candidates[matches[0]]
    return None


# ── 1.05  Background reply watcher ───────────────────────────

# contact name → {"stop": threading.Event, "thread": threading.Thread}
_active_watchers: dict[str, dict] = {}

_REPLY_WATCH_QUERY = """
    SELECT m.text,
           datetime(m.date / 1000000000 + 978307200, 'unixepoch', 'localtime') AS ts
    FROM message m
    JOIN chat_message_join cmj ON m.rowid = cmj.message_id
    JOIN chat_handle_join chj ON cmj.chat_id = chj.chat_id
    JOIN handle h ON chj.handle_id = h.rowid
    WHERE h.id LIKE ?
      AND m.is_from_me = 0
      AND m.date > ?
    ORDER BY m.date DESC
    LIMIT 1
"""


def stop_reply_watcher(contact: str | None = None) -> bool:
    """Cancel a running reply watcher (a specific contact, or all). Returns True
    if at least one watcher was stopped."""
    targets = [contact] if contact else list(_active_watchers.keys())
    stopped = False
    for c in targets:
        w = _active_watchers.pop(c, None)
        if w:
            w["stop"].set()
            stopped = True
            print(f"[DBG iMSG] reply_watcher cancelled for {c!r}")
    return stopped


def start_reply_watcher(contact: str, notify_fn, timeout_minutes: int = 60):
    """Poll chat.db every 15s for a new incoming message from `contact` (newer
    than now). On the first new message, call notify_fn(text, contact) and stop.
    After `timeout_minutes` with no reply, call notify_fn(None, contact) and stop.
    Runs in a daemon thread; cancel via stop_reply_watcher(). Returns the stop
    Event, or None if the contact's number couldn't be resolved."""
    phone = _resolve_contact_phone(contact)
    if not phone:
        _matched, phone = _fuzzy_resolve_contact(contact)
    if not phone:
        print(f"[DBG iMSG] reply_watcher: could not resolve a number for {contact!r}")
        return None
    resolved = _normalize_phone(phone)
    like = f"%{resolved}%"
    start_apple = int((time.time() - 978307200) * 1e9)  # Apple epoch (ns since 2001)

    stop_reply_watcher(contact)  # only one watcher per contact
    stop_event = threading.Event()

    def _loop():
        deadline = time.time() + timeout_minutes * 60
        print(f"[DBG iMSG] reply_watcher started: watching for {contact!r} ({resolved})")
        while not stop_event.is_set():
            try:
                conn = sqlite3.connect(str(CHAT_DB))
                conn.row_factory = sqlite3.Row
                row = conn.execute(_REPLY_WATCH_QUERY, (like, start_apple)).fetchone()
                conn.close()
                if row and (row["text"] or "").strip():
                    print(f"[DBG iMSG] reply_watcher: new message from {contact!r}")
                    _active_watchers.pop(contact, None)
                    try:
                        notify_fn(row["text"].strip(), contact)
                    except Exception as e:
                        print(f"[DBG iMSG] reply_watcher notify failed: {e}")
                    return
            except Exception as e:
                print(f"[DBG iMSG] reply_watcher poll error: {e}")
            if time.time() > deadline:
                print(f"[DBG iMSG] reply_watcher timed out for {contact!r}")
                _active_watchers.pop(contact, None)
                try:
                    notify_fn(None, contact)
                except Exception:
                    pass
                return
            stop_event.wait(15)
        _active_watchers.pop(contact, None)

    t = threading.Thread(target=_loop, daemon=True, name=f"reply_watcher_{contact}")
    _active_watchers[contact] = {"stop": stop_event, "thread": t}
    t.start()
    return stop_event


# ── 1.1  Read messages ───────────────────────────────────────

def get_messages(contact: str, count: int = 5) -> list[dict]:
    """
    Read the last {count} messages from a contact.
    Returns list of {sender, text, timestamp, is_from_me}, oldest first.
    Falls back to full-disk-access error message if chat.db is unreadable.
    """
    resolved = contact
    if not _looks_like_phone_or_email(contact):
        # Step 1: exact Contacts lookup
        phone = _resolve_contact_phone(contact)
        if phone:
            resolved = _normalize_phone(phone)
            print(f"[DBG iMSG] Resolved '{contact}' → '{resolved}'")
        else:
            # Step 2: fuzzy Contacts lookup
            matched_name, phone = _fuzzy_resolve_contact(contact)
            if phone:
                resolved = _normalize_phone(phone)
                print(f"[DBG iMSG] Resolved '{contact}' → '{matched_name}' → '{resolved}'")
            else:
                # Use matched name unconditionally — same name is fine (iCloud email LIKE),
                # different name is a fuzzy correction.
                resolved = matched_name
                if matched_name.lower() != contact.lower():
                    print(f"[DBG iMSG] Using fuzzy match: '{contact}' → '{matched_name}'")

    try:
        conn = sqlite3.connect(str(CHAT_DB))
        conn.row_factory = sqlite3.Row

        # Prefer a 1:1 DM (chat with exactly 1 handle), fall back to any chat.
        # Among qualifying chats, pick the most recently active one.
        chat_row = conn.execute("""
            SELECT chj.chat_id
            FROM chat_handle_join chj
            JOIN handle h ON chj.handle_id = h.rowid
            WHERE h.id LIKE ?
              AND chj.chat_id IN (
                  SELECT chat_id FROM chat_handle_join
                  GROUP BY chat_id HAVING COUNT(*) = 1
              )
            ORDER BY (
                SELECT MAX(m.date)
                FROM message m
                JOIN chat_message_join cmj ON m.rowid = cmj.message_id
                WHERE cmj.chat_id = chj.chat_id
            ) DESC
            LIMIT 1
        """, (f'%{resolved}%',)).fetchone()

        if not chat_row:
            # Fall back: any chat containing this contact, most recently active
            chat_row = conn.execute("""
                SELECT chj.chat_id
                FROM chat_handle_join chj
                JOIN handle h ON chj.handle_id = h.rowid
                WHERE h.id LIKE ?
                ORDER BY (
                    SELECT MAX(m.date)
                    FROM message m
                    JOIN chat_message_join cmj ON m.rowid = cmj.message_id
                    WHERE cmj.chat_id = chj.chat_id
                ) DESC
                LIMIT 1
            """, (f'%{resolved}%',)).fetchone()

        if not chat_row:
            conn.close()
            print(f"[DBG iMSG] No chat found for '{resolved}'")
            return []

        chat_id = chat_row['chat_id']
        print(f"[DBG iMSG] Using chat_id={chat_id} for '{resolved}'")

        # Fetch a generous window to account for media/reaction messages that
        # will be filtered out in Python.  Reactions (tapbacks, game invites)
        # are excluded in SQL so they don't waste buffer slots.
        rows = conn.execute("""
            SELECT
                m.text,
                m.attributedBody,
                m.is_from_me,
                datetime(m.date / 1000000000 + 978307200, 'unixepoch', 'localtime') AS timestamp,
                COALESCE(h.id, 'me') AS sender
            FROM message m
            JOIN chat_message_join cmj ON m.rowid = cmj.message_id
            LEFT JOIN handle h ON m.handle_id = h.rowid
            WHERE cmj.chat_id = ?
              AND m.associated_message_type = 0
              AND (m.text IS NOT NULL OR m.attributedBody IS NOT NULL)
            ORDER BY m.date DESC
            LIMIT ?
        """, (chat_id, max(count * 10, 50))).fetchall()

        conn.close()

        messages = []
        for r in rows:
            text = (r['text'] or '').strip() or (_extract_blob_text(r['attributedBody']) or '').strip()
            if not text:
                continue
            messages.append({
                'text': text,
                'is_from_me': r['is_from_me'],
                'timestamp': r['timestamp'],
                'sender': r['sender'],
            })

        messages = messages[:count]  # keep only the most recent `count`
        messages.reverse()           # chronological order, oldest first
        return messages

    except PermissionError:
        print(
            "[DBG iMSG] Full Disk Access required — go to System Settings → "
            "Privacy & Security → Full Disk Access → add Terminal and Python"
        )
        return []
    except Exception as e:
        print(f"[DBG iMSG] chat.db read error: {e}")
        return []


# ── 1.2  Send message ────────────────────────────────────────

def send_message(contact: str, message: str) -> str:
    """Send an iMessage to a contact via AppleScript."""
    print(f'[DBG iMSG] Sending to {contact}: "{message[:50]}"')

    resolved_phone: str | None = None
    fuzzy_name: str | None = None

    if not _looks_like_phone_or_email(contact):
        # Always attempt phone resolution — phone delivery is unambiguous and
        # bypasses the buddy-name lookup that can match stale/broken handles.
        phone = _resolve_contact_phone(contact)
        if phone:
            resolved_phone = _normalize_phone(phone)
        else:
            # Fuzzy Contacts lookup
            matched_name, phone = _fuzzy_resolve_contact(contact)
            if phone:
                resolved_phone = _normalize_phone(phone)
            if matched_name.lower() != contact.lower():
                fuzzy_name = matched_name

    def _esc(s: str) -> str:
        return s.replace('\\', '\\\\').replace('"', '\\"')

    msg_esc = _esc(message)

    # Phone number goes FIRST — unambiguous delivery. Only fall back to name-based
    # buddy lookup if no phone was resolved (avoids matching ghost/broken handles).
    identifiers: list[str] = []
    if resolved_phone:
        identifiers.append(resolved_phone)
    if not identifiers:
        # No phone found — try original name, then fuzzy-matched name
        identifiers.append(contact)
        if fuzzy_name and fuzzy_name not in identifiers:
            identifiers.append(fuzzy_name)

    def _run(script: str) -> subprocess.CompletedProcess:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=15)
        print(f"[DBG iMSG] AppleScript returncode: {r.returncode}")
        print(f"[DBG iMSG] AppleScript stdout: {r.stdout.strip()!r}")
        print(f"[DBG iMSG] AppleScript stderr: {r.stderr.strip()!r}")
        return r

    def _permission_error(stderr: str) -> bool:
        return "Automation" in stderr or "permission" in stderr.lower() or "-1743" in stderr

    last_err = ""
    for ident in identifiers:
        print(f"[DBG iMSG] Trying identifier: {ident!r}")

        # ── Strategy 1: send via existing chat thread (most reliable) ──────
        print(f"[DBG iMSG] Strategy 1: existing chat thread for {ident!r}")
        s1 = f'''
tell application "Messages"
    set targetChat to first chat whose id contains "{_esc(ident)}"
    send "{msg_esc}" to targetChat
end tell
'''
        r1 = _run(s1)
        if r1.returncode == 0:
            print(f"[DBG iMSG] Sent via existing chat thread: {ident!r}")
            log_task("imessage", f"Sent message to {contact}")
            return "Sent."
        last_err = r1.stderr.strip()
        if _permission_error(last_err):
            print("[DBG iMSG] Automation permission required — System Settings → Privacy & Security → Automation")
            return (
                "Permission denied. Enable Automation access: "
                "System Settings → Privacy & Security → Automation → allow Terminal to control Messages."
            )

        # ── Strategy 2: iMessage buddy lookup (new chat or known handle) ───
        print(f"[DBG iMSG] Strategy 2: iMessage buddy lookup for {ident!r}")
        s2 = f'''
tell application "Messages"
    set targetService to 1st service whose service type = iMessage
    set targetBuddy to buddy "{_esc(ident)}" of targetService
    send "{msg_esc}" to targetBuddy
end tell
'''
        r2 = _run(s2)
        if r2.returncode == 0:
            print(f"[DBG iMSG] Sent via iMessage buddy: {ident!r}")
            log_task("imessage", f"Sent message to {contact}")
            return "Sent."
        last_err = r2.stderr.strip()
        if _permission_error(last_err):
            print("[DBG iMSG] Automation permission required — System Settings → Privacy & Security → Automation")
            return (
                "Permission denied. Enable Automation access: "
                "System Settings → Privacy & Security → Automation → allow Terminal to control Messages."
            )

        # ── Strategy 3: SMS fallback ────────────────────────────────────────
        print(f"[DBG iMSG] Strategy 3: SMS fallback for {ident!r}")
        s3 = f'''
tell application "Messages"
    set smsService to first service whose service type = SMS
    if smsService is not missing value then
        set targetBuddy to buddy "{_esc(ident)}" of smsService
        send "{msg_esc}" to targetBuddy
    end if
end tell
'''
        r3 = _run(s3)
        if r3.returncode == 0:
            print(f"[DBG iMSG] Sent via SMS fallback: {ident!r}")
            log_task("imessage", f"Sent message (SMS) to {contact}")
            return "Sent."
        last_err = r3.stderr.strip()
        if _permission_error(last_err):
            print("[DBG iMSG] Automation permission required — System Settings → Privacy & Security → Automation")
            return (
                "Permission denied. Enable Automation access: "
                "System Settings → Privacy & Security → Automation → allow Terminal to control Messages."
            )

    return f"Failed to send to {contact}: {last_err}"


# ── 1.3  Draft reply with Claude ─────────────────────────────

_DRAFT_DIRECTIVE_WORDS = (
    "apologize", "apology",
    "tell him", "tell her", "tell them",
    "explain", "ask if", "ask whether",
    "let him know", "let her know", "let them know",
    "remind", "confirm", "decline", "congratulate", "thank",
    # Directive nouns/verbs surfaced by _extract_message_content's canonical
    # instructions ("give them a compliment", "wish them a happy birthday", …).
    "compliment", "wish", "joke", "encourage",
    "good morning", "good night", "good luck", "get well",
    # Contextual auto-reply instruction (read thread → Claude drafts a reply).
    "reply naturally",
)


def _is_draft_directive(instruction: str) -> bool:
    lower = instruction.lower()
    return any(w in lower for w in _DRAFT_DIRECTIVE_WORDS)


def _clean_literal_message(text: str) -> str:
    text = text.strip()
    if text:
        text = text[0].upper() + text[1:]
    return text


def draft_reply(contact: str, thread: list[dict], instruction: str) -> str:
    """Return instruction verbatim (cleaned) or ask Claude when it's a directive."""
    if not _is_draft_directive(instruction):
        return _clean_literal_message(instruction)
    try:
        from core.api_client import call_model
        from config.config import MODEL_SIMPLE

        context_lines = [
            f"{'You' if m['is_from_me'] else contact}: {m['text']}"
            for m in thread[-5:]
            if m.get('text')
        ]
        context = "\n".join(context_lines) if context_lines else "(no prior messages)"

        system = (
            f"You are drafting an iMessage for Leon. He wants to: {instruction}\n"
            f"Recent thread context: {context}\n"
            "Write ONLY the message text he should send. Be brief and casual. "
            "Do not add commentary. Do not explain. Just the message."
        )
        messages = [{"role": "user", "content": "Draft the message."}]
        resp = call_model(messages=messages, system=system, model=MODEL_SIMPLE, max_tokens=100)
        text = next((b.text for b in resp.content if hasattr(b, 'text')), "").strip()
        return text if text else instruction
    except Exception as e:
        print(f"[DBG iMSG] Draft failed: {e}")
        return instruction


# ── 1.4  Scheduled message queue ────────────────────────────

def schedule_message(
    contact: str,
    message: str,
    send_at: datetime,
    recipient_id: str | None = None,
    platform: str = "imessage",
) -> str:
    conn = get_connection()
    conn.execute(
        "INSERT INTO scheduled_messages (contact, message, send_at, platform, recipient_id) VALUES (?, ?, ?, ?, ?)",
        (contact, message, send_at.isoformat(), platform, recipient_id),
    )
    conn.commit()
    conn.close()
    return f"Scheduled message to {contact} at {send_at.strftime('%I:%M %p')}."


def cancel_scheduled_message(message_id: int) -> str:
    conn = get_connection()
    result = conn.execute(
        "UPDATE scheduled_messages SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
        (message_id,),
    )
    conn.commit()
    conn.close()
    if result.rowcount > 0:
        return f"Scheduled message {message_id} cancelled."
    return f"No pending message found with ID {message_id}."


def get_pending_messages() -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM scheduled_messages WHERE status = 'pending'"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _mark_sent(message_id: int):
    conn = get_connection()
    conn.execute(
        "UPDATE scheduled_messages SET status = 'sent', sent_at = datetime('now') WHERE id = ?",
        (message_id,),
    )
    conn.commit()
    conn.close()


def _mark_failed(message_id: int):
    conn = get_connection()
    conn.execute(
        "UPDATE scheduled_messages SET status = 'failed' WHERE id = ?",
        (message_id,),
    )
    conn.commit()
    conn.close()


# ── 1.5  Scheduler daemon ────────────────────────────────────

def _scheduler_loop():
    print("[DBG iMSG] Scheduler started")
    while True:
        try:
            now = datetime.now()
            for msg in get_pending_messages():
                send_at = datetime.fromisoformat(msg['send_at'])
                if now >= send_at:
                    platform = msg.get('platform') or 'imessage'
                    print(f"[DBG iMSG] Firing scheduled message {msg['id']} to {msg['contact']} (platform: {platform})")

                    if platform == 'instagram':
                        from tools.instagram import send_dm
                        recipient_id = msg.get('recipient_id') or msg['contact']
                        result = send_dm(recipient_id, msg['message'])
                    else:
                        result = send_message(msg['contact'], msg['message'])

                    label = "Instagram DM" if platform == 'instagram' else "message"
                    if "Sent" in result:
                        _mark_sent(msg['id'])
                        _notify(f"Sent your {label} to {msg['contact']}.")
                        print(f"[DBG iMSG] Scheduled message {msg['id']} sent to {msg['contact']}")
                    else:
                        _mark_failed(msg['id'])
                        _notify(f"Failed to send scheduled {label} to {msg['contact']}.")
        except Exception as e:
            print(f"[DBG iMSG] Scheduler error: {e}")
        time.sleep(30)
