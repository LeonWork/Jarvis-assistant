"""Serialization contract for GET /api/approvals — the read-only feed the HUD's
approval cards render.

The 2026-07-22 card upgrade added two things the UI needs and the endpoint did
not previously return:
  * ``cancel_phrase`` — the deny button sends this exact phrase over /ws, so the
    feed must expose it just as it already exposed ``confirm_phrase`` for approve.
  * ``details`` — a structured {to, body} view for message-send kinds, so the
    card can show BOTH recipient and body (the flat ``summary`` shows only one).

These exercise the REAL endpoint against the REAL approval_store (a throwaway
SQLite DB per test), never a mock — the store's serialization is exactly what's
under test. No LLM/network is touched.

DANGER: web/server.py SIGTERMs whatever holds JARVIS_PORT at import (see
test_ws_auth.py). Point it at a free port BEFORE importing, or this kills the
running Jarvis.

Run: pytest tests/test_approvals_endpoint.py -v
"""

from __future__ import annotations

import asyncio
import os
import socket
import sqlite3

import pytest


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# MUST precede `import web.server`. See module docstring.
os.environ["JARVIS_PORT"] = str(_free_port())

srv = pytest.importorskip("web.server")
from tools import approval_store  # noqa: E402


@pytest.fixture(autouse=True)
def _store_db(tmp_path, monkeypatch):
    """Fresh temp DB per test so pending state never touches the real jarvis.db."""
    db = tmp_path / "approvals.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(approval_store, "get_connection", _conn)
    approval_store._ensure_table()


def _get_approvals() -> list[dict]:
    return asyncio.run(srv.get_approvals())["pending"]


def test_feed_exposes_cancel_phrase_for_the_deny_button():
    """The deny button replays cancel_phrases[0] over /ws exactly as approve
    replays confirm_phrases[0]. Without it the card can approve but not deny."""
    approval_store.stage(
        kind="imessage",
        payload={"contact": "Daniel", "message": "running late"},
        ttl_seconds=300,
        max_turns=6,
        confirm_phrases=["send it", "yes send it"],
        cancel_phrases=["cancel", "don't send it"],
    )
    item = _get_approvals()[0]
    assert item["confirm_phrase"] == "send it"
    assert item["cancel_phrase"] == "cancel"


def test_message_kind_gets_structured_to_and_body_details():
    """A message-send card shows recipient AND body; the flat summary can show
    only one. details carries both, pulled from the real payload."""
    approval_store.stage(
        kind="imessage",
        payload={"contact": "Daniel", "message": "running late, start without me"},
        ttl_seconds=300,
        max_turns=6,
        confirm_phrases=["send it"],
        cancel_phrases=["cancel"],
    )
    item = _get_approvals()[0]
    assert item["details"]["to"] == "Daniel"
    assert item["details"]["body"] == "running late, start without me"


def test_non_message_kind_has_no_to_body_details():
    """A destructive-confirm kind carries no recipient/body, so details must not
    fabricate them — the card falls back to summary for these."""
    approval_store.stage(
        kind="bulk_archive",
        payload={"summary": "archive 12 threads", "count": 12},
        ttl_seconds=300,
        max_turns=6,
        confirm_phrases=["archive them"],
        cancel_phrases=["stop"],
    )
    item = _get_approvals()[0]
    assert item["details"].get("to") is None
    assert item["details"].get("body") is None
    # summary still describes it so the card is never blank.
    assert "archive" in item["summary"].lower()


def test_missing_cancel_phrases_yield_empty_string_not_crash():
    """A kind staged without cancel phrases must serialize cancel_phrase='' —
    the card then hides its deny button rather than erroring."""
    approval_store.stage(
        kind="imessage",
        payload={"contact": "Sam", "message": "ok"},
        ttl_seconds=300,
        max_turns=6,
        confirm_phrases=["send it"],
        cancel_phrases=[],
    )
    item = _get_approvals()[0]
    assert item["cancel_phrase"] == ""
