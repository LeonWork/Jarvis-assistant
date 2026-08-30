"""
JARVIS INSTAGRAM DM INTEGRATION
Read, draft, send, and schedule Instagram DMs via Meta Instagram Graph API.

Permissions required:
  instagram_manage_messages scope on the access token.
  Account must be a Business or Creator account connected to a Facebook Page.
"""

import difflib
import os
import re
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

sys.path.append(str(Path(__file__).parent.parent))
from config.config import INSTAGRAM_ACCESS_TOKEN, INSTAGRAM_ACCOUNT_ID

BASE_URL = "https://graph.instagram.com/v21.0"


def _token() -> str:
    """Re-read from env each call so a refreshed token is picked up immediately."""
    return os.getenv("INSTAGRAM_ACCESS_TOKEN", INSTAGRAM_ACCESS_TOKEN)


def _headers() -> dict:
    return {"Authorization": f"Bearer {_token()}"}


# ── Fuzzy username matching ───────────────────────────────────

def _norm(s: str) -> str:
    """Lowercase and strip separators (spaces, dots, underscores) for fuzzy comparison."""
    return re.sub(r'[\s._\-]', '', s.lower())


def _fuzzy_find_ig_participant(username: str, convos: list[dict]) -> dict | None:
    """
    Fuzzy-match username against all conversation participants.
    Returns {participant, convo, username} for the best match, or None.
    Tries full username first, then first word only.
    """
    candidates: dict[str, tuple] = {}  # norm_key → (display_username, participant, convo)
    for convo in convos:
        for p in convo.get("participants", {}).get("data", []):
            if p.get("id") == INSTAGRAM_ACCOUNT_ID:
                continue
            uname = p.get("username") or p.get("name", "")
            if uname:
                candidates[_norm(uname)] = (uname, p, convo)
                # Add first-word shortname so "rika_johnson" / "john.doe" are findable via "rika"/"john"
                sep = "_" if "_" in uname else ("." if "." in uname else None)
                first = _norm(uname.split(sep)[0]) if sep else None
                if first and first not in candidates:
                    candidates[first] = (uname, p, convo)

    if not candidates:
        return None

    queries = [_norm(username)]
    if ' ' in username.strip():
        queries.append(_norm(username.strip().split()[0]))

    for query in queries:
        matches = difflib.get_close_matches(query, list(candidates.keys()), n=1, cutoff=0.6)
        if matches:
            uname, participant, convo = candidates[matches[0]]
            if _norm(uname) != _norm(username):
                print(f'[DBG IG] Fuzzy match: "{username}" → "{uname}"')
            return {"username": uname, "participant": participant, "convo": convo}

    return None


def get_ig_contact_suggestion(username: str) -> str | None:
    """
    Return the closest Instagram username for 'Did you mean?' UX.
    Uses a lower cutoff (0.4) than matching so near-misses still surface.
    Includes first-word splits (rika_johnson → rika) for better short-query matching.
    """
    convos = get_conversations()
    candidates: dict[str, str] = {}
    for convo in convos:
        for p in convo.get("participants", {}).get("data", []):
            if p.get("id") == INSTAGRAM_ACCOUNT_ID:
                continue
            uname = p.get("username") or p.get("name", "")
            if uname:
                candidates[_norm(uname)] = uname
                sep = "_" if "_" in uname else ("." if "." in uname else None)
                first = _norm(uname.split(sep)[0]) if sep else None
                if first and first not in candidates:
                    candidates[first] = uname
    if not candidates:
        return None
    matches = difflib.get_close_matches(_norm(username), list(candidates.keys()), n=1, cutoff=0.4)
    return candidates[matches[0]] if matches else None


# ── 1.1 Get conversations ─────────────────────────────────────

def get_conversations() -> list[dict]:
    """Fetch all DM conversations."""
    url = f"{BASE_URL}/{INSTAGRAM_ACCOUNT_ID}/conversations"
    params = {
        "platform": "instagram",
        "fields": "id,participants,messages{message,from,created_time}",
        "access_token": _token(),
    }
    try:
        resp = requests.get(url, params=params, timeout=10)
        data = resp.json()
        if "error" in data:
            print(f"[DBG IG] API error: {data['error'].get('message')}")
            return []
        convos = data.get("data", [])
        print(f"[DBG IG] Fetched {len(convos)} conversations")
        return convos
    except Exception as e:
        print(f"[DBG IG] get_conversations error: {e}")
        return []


# ── 1.2 Get messages from a specific person ───────────────────

