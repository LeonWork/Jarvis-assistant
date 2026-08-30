"""
JARVIS GMAIL — THREADS, PRIORITIZATION, + REVERSIBLE STATE CHANGES
Reads recent inbox threads and ranks the ones that look like they need
attention, and performs REVERSIBLE label/state changes: archive (remove from
inbox view) and mark read/unread. These use Gmail's `gmail.modify` scope, which
changes labels only — it CANNOT send or alter message content.

Still deliberately OUT of scope here: send, reply, and draft composition. Do
NOT add send/reply/draft functions to this file — those are a separate,
approval-gated feature. Archive/mark are gate-free because they're reversible
and low-risk (see handle_modify_command for the one exception: bulk archive
asks for a quick confirm).

OAuth is NOT set up here — it reuses tools.gmail_calendar._load_credentials,
which already handles auto-refresh for both Gmail and Calendar off the single
config/google_token.json. gmail.modify was added to that token's SCOPES in
Phase 7 sub-session 3, so re-authentication (python tools/auth_google.py) is
required once for the modify calls to work.
"""

import re
import sys
from pathlib import Path
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

sys.path.append(str(Path(__file__).parent.parent))

# Reuse the existing OAuth/refresh plumbing — single source of truth.
# _firewall_inbound is the shared Phase-1 injection-defense helper (routes
# untrusted inbound email text through the output firewall before it reaches
# model context); reused here so both Gmail modules use one implementation.
from tools.gmail_calendar import _load_credentials, GOOGLE_AVAILABLE, _firewall_inbound
from memory.memory import get_connection, log_task

try:
    from googleapiclient.discovery import build
except ImportError:
    build = None


def _gmail_service():
    """Build a read-only Gmail service from fresh (auto-refreshed) creds, or None."""
    if not GOOGLE_AVAILABLE or build is None:
        return None
    creds = _load_credentials()
    if not creds:
        return None
    return build("gmail", "v1", credentials=creds)


def _header(headers: list, name: str) -> str:
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _sender_name(from_header: str) -> str:
    """'Jane Doe <jane@x.com>' → 'Jane Doe'; bare address → the address."""
    name = from_header.split("<")[0].strip().strip('"')
    return name or from_header.strip()


def _parse_date(date_header: str):
    try:
        dt = parsedate_to_datetime(date_header)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


# ── Read-only fetch ──────────────────────────────────────────

def list_recent_threads(max_results: int = 15, query: str = "in:inbox") -> list:
    """List recent inbox threads (newest first), one summary dict per thread.

    Each dict: {thread_id, message_id, from, sender, subject, snippet, date,
    timestamp, unread, labels}. Read-only — only threads.list / threads.get
    (metadata format) are called. `query` is a Gmail search query; default is
    the inbox. `max_results` caps how many threads we pull.
    """
    service = _gmail_service()
    if not service:
        return []

    try:
        listing = service.users().threads().list(
            userId="me", q=query, maxResults=max_results
        ).execute()
    except Exception as e:
        print(f"[DBG GMAIL] threads.list failed: {e}")
        return []

    threads = []
    for t in listing.get("threads", []):
        tid = t.get("id")
        try:
            full = service.users().threads().get(
                userId="me", id=tid, format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            ).execute()
        except Exception as e:
            print(f"[DBG GMAIL] threads.get({tid}) failed: {e}")
            continue

        msgs = full.get("messages", [])
        if not msgs:
            continue
        latest = msgs[-1]  # most recent message in the thread
        headers = latest.get("payload", {}).get("headers", [])
        # A thread is "unread" if ANY message in it carries the UNREAD label.
        all_labels = set()
        for m in msgs:
            all_labels.update(m.get("labelIds", []))
        date_header = _header(headers, "Date")
        dt = _parse_date(date_header)
        from_header = _header(headers, "From")
        threads.append({
            "thread_id": tid,
            "message_id": latest.get("id"),
            "from": from_header,
            "sender": _sender_name(from_header),
            "subject": _header(headers, "Subject") or "(no subject)",
            "snippet": (latest.get("snippet") or full.get("snippet") or "").strip(),
            "date": date_header,
            "timestamp": dt,
            "unread": "UNREAD" in all_labels,
            "labels": sorted(all_labels),
            "msg_count": len(msgs),
        })
    return threads


