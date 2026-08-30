"""Tests for the browser action instrumentation (tools/browser_action_log.py).

This is a data-collection layer, not a gate: its two obligations are that it
records what a future gate would need, and that it can NEVER break the run it is
observing. The second matters more — instrumentation that can throw inside a live
agent loop is worse than no instrumentation.

The Tools.act override itself lives in browser_use_daemon.py and can only be
imported inside .venv-browseruse, so it is verified by a separate harness; what
is testable from the main venv is the logger and the signal extraction.
"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from tools import browser_action_log as bal


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    monkeypatch.setattr(bal, "_DB", db)
    bal.init()
    return db


def _rows(db):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM browser_action_log")]
    finally:
        conn.close()


# ── recording ───────────────────────────────────────────────────────────────

def test_records_an_action_with_its_params(tmp_db):
    bal.record("t1", "a task", 0, "click", {"index": 7}, "https://example.com")
    (row,) = _rows(tmp_db)
    assert row["action"] == "click"
    assert json.loads(row["params"]) == {"index": 7}
    assert row["page_url"] == "https://example.com"
    assert row["action_index"] == 0


def test_evaluate_raw_javascript_is_preserved_verbatim(tmp_db):
    """The raw JS is the single most important field: `evaluate` is the action
    that defeats any DOM-level gate, so what it was asked to run has to survive."""
    js = "(function(){document.querySelector('#place-order').click()})()"
    bal.record("t1", "x", 0, "evaluate", {"code": js})
    (row,) = _rows(tmp_db)
    assert json.loads(row["params"])["code"] == js


def test_structural_signals_are_stored(tmp_db):
    bal.record("t1", "x", 0, "click", {"index": 3}, "https://shop/checkout",
               signals={"tag_name": "input", "attr_type": "submit",
                        "ax_name": "Place your order", "element_text": "Place your order",
                        "form_action": "/cart/add-to-cart", "node_attrs": {"id": "buy"}})
    (row,) = _rows(tmp_db)
    assert row["attr_type"] == "submit"
    assert row["ax_name"] == "Place your order"
    assert row["form_action"] == "/cart/add-to-cart"
    assert json.loads(row["node_attrs"]) == {"id": "buy"}


def test_kill_switch_suppresses_writes(tmp_db, monkeypatch):
    monkeypatch.setenv("JARVIS_BROWSER_ACTION_LOG", "0")
    bal.record("t1", "x", 0, "click", {"index": 1})
    assert _rows(tmp_db) == []


def test_record_never_raises_on_a_broken_database(monkeypatch):
    monkeypatch.setattr(bal, "_DB", "/nonexistent/dir/nope.db")
    bal.record("t1", "x", 0, "click", {"index": 1})  # must not raise


def test_record_never_raises_on_unserializable_params(tmp_db):
    class Weird:
        def __repr__(self): return "<weird>"
    bal.record("t1", "x", 0, "click", {"obj": Weird()})
    assert len(_rows(tmp_db)) == 1


# ── signal extraction ───────────────────────────────────────────────────────

class _Node:
    def __init__(self, name, attrs, parent=None, text="", ax=None):
        self.node_name = name
        self.attributes = attrs
        self.parent_node = parent
        self._text = text
        self.ax_node = ax
    def get_meaningful_text_for_llm(self):
        return self._text


def test_extracts_tag_type_and_attributes():
    s = bal.extract_signals(_Node("INPUT", {"type": "submit", "id": "buy"}))
    assert s["tag_name"] == "input"
    assert s["attr_type"] == "submit"
    assert s["node_attrs"]["id"] == "buy"


def test_walks_up_to_the_enclosing_form_action():
    form = _Node("FORM", {"action": "/cart/add-to-cart"})
    mid = _Node("DIV", {}, parent=form)
    btn = _Node("INPUT", {"type": "submit"}, parent=mid)
    assert bal.extract_signals(btn)["form_action"] == "/cart/add-to-cart"


def test_parent_walk_is_bounded_against_a_hostile_page():
    """A cycle or a pathologically deep tree must not hang the agent loop."""
    a = _Node("DIV", {})
    a.parent_node = a  # self-referential
    leaf = _Node("BUTTON", {}, parent=a)
    assert "form_action" not in bal.extract_signals(leaf)


def test_extract_signals_survives_a_garbage_node():
    class Broken:
        @property
        def node_name(self): raise RuntimeError("boom")
        @property
        def attributes(self): raise RuntimeError("boom")
    assert isinstance(bal.extract_signals(Broken()), dict)
    assert bal.extract_signals(None) == {}


def test_only_element_targeted_actions_resolve_a_node():
    assert bal.is_element_targeted("click") is True
    assert bal.is_element_targeted("input") is True
    assert bal.is_element_targeted("evaluate") is False
    assert bal.is_element_targeted("navigate") is False
