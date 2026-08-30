"""Phase-3 tests (#8): send-idempotency guard + real Gmail drafts.

Two independent correctness items, both exercised against the REAL production
code with a faked Gmail transport (no live Gmail — config/google_token.json is
absent in this environment), mirroring the Phase-1/2 test approach:

1. Idempotency — Gmail's users.messages.send has NO native idempotency key, so
   a crash between "confirmed" and "Gmail accepted" could double-send on a
   manual retry. tools.gmail_idempotency.dedup_send records a request_id +
   outcome around the real .send().execute() so a retry of the SAME confirmed
   request returns the prior outcome instead of re-sending. Backed by a fresh
   temp SQLite DB per test (never the real jarvis.db), same pattern as
   test_pending_gate.py.

2. Real drafts — the gmail_draft approval kind now actually calls
   users().drafts().create (via JarvisGmail.draft_reply) on confirm, rather
   than only returning reply text.
"""
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from tools import gmail_calendar as gc
from tools import gmail_idempotency as idem


# ── temp-DB isolation for the dedup log (never touch real jarvis.db) ───────────
@pytest.fixture(autouse=True)
def _idem_db(tmp_path, monkeypatch):
    db = tmp_path / "gmail_send_log.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(idem, "get_connection", _conn)
    idem._ensure_table()
    yield


# ── fake Gmail transport that COUNTS the real API verbs ────────────────────────
class _CountingGmailService:
    """Chainable stand-in that records how many times send/create actually fire."""
    def __init__(self):
        self.send_count = 0
        self.draft_count = 0
        self.last_send_body = None
        self.last_draft_body = None

    def users(self): return self
    def messages(self): return self
    def drafts(self): return self

    def send(self, userId=None, body=None):
        self.send_count += 1
        self.last_send_body = body
        self._resp = {"id": f"sent{self.send_count}"}
        return self

    def create(self, userId=None, body=None):
        self.draft_count += 1
        self.last_draft_body = body
        self._resp = {"id": f"draft{self.draft_count}",
                      "message": {"id": "mid", "threadId": "tid"}}
        return self

    def execute(self):
        return self._resp


def _gmail_with_counter():
    g = gc.JarvisGmail.__new__(gc.JarvisGmail)
    g.service = _CountingGmailService()
    return g


# ── 1. dedup_send unit behavior ───────────────────────────────────────────────

def test_dedup_send_runs_once_then_returns_cached_on_retry():
    calls = []

    def _do():
        calls.append(1)
        return "sent!"

    first = idem.dedup_send("req-1", "gmail_send", _do)
    second = idem.dedup_send("req-1", "gmail_send", _do)

    assert first == "sent!"
    assert second == "sent!"          # retry returns the recorded outcome
    assert len(calls) == 1            # the real send ran exactly once


def test_dedup_send_failure_allows_a_genuine_retry():
    """A send that raises must NOT poison the request_id — a later retry re-runs."""
    calls = []

    def _boom():
        calls.append(1)
        raise RuntimeError("network down")

    with pytest.raises(RuntimeError):
        idem.dedup_send("req-2", "gmail_send", _boom)

    def _ok():
        calls.append(1)
        return "sent on retry"

    assert idem.dedup_send("req-2", "gmail_send", _ok) == "sent on retry"
    assert len(calls) == 2            # first attempt failed, retry actually sent


def test_dedup_send_without_request_id_never_dedups():
    calls = []

    def _do():
        calls.append(1)
        return "sent"

    idem.dedup_send(None, "gmail_send", _do)
    idem.dedup_send(None, "gmail_send", _do)
    assert len(calls) == 2            # no id → no dedup, backward compatible


# ── 2. send_email / send_reply integration (real methods, counting transport) ──

def test_send_email_retry_of_same_request_does_not_resend():
    gmail = _gmail_with_counter()
    out1 = gmail.send_email("a@b.com", "Hi", "body text",
                            confirm=False, request_id="rq-email")
    out2 = gmail.send_email("a@b.com", "Hi", "body text",
                            confirm=False, request_id="rq-email")
    assert "sent" in out1.lower()
    assert out2 == out1
    assert gmail.service.send_count == 1   # crash-retry did NOT double-send