def get_thread(thread_id: str, turn=None) -> dict | None:
    """Fetch full content of one thread (read-only): subject, participants,
    and each message's sender/snippet/body/timestamp/unread state. Used when
    the user drills into a specific thread. ``turn`` (TurnTaint, Phase 2) is
    forwarded to the body firewall so a flagged message taints the turn."""
    service = _gmail_service()
    if not service:
        return None
    try:
        full = service.users().threads().get(
            userId="me", id=thread_id, format="full"
        ).execute()
    except Exception as e:
        print(f"[DBG GMAIL] get_thread({thread_id}) failed: {e}")
        return None

    import base64
    messages = []
    for m in full.get("messages", []):
        payload = m.get("payload", {})
        headers = payload.get("headers", [])
        body = ""
        parts = payload.get("parts", [])
        if parts:
            for part in parts:
                if part.get("mimeType") == "text/plain":
                    data = part.get("body", {}).get("data", "")
                    if data:
                        body = base64.urlsafe_b64decode(data).decode("utf-8", "replace")
                        break
        else:
            data = payload.get("body", {}).get("data", "")
            if data:
                body = base64.urlsafe_b64decode(data).decode("utf-8", "replace")

        messages.append({
            "id": m.get("id"),
            "from": _header(headers, "From"),
            "sender": _sender_name(_header(headers, "From")),
            "subject": _header(headers, "Subject"),
            "date": _header(headers, "Date"),
            "timestamp": _parse_date(_header(headers, "Date")),
            "snippet": (m.get("snippet") or "").strip(),
            # Untrusted inbound content → firewall before it can reach the model.
            "body": _firewall_inbound(body[:3000], turn=turn),
            "unread": "UNREAD" in m.get("labelIds", []),
        })
    # Drilling into a thread makes it the active referent for "archive that" /
    # "mark it unread" (see _active_email_thread / _resolve_thread).
    if messages:
        _set_active_thread(thread_id, messages[-1].get("sender", ""),
                           messages[-1].get("subject", ""))
    return {"thread_id": thread_id, "messages": messages}


# ── Prioritization (FIRST PASS — intentionally simple) ───────
#
# This is a deliberately crude heuristic, not a model. It scores each thread on
# a handful of obvious signals and flags the high scorers as "needs attention".
# It's meant to be improved later — in particular, the "known sender" signal
# currently borrows names from the existing contact_rules table as a stand-in
# for real VIP/relationship data. When the roadmap's Contacts + relationship
# management feature (#10) lands, replace _known_senders() with that richer
# signal (per-contact importance, frequency, recency of real interaction).

_URGENCY_KEYWORDS = (
    "urgent", "asap", "as soon as possible", "deadline", "due", "today",
    "tomorrow", "action required", "action needed", "reminder", "overdue",
    "final notice", "payment", "invoice", "past due", "expires", "important",
    "please respond", "follow up", "following up", "waiting on", "time sensitive",
)

# Bulk/automated senders that should be DOWN-weighted — newsletters, no-reply,
# notifications. First-pass list; extend as needed.
_NOISE_MARKERS = (
    "no-reply", "noreply", "newsletter", "notifications@", "donotreply",
    "do-not-reply", "mailer", "updates@", "marketing@",
)

# Gmail's own inbox-category labels are the single most reliable bulk signal —
# Gmail already sorts promos/social/forums/bulk-updates out of the "Primary"
# tab. Real verification on a live inbox showed the From-based markers above
# miss most marketing mail (e.g. "Tonybet", "Uber Eats"), so we lean on these
# category labels to keep promo/social out of the priority list. Penalties are
# strong enough to pull an unread+recent promo (base 5) below the threshold.
_CATEGORY_PENALTIES = {
    "CATEGORY_PROMOTIONS": -5,
    "CATEGORY_SOCIAL": -4,
    "CATEGORY_FORUMS": -3,
    "CATEGORY_UPDATES": -3,
}