def get_dm_thread(username: str, count: int = 5) -> list[dict]:
    """
    Get the last {count} messages from a specific Instagram user.
    Returns [{sender, text, timestamp, is_from_me}], oldest first.
    Uses 'text' key (not 'message') for compatibility with _format_thread_for_voice.
    Uses fuzzy matching so "Rica" finds "Rika", "rika_j" finds "rika_johnson", etc.
    """
    convos = get_conversations()

    # Step 1: exact match
    target_convo = None
    matched_username = username
    for convo in convos:
        for p in convo.get("participants", {}).get("data", []):
            if p.get("username", "").lower() == username.lower():
                target_convo = convo
                break
        if target_convo:
            break

    # Step 2: fuzzy match
    if not target_convo:
        result = _fuzzy_find_ig_participant(username, convos)
        if result:
            target_convo = result["convo"]
            matched_username = result["username"]

    if not target_convo:
        print(f"[DBG IG] Thread with {username}: no conversation found")
        return []

    messages_data = target_convo.get("messages", {}).get("data", [])
    result = []
    for msg in messages_data[-count:]:
        sender_id = msg.get("from", {}).get("id", "")
        sender_name = (
            msg.get("from", {}).get("username")
            or msg.get("from", {}).get("name", "")
        )
        result.append({
            "sender": sender_name,
            "text": msg.get("message", ""),
            "timestamp": msg.get("created_time", ""),
            "is_from_me": sender_id == INSTAGRAM_ACCOUNT_ID,
        })

    print(f"[DBG IG] Thread with {matched_username}: {len(result)} messages found")
    return result


# ── 1.3 Send a DM ─────────────────────────────────────────────

def send_dm(recipient_id: str, message: str) -> str:
    """Send a DM to a user by their Instagram user ID."""
    print(f'[DBG IG] Sending DM to {recipient_id}: "{message[:50]}"')
    url = f"{BASE_URL}/{INSTAGRAM_ACCOUNT_ID}/messages"
    payload = {
        "recipient": {"id": recipient_id},
        "message": {"text": message},
    }
    try:
        resp = requests.post(url, json=payload, headers=_headers(), timeout=10)
        data = resp.json()
        if "error" in data:
            err_msg = data["error"].get("message", "Unknown error")
            print(f"[DBG IG] send_dm error: {err_msg}")
            return f"Failed to send: {err_msg}"
        return "Sent."
    except Exception as e:
        print(f"[DBG IG] send_dm exception: {e}")
        return f"Failed to send: {e}"


# ── 1.4 Get recipient ID from username ────────────────────────

def get_user_id(username: str) -> str | None:
    """
    Look up Instagram user ID from username by searching conversations.
    Uses fuzzy matching so "Rica" finds "Rika", etc.
    """
    convos = get_conversations()
    # Exact match first
    for convo in convos:
        for p in convo.get("participants", {}).get("data", []):
            if p.get("username", "").lower() == username.lower():
                return p.get("id")
    # Fuzzy match
    result = _fuzzy_find_ig_participant(username, convos)
    if result:
        return result["participant"].get("id")
    return None


# ── 1.5 Check unread DMs ──────────────────────────────────────

def get_unread_dms() -> list[dict]:
    """Fetch conversations with unread messages."""
    url = f"{BASE_URL}/{INSTAGRAM_ACCOUNT_ID}/conversations"
    params = {
        "platform": "instagram",
        "fields": "id,participants,unread_count,messages{message,from,created_time}",
        "access_token": _token(),
    }
    try:
        resp = requests.get(url, params=params, timeout=10)
        data = resp.json()
        if "error" in data:
            print(f"[DBG IG] get_unread_dms error: {data['error'].get('message')}")
            return []

        result = []
        for convo in data.get("data", []):
            unread = convo.get("unread_count", 0) or 0
            if unread > 0:
                participants = convo.get("participants", {}).get("data", [])
                username = next(
                    (
                        p.get("username") or p.get("name", "Unknown")
                        for p in participants
                        if p.get("id") != INSTAGRAM_ACCOUNT_ID
                    ),
                    "Unknown",
                )
                messages = convo.get("messages", {}).get("data", [])
                last_msg = messages[-1].get("message", "") if messages else ""
                result.append({
                    "username": username,
                    "unread_count": unread,
                    "last_message": last_msg,
                })
        return result
    except Exception as e:
        print(f"[DBG IG] get_unread_dms error: {e}")
        return []


# ── 1.6 Draft reply using Claude ──────────────────────────────

_IG_DRAFT_DIRECTIVE_WORDS = (
    "apologize", "apology",
    "tell him", "tell her", "tell them",
    "explain", "ask if", "ask whether",
    "let him know", "let her know", "let them know",
    "remind", "confirm", "decline", "congratulate", "thank",
)