def test_send_reply_retry_of_same_request_does_not_resend():
    gmail = _gmail_with_counter()
    email = {"from": "Bob <bob@example.com>", "subject": "Lunch"}
    out1 = gmail.send_reply(email, "Sounds good.",
                            confirm=False, request_id="rq-reply")
    out2 = gmail.send_reply(email, "Sounds good.",
                            confirm=False, request_id="rq-reply")
    assert out2 == out1
    assert gmail.service.send_count == 1


def test_normal_send_without_retry_still_goes_through():
    """No regression: a distinct request_id sends exactly once, normally."""
    gmail = _gmail_with_counter()
    out = gmail.send_email("c@d.com", "Subj", "hello",
                           confirm=False, request_id="rq-fresh")
    assert "sent" in out.lower()
    assert gmail.service.send_count == 1


def test_send_still_works_with_no_request_id():
    """Legacy callers that pass no request_id keep sending unchanged."""
    gmail = _gmail_with_counter()
    out = gmail.send_email("e@f.com", "Subj", "hello", confirm=False)
    assert "sent" in out.lower()
    assert gmail.service.send_count == 1


# ── 3. real Gmail drafts behind the gmail_draft kind ───────────────────────────

def test_draft_intent_stages_gmail_draft_kind(monkeypatch):
    """'draft a reply to that email' stages kind=gmail_draft (not a send)."""
    import base64

    class _Resp:
        def __init__(self, text):
            self.content = [type("C", (), {"text": text})()]

    monkeypatch.setattr("core.api_client.call_model",
                        lambda **kw: _Resp("Sounds good, talk soon."))

    class _ReadService:
        def __init__(self, body):
            data = base64.urlsafe_b64encode(body.encode()).decode()
            self._msg = {"payload": {"headers": [
                {"name": "From", "value": "Bob <bob@example.com>"},
                {"name": "Subject", "value": "Lunch Friday?"},
                {"name": "Date", "value": "Mon, 1 Jan 2026 00:00:00 -0000"}],
                "body": {"data": data}}, "snippet": "preview"}

        def users(self): return self
        def messages(self): return self
        def list(self, **_): self._mode = "list"; return self
        def get(self, **_): self._mode = "get"; return self
        def execute(self):
            return ({"messages": [{"id": "m1"}]}
                    if getattr(self, "_mode", "get") == "list" else self._msg)

    class _FakeAssistant:
        def __init__(self): self.staged = None
        def _stage_pending_message(self, payload): self.staged = payload

    gmail = gc.JarvisGmail.__new__(gc.JarvisGmail)
    gmail.service = _ReadService("Are you free for lunch on Friday?")
    assistant = _FakeAssistant()
    out = gc.route_gmail_calendar_command(
        "draft a reply to that email", gmail, None, assistant=assistant)
    assert assistant.staged is not None
    assert assistant.staged["kind"] == "gmail_draft"
    assert assistant.staged.get("body")
    assert "draft" in out.lower()


def test_confirm_gmail_draft_creates_real_server_side_draft(tmp_path, monkeypatch):
    """Confirming a gmail_draft calls users().drafts().create with the reply body.

    Stages through the REAL _stage_pending_message → approval_store (temp DB) and
    fires the REAL _confirm_pending_send dispatch, so this exercises the actual
    gmail_draft wiring end to end (staging + kind dispatch), not a shortcut.
    """
    from tools import approval_store
    from voice.voice_assistant import VoiceAssistant

    db = tmp_path / "approvals.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(approval_store, "get_connection", _conn)
    approval_store._ensure_table()

    va = VoiceAssistant.__new__(VoiceAssistant)
    gmail = _gmail_with_counter()
    va.gmail = gmail
    va._stage_pending_message({
        "kind": "gmail_draft",
        "email": {"from": "Bob <bob@example.com>", "subject": "Lunch"},
        "body": "Sounds good, see you then.",
    })
    result = va._confirm_pending_send()
    assert gmail.service.draft_count == 1        # a REAL draft was created
    assert gmail.service.send_count == 0         # and nothing was sent
    assert "draft" in result.lower()