def _known_senders() -> set:
    """Lower-cased names from the existing contact_rules table — a soft proxy
    for 'people the user cares about' until a real contacts feature exists.
    (Does NOT build the contacts feature; just reuses data already present.)"""
    try:
        conn = get_connection()
        rows = conn.execute("SELECT DISTINCT contact_name FROM contact_rules").fetchall()
        conn.close()
        return {(r[0] or "").strip().lower() for r in rows if r and r[0]}
    except Exception:
        return set()


def _score_thread(t: dict, known: set, now: datetime) -> tuple[int, list]:
    """Return (score, reasons). Higher = more likely to need attention."""
    score = 0
    reasons = []
    text = f"{t.get('subject','')} {t.get('snippet','')}".lower()
    from_lower = t.get("from", "").lower()

    if t.get("unread"):
        score += 3
        reasons.append("unread")

    if "IMPORTANT" in t.get("labels", []):
        score += 2
        reasons.append("Gmail-flagged important")

    sender_l = t.get("sender", "").lower()
    if known and any(k and (k in sender_l or sender_l in k) for k in known):
        score += 2
        reasons.append("known contact")

    dt = t.get("timestamp")
    if dt is not None:
        age_h = (now - dt).total_seconds() / 3600.0
        if age_h <= 24:
            score += 2
            reasons.append("last 24h")
        elif age_h <= 72:
            score += 1
            reasons.append("recent")

    hits = [k for k in _URGENCY_KEYWORDS if k in text]
    if hits:
        score += min(len(hits), 2)  # cap the keyword contribution
        reasons.append(f"urgency wording ({hits[0]})")

    if "?" in t.get("subject", ""):
        score += 1
        reasons.append("asks a question")

    # Down-weight by Gmail's own category labels (promos/social/etc.). Apply the
    # single largest penalty rather than stacking them.
    labels = t.get("labels", [])
    cat_pens = [(_CATEGORY_PENALTIES[c], c) for c in _CATEGORY_PENALTIES if c in labels]
    if cat_pens:
        pen, cat = min(cat_pens)  # most negative
        score += pen
        reasons.append(cat.replace("CATEGORY_", "").lower())

    # Down-weight obvious bulk/automated mail by sender (backup signal).
    if any(m in from_lower for m in _NOISE_MARKERS):
        score -= 3
        reasons.append("bulk/automated")

    return score, reasons


def prioritize_threads(threads: list) -> dict:
    """Split fetched threads into 'needs attention' vs 'the rest', ranked.

    Returns {'priority': [...], 'rest': [...]} where each item is the original
    thread dict augmented with 'score' and 'reasons'. FIRST-PASS heuristic.
    """
    known = _known_senders()
    now = datetime.now(timezone.utc)
    scored = []
    for t in threads:
        s, reasons = _score_thread(t, known, now)
        item = dict(t)
        item["score"] = s
        item["reasons"] = reasons
        scored.append(item)

    scored.sort(key=lambda x: x["score"], reverse=True)
    # Threshold tuned for the first pass: 4+ ≈ unread + recent, or unread +
    # urgency, etc. Anything below is "the rest".
    priority = [t for t in scored if t["score"] >= 4]
    rest = [t for t in scored if t["score"] < 4]
    return {"priority": priority, "rest": rest}


# ── Summaries (voice-friendly vs. detailed) ──────────────────