def _is_ig_draft_directive(instruction: str) -> bool:
    lower = instruction.lower()
    return any(w in lower for w in _IG_DRAFT_DIRECTIVE_WORDS)


def _clean_ig_literal(text: str) -> str:
    text = text.strip()
    if text:
        text = text[0].upper() + text[1:]
    return text


def draft_ig_reply(username: str, thread: list[dict], instruction: str) -> str:
    """Return instruction verbatim (cleaned) or ask Claude when it's a directive."""
    if not _is_ig_draft_directive(instruction):
        return _clean_ig_literal(instruction)
    try:
        from core.api_client import call_model
        from config.config import MODEL_SIMPLE

        context_lines = [
            f"{'You' if m['is_from_me'] else username}: {m.get('text', '')}"
            for m in thread[-5:]
            if m.get("text")
        ]
        context = "\n".join(context_lines) if context_lines else "(no prior messages)"

        system = (
            f"You are drafting an Instagram DM for Leon. He wants to: {instruction}\n"
            f"Recent thread context: {context}\n"
            "Write ONLY the message text he should send. Be brief and casual. "
            "Do not add commentary. Do not explain. Just the message."
        )
        messages = [{"role": "user", "content": "Draft the message."}]
        resp = call_model(messages=messages, system=system, model=MODEL_SIMPLE, max_tokens=100)
        text = next((b.text for b in resp.content if hasattr(b, "text")), "").strip()
        return text if text else instruction
    except Exception as e:
        print(f"[DBG IG] draft_ig_reply failed: {e}")
        return instruction


# ── 1.7 Token refresh ─────────────────────────────────────────

def refresh_token() -> str:
    """
    Refresh the long-lived Instagram access token.
    Long-lived tokens can be refreshed before expiry.
    Updates INSTAGRAM_ACCESS_TOKEN in .env and reloads it in memory.
    """
    url = "https://graph.instagram.com/refresh_access_token"
    params = {
        "grant_type": "ig_refresh_token",
        "access_token": _token(),
    }
    try:
        resp = requests.get(url, params=params, timeout=10)
        data = resp.json()
        if "error" in data:
            print(f"[DBG IG] Token refresh failed: {data['error'].get('message')}")
            return ""

        new_token = data.get("access_token", "")
        if new_token:
            env_path = Path(__file__).parent.parent / ".env"
            env_text = env_path.read_text()
            env_text = re.sub(
                r"^INSTAGRAM_ACCESS_TOKEN=.*$",
                f"INSTAGRAM_ACCESS_TOKEN={new_token}",
                env_text,
                flags=re.MULTILINE,
            )
            env_path.write_text(env_text)
            os.environ["INSTAGRAM_ACCESS_TOKEN"] = new_token
            print("[DBG IG] Token refreshed — new expiry in 60 days")
        return new_token
    except Exception as e:
        print(f"[DBG IG] Token refresh exception: {e}")
        return ""


# ── Startup check ─────────────────────────────────────────────

def _startup_check():
    """Verify API connection on import; auto-refresh if token is expired."""
    url = f"{BASE_URL}/{INSTAGRAM_ACCOUNT_ID}"
    params = {
        "fields": "username,name",
        "access_token": _token(),
    }
    try:
        resp = requests.get(url, params=params, timeout=10)
        data = resp.json()
        if "error" in data:
            code = data["error"].get("code")
            if code == 190:
                print("[DBG IG] Token expired — attempting refresh...")
                new_tok = refresh_token()
                if new_tok:
                    _startup_check()
                else:
                    print(
                        "[DBG IG] Token refresh failed — re-authenticate at "
                        "https://developers.facebook.com/tools/explorer/ "
                        "and update INSTAGRAM_ACCESS_TOKEN in .env"
                    )
            else:
                print(f"[DBG IG] Startup check error ({code}): {data['error'].get('message')}")
            return
        username = data.get("username") or data.get("name", "unknown")
        print(f"[DBG IG] Instagram API connected — account: {username}")
    except Exception as e:
        print(f"[DBG IG] Instagram startup check failed: {e}")


_startup_check()


if __name__ == "__main__":
    print("\n=== Instagram DM Integration Test ===\n")
    print("1. Fetching conversations...")
    convos = get_conversations()
    print(f"   Found {len(convos)} conversations\n")

    print("2. Checking unread DMs...")
    unread = get_unread_dms()
    if unread:
        for dm in unread:
            print(f"   [{dm['unread_count']} unread] {dm['username']}: {dm['last_message'][:60]}")
    else:
        print("   No unread DMs (or none returned by API)\n")
