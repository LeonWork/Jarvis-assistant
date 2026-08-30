"""
Regression tests for the alias-collision guard + built-ins-win precedence.

Two latent bugs are covered:

  1. Write-time guard: add_manual_phrase() must REJECT teaching an alias whose
     normalized text collides with a built-in fast-path command, instead of
     silently storing a row that can never take effect.

  2. Dispatch-time precedence: even for a pre-existing colliding alias taught
     before the guard existed, the built-in fast-path must win. We assert the
     STRUCTURE of the dispatch order in both the chat (web/server.py) and voice
     (voice/voice_assistant.py) paths, since running the full WS/voice loop in a
     unit test is impractical.

Alias-vs-alias collision behavior is intentionally NOT covered here (out of
scope — unchanged).
"""
import re
import sqlite3
from pathlib import Path

import pytest

import tools.phrase_learner as pl


# ── Isolated in-memory DB so tests never touch the live jarvis.db ────────────
class _NoCloseConn:
    """Delegates to a real sqlite3 connection but ignores .close() — the
    phrase_learner functions close after each op, but the test needs the
    in-memory DB to persist across calls. (Connection.close is read-only, so
    we wrap rather than monkeypatch the attribute.)"""
    def __init__(self, conn):
        self._conn = conn

    def close(self):  # no-op — keep the in-memory DB alive
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture(autouse=True)
def _isolated_db(monkeypatch):
    real = sqlite3.connect(":memory:")
    real.row_factory = sqlite3.Row
    real.execute("""
        CREATE TABLE learned_phrase_aliases (
            id INTEGER PRIMARY KEY,
            phrase TEXT NOT NULL,
            normalized TEXT NOT NULL UNIQUE,
            target TEXT NOT NULL,
            target_type TEXT DEFAULT 'command',
            use_count INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            last_used DATETIME
        )
    """)
    real.commit()
    wrapped = _NoCloseConn(real)
    monkeypatch.setattr(pl, "get_connection", lambda: wrapped)
    return real


# ── 1. Write-time collision guard ────────────────────────────────────────────

@pytest.mark.parametrize("builtin", ["what time", "What Time", "  what's the time  ",
                                     "what year", "today's date"])
def test_teaching_alias_over_builtin_is_rejected(builtin, _isolated_db):
    msg = pl.add_manual_phrase(builtin, "open safari", "command")
    assert "built-in" in msg.lower()
    # Nothing was written.
    rows = _isolated_db.execute("SELECT COUNT(*) c FROM learned_phrase_aliases").fetchone()
    assert rows["c"] == 0


def test_response_type_alias_over_builtin_also_rejected(_isolated_db):
    msg = pl.add_manual_phrase("what time", "it is party time", "response")
    assert "built-in" in msg.lower()
    rows = _isolated_db.execute("SELECT COUNT(*) c FROM learned_phrase_aliases").fetchone()
    assert rows["c"] == 0


# ── 2. Non-colliding alias still works (no regression) ───────────────────────

def test_non_colliding_alias_is_stored(_isolated_db):
    msg = pl.add_manual_phrase("fire up the lab", "open terminal", "command")
    assert "built-in" not in msg.lower()
    assert "Learned" in msg
    row = _isolated_db.execute(
        "SELECT target, target_type FROM learned_phrase_aliases WHERE normalized = ?",
        ("fire up the lab",),
    ).fetchone()
    assert row is not None
    assert row["target"] == "open terminal"
    assert row["target_type"] == "command"


def test_collides_with_builtin_helper():
    assert pl.collides_with_builtin("what time")
    assert pl.collides_with_builtin("Hey Jarvis, what time")   # normalized away
    assert not pl.collides_with_builtin("fire up the lab")
    assert not pl.collides_with_builtin("")


# ── 3. Canonical set is the real UNION of both built-in tables ───────────────

def test_builtin_set_covers_both_dispatch_tables():
    """Guard's source of truth must contain every key from _INSTANT (server)
    and INSTANT_MAP (voice), or an alias could shadow a table the guard forgot."""
    from voice.voice_assistant import INSTANT_MAP
    for key in INSTANT_MAP:
        assert pl.collides_with_builtin(key), f"INSTANT_MAP key not guarded: {key!r}"

    # web/server.py _INSTANT is a function-local dict; assert its keys by reading
    # the source so drift is caught without executing the WS handler.
    src = (Path(__file__).parent.parent / "web" / "server.py").read_text()
    block = src.split("_INSTANT = {", 1)[1].split("}", 1)[0]
    keys = re.findall(r'"([^"]+)":', block)
    assert keys, "could not parse _INSTANT keys from web/server.py"
    for key in keys:
        assert pl.collides_with_builtin(key), f"_INSTANT key not guarded: {key!r}"


# ── 4. Dispatch precedence: built-ins checked before learned aliases ─────────

def test_chat_path_checks_instant_before_learned():
    """In web/server.py the _INSTANT fast-path must appear BEFORE
    resolve_learned_phrase in the dispatch source (built-ins win)."""
    src = (Path(__file__).parent.parent / "web" / "server.py").read_text()
    # Anchor on the WS dispatch region: the teaching call, then the two checks.
    region = src.split("route_phrase_command(user_input)", 1)[1]
    instant_pos = region.find("for _phrase, _fn in _INSTANT.items()")
    learned_pos = region.find("resolve_learned_phrase(user_input)")
    assert instant_pos != -1 and learned_pos != -1
    assert instant_pos < learned_pos, "built-in _INSTANT must be checked before resolve_learned_phrase"


def test_voice_path_checks_instant_before_learned():
    """In voice_assistant.py the INSTANT_MAP fast-path must appear BEFORE
    resolve_learned_phrase in the dispatch source (built-ins win)."""
    src = (Path(__file__).parent.parent / "voice" / "voice_assistant.py").read_text()
    region = src.split("route_phrase_command(command)", 1)[1]
    instant_pos = region.find("for phrase, fn in INSTANT_MAP.items()")
    learned_pos = region.find("resolve_learned_phrase(command)")
    assert instant_pos != -1 and learned_pos != -1
    assert instant_pos < learned_pos, "built-in INSTANT_MAP must be checked before resolve_learned_phrase"