def summarize_priority_inbox(max_results: int = 15, voice: bool = False, turn=None) -> str:
    """Top-level entry point for "anything important in my email?".

    voice=True → concise spoken summary (top few only, no clutter).
    voice=False → fuller text/web summary with the rest listed too.
    Read-only end to end. ``turn`` (TurnTaint, Phase 2) taints the current turn
    if any surfaced sender/subject/snippet trips the firewall.
    """
    threads = list_recent_threads(max_results=max_results)
    if not threads:
        return "I couldn't pull your inbox — Gmail may need re-authentication (run python tools/auth_google.py)."

    ranked = prioritize_threads(threads)
    priority = ranked["priority"]
    rest = ranked["rest"]
    log_task("gmail", "Prioritized inbox", f"{len(priority)} flagged / {len(threads)} threads")

    if voice:
        if not priority:
            return (f"Nothing in your inbox looks urgent. {len(threads)} recent "
                    f"thread{'s' if len(threads) != 1 else ''}, nothing jumping out.")
        top = priority[:3]
        parts = [f"{len(priority)} thing{'s' if len(priority) != 1 else ''} "
                 f"look{'s' if len(priority) == 1 else ''} like {'it' if len(priority)==1 else 'they'} "
                 f"need your attention."]
        for t in top:
            parts.append(f"{t['sender']}: {t['subject']}.")
        if len(priority) > 3:
            parts.append(f"And {len(priority) - 3} more.")
        # Firewall the assembled summary (senders/subjects/snippets are untrusted)
        # before it reaches the model, covering every caller of this function.
        return _firewall_inbound(" ".join(parts), turn=turn)

    # Detailed (text / web chat)
    lines = []
    if priority:
        lines.append(f"📌 {len(priority)} thing{'s' if len(priority) != 1 else ''} that look like they need your attention:\n")
        for i, t in enumerate(priority, 1):
            flags = ", ".join(t["reasons"][:3])
            lines.append(f"{i}. {t['sender']} — {t['subject']}")
            if t["snippet"]:
                lines.append(f"   {t['snippet'][:120]}")
            lines.append(f"   ({flags})")
            lines.append("")
    else:
        lines.append("Nothing in your inbox looks urgent right now.\n")

    if rest:
        lines.append(f"— Plus {len(rest)} other recent thread{'s' if len(rest) != 1 else ''}:")
        for t in rest[:8]:
            mark = "•" if not t["unread"] else "○ (unread)"
            lines.append(f"   {mark} {t['sender']} — {t['subject'][:60]}")

    # Firewall the assembled summary (senders/subjects/snippets are untrusted)
    # before it reaches the model, covering every caller of this function.
    return _firewall_inbound("\n".join(lines).rstrip(), turn=turn)


# ── Reversible writes: archive / mark read-unread (gmail.modify) ─────────
#
# These change LABELS only — archive removes the INBOX label (Gmail's archive ==
# "not in inbox", the message is never deleted and stays searchable); mark
# read/unread toggles the UNREAD label. No message content is ever sent or
# altered. Reply/send/draft are deliberately NOT here.
#
# Pronoun resolution ("archive that", "mark it unread") reuses the same
# remembered-current-item idea as the voice assistant's _active_imessage_contact
# (voice/voice_assistant.py), but stored module-side because the Gmail command
# router (route_gmail_calendar_command) is a stateless module-level function and
# can't see the assistant instance. _active_email_thread holds the thread most
# recently drilled into (get_thread) or acted on (a single-thread modify).

_active_email_thread: dict | None = None

# A bulk archive awaiting a go-ahead. Mirrors the router's existing in-module
# pending pattern (route_gmail_calendar_command._pending_reply) — deliberately
# NOT the voice assistant's _pending_message approval gate, which is shaped for
# drafted content, not reversible bulk label ops.
_pending_bulk: dict | None = None


def _set_active_thread(thread_id: str, sender: str = "", subject: str = "") -> None:
    global _active_email_thread
    if thread_id:
        _active_email_thread = {
            "thread_id": thread_id, "sender": sender, "subject": subject,
        }


def _pending_bulk_active() -> bool:
    """True when a bulk archive is staged awaiting confirm — lets the router send
    a bare 'go ahead' back to handle_modify_command instead of losing it."""
    return _pending_bulk is not None


def _modify_thread(thread_id: str, add=None, remove=None) -> bool:
    """Apply a label change to every message in a thread via gmail.modify.
    Reversible, state-only (archive / read state) — sends nothing."""
    service = _gmail_service()
    if not service:
        return False
    body = {}
    if add:
        body["addLabelIds"] = list(add)
    if remove:
        body["removeLabelIds"] = list(remove)
    try:
        service.users().threads().modify(userId="me", id=thread_id, body=body).execute()
        return True
    except Exception as e:
        print(f"[DBG GMAIL] modify({thread_id}, {body}) failed: {e}")
        return False


def archive_thread(thread_id: str) -> bool:
    """Archive: remove the INBOX label. Not a delete — the thread stays
    searchable and can be un-archived (re-add INBOX)."""
    return _modify_thread(thread_id, remove=["INBOX"])


def mark_read(thread_id: str) -> bool:
    return _modify_thread(thread_id, remove=["UNREAD"])


def mark_unread(thread_id: str) -> bool:
    return _modify_thread(thread_id, add=["UNREAD"])


def archive_threads(thread_ids: list) -> int:
    """Archive several threads; returns how many succeeded. Simple loop — not a
    generic bulk-action framework."""
    return sum(1 for tid in thread_ids if archive_thread(tid))


def mark_read_threads(thread_ids: list) -> int:
    return sum(1 for tid in thread_ids if mark_read(tid))


def promotional_threads(max_results: int = 25) -> list:
    """Recent inbox threads Gmail itself classifies as promotions/social/updates/
    forums — the safe candidate set for a 'clean up my inbox' bulk archive. Drawn
    only from the NON-priority ('rest') set, so a flagged-important thread is
    never swept up even if it carries a category label."""
    threads = list_recent_threads(max_results=max_results)
    ranked = prioritize_threads(threads)
    promo_cats = {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL",
                  "CATEGORY_UPDATES", "CATEGORY_FORUMS"}
    return [t for t in ranked["rest"] if promo_cats & set(t.get("labels", []))]


# Words that should NOT be treated as a sender/subject match when resolving which
# single thread a command refers to.
_RESOLVE_STOP = {
    "archive", "mark", "read", "unread", "email", "emails", "mail", "message",
    "the", "that", "this", "from", "please", "newsletter", "promo", "inbox",
    "them", "those", "flag",
}

# Strict confirm set for the LEGACY (no-assistant) bulk-archive fallback. The
# bare "yes"/"ok"/"sure"/"yeah" the original gate accepted have been removed so
# a stray affirmation on an unrelated turn can't fire an archive — matching the
# shared gate's _STRICT_CONFIRM_PHRASES.
_CONFIRM_WORDS = ("go ahead", "do it", "confirm", "approved", "go for it",
                  "yes do it")
_CANCEL_WORDS = ("never mind", "nevermind", "no", "cancel", "stop", "don't",
                 "leave them", "leave it")


def _resolve_thread(command: str) -> dict | None:
    """Resolve the single thread a modify command refers to:
      - 'that' / 'this' / 'it' → the active (last surfaced/acted) thread
      - otherwise → a recent inbox thread matched by sender or subject keyword
    Returns a thread-summary dict (with 'thread_id') or None.
    """
    lower = command.lower()
    if any(p in lower for p in (" that", " this", " it", "that email",
                                "this email", "this one", "that one")):
        if _active_email_thread:
            return dict(_active_email_thread)

    words = [w for w in re.findall(r"[a-z0-9]+", lower)
             if len(w) > 3 and w not in _RESOLVE_STOP]
    if not words:
        # No name/keyword and no active thread → genuinely ambiguous.
        if _active_email_thread:
            return dict(_active_email_thread)
        return None

    for t in list_recent_threads(max_results=20):
        hay = f"{t.get('sender','')} {t.get('subject','')} {t.get('from','')}".lower()
        if any(w in hay for w in words):
            return t
    return None


def handle_modify_command(command: str, assistant=None) -> str | None:
    """Route an archive / mark-read(-unread) command. REVERSIBLE writes only.

    Single-thread actions execute immediately (no approval gate — low-risk and
    reversible). Bulk archive ('clean up my inbox') stages a confirm through the
    shared pending-action gate (kind="bulk_archive") on `assistant` when one is
    supplied, so it shares the same strict-confirm + TTL discipline as every
    other gate; bulk mark-read runs immediately (zero data risk). Returns a
    short confirmation string, or None if this isn't a modify command.

    Legacy fallback: when `assistant` is None (e.g. a direct tool-level call),
    the in-module `_pending_bulk` two-step confirm is used, with the confirm
    vocabulary tightened to the strict set (no bare 'yes'/'ok'/'sure').
    """
    global _pending_bulk
    lower = command.lower()

    # 0) Resolve a staged bulk archive first — but only consume confirm/cancel
    #    words when something is actually pending, so unrelated commands pass
    #    through untouched.
    if _pending_bulk is not None:
        if any(c in lower for c in _CANCEL_WORDS):
            _pending_bulk = None
            return "Okay, left them in your inbox."
        if any(c in lower for c in _CONFIRM_WORDS):
            staged = _pending_bulk
            _pending_bulk = None
            ids = [t["thread_id"] for t in staged["threads"]]
            n = archive_threads(ids)
            return f"Archived {n} thread{'s' if n != 1 else ''}."
        # Neither confirm nor cancel — fall through and let it route normally.

    is_archive = ("archive" in lower
                  or any(k in lower for k in ("clean up", "clean out",
                                              "clear out", "clear my inbox")))
    is_mark = "mark" in lower or "flag" in lower
    if not (is_archive or is_mark):
        return None

    is_unread = "unread" in lower
    is_read = is_mark and "read" in lower and not is_unread

    is_bulk = any(k in lower for k in (
        "clean up", "clean out", "clear out", "clear my inbox",
        "promo", "promotion", "newsletter", "newsletters", "marketing",
        "all of them", "all the", "everything", "the rest", "junk",
    ))

    if is_bulk:
        cands = promotional_threads()
        if is_read:
            unread = [t for t in cands if t.get("unread")]
            if not unread:
                return "No unread promotional threads to mark — nothing to do."
            n = mark_read_threads([t["thread_id"] for t in unread])
            return f"Marked {n} newsletter{'s' if n != 1 else ''} as read."
        # bulk archive → stage a confirm
        if not cands:
            return "Nothing obviously promotional to clean up — your inbox looks clear of junk."
        names = ", ".join(t.get("sender", "?") for t in cands[:4])
        more = f" and {len(cands) - 4} more" if len(cands) > 4 else ""
        prompt = (f"I can archive {len(cands)} promotional "
                  f"thread{'s' if len(cands) != 1 else ''} ({names}{more}). "
                  f"Say 'go ahead' to confirm, or 'never mind' to skip.")
        # Preferred path: stage through the shared pending-action gate so the
        # confirm/cancel is the same strict-phrase + TTL logic as every gate.
        if assistant is not None and hasattr(assistant, "_stage_pending_action"):
            armed = assistant._stage_pending_action({
                "kind": "bulk_archive",
                "thread_ids": [t["thread_id"] for t in cands],
                "count": len(cands),
            })
            if not armed:
                return ("You've already got a bulk archive waiting — say 'go ahead' "
                        "to confirm it or 'never mind' first.")
            return prompt
        # Legacy fallback (no assistant): in-module two-step confirm.
        _pending_bulk = {"action": "archive", "threads": cands}
        return prompt

    # Single thread
    target = _resolve_thread(command)
    if not target:
        return ("I'm not sure which email you mean — say the sender's name, or "
                "read an email first and then say 'archive that'.")
    tid = target["thread_id"]
    sender = target.get("sender", "") or "that sender"
    _set_active_thread(tid, target.get("sender", ""), target.get("subject", ""))

    if is_archive:
        return (f"Archived the email from {sender}." if archive_thread(tid)
                else "I couldn't archive that one — Gmail may need re-authentication.")
    if is_unread:
        return (f"Marked the email from {sender} as unread." if mark_unread(tid)
                else "I couldn't update that one.")
    if is_read:
        return (f"Marked the email from {sender} as read." if mark_read(tid)
                else "I couldn't update that one.")
    return None


if __name__ == "__main__":
    print("=== PRIORITY INBOX (voice) ===")
    print(summarize_priority_inbox(voice=True))
    print("\n=== PRIORITY INBOX (detailed) ===")
    print(summarize_priority_inbox(voice=False))
