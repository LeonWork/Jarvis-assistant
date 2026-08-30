"""Step 2 (Phase C2) — deterministic tests for the SDK-driven self-coder loop
(SelfCoder._run_agentic_task / execute_task), driven by a FAKE claude_agent_sdk
Transport so no real `claude` CLI is spawned and no API is billed.

Scope split (important, and the reason the old real-loop read-only tests were
NOT ported verbatim):
  • LOOP MECHANICS — cost accounting from the SDK's usage dicts, the mid-loop
    budget break, final-text extraction, and progress callbacks — ARE testable
    with a fake transport, because they are pure client-side logic. Those are
    here.
  • The READ-ONLY SAFETY GUARANTEE is NOT tested with a fake transport, and
    cannot faithfully be: in the SDK architecture read-only is STRUCTURAL — the
    write MCP server is absent from the session, so the model is never offered a
    write tool. That resolution happens in the `claude` CLI, which a fake
    transport replaces; scripting a write tool_use through the fake would be
    testing our own fabrication. The faithful proof is tool-ABSENCE, covered by
    test_sdk_tool_surface.py::TestReadOnlySurfaceIsStructural (real system:init
    read) plus the propagation test below (execute_task(read_only=True) →
    build_sdk_options(read_only=True)). Together they prove a read-only run cannot
    write because the capability is structurally absent — stronger than the old
    runtime `if read_only` dispatch check.

Run: pytest tests/test_sdk_execute_loop.py -v
"""

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from claude_agent_sdk import Transport

from agents import self_coder, sdk_bridge
from agents.self_coder import SelfCoder


# ─────────────────────────────────────────────────────────────────────────────
# A fake Transport that speaks just enough of the control protocol: answer every
# control_request (initialize, etc.) with success, then — once the user prompt is
# written — emit a scripted sequence of raw CLI messages and end the stream.
# ─────────────────────────────────────────────────────────────────────────────

class FakeTransport(Transport):
    def __init__(self, scripted_messages):
        self._q: asyncio.Queue = asyncio.Queue()
        self._scripted = scripted_messages
        self._ready = False

    async def connect(self):
        self._ready = True

    def is_ready(self):
        return self._ready

    async def end_input(self):
        pass

    async def close(self):
        self._ready = False

    async def write(self, data):
        for line in data.splitlines():
            if not line.strip():
                continue
            msg = json.loads(line)
            if msg.get("type") == "control_request":
                await self._q.put({
                    "type": "control_response",
                    "response": {"subtype": "success",
                                 "request_id": msg["request_id"]},
                })
            elif msg.get("type") == "user":
                for m in self._scripted:
                    await self._q.put(m)
                await self._q.put(None)  # end-of-stream sentinel

    async def read_messages(self):
        while True:
            item = await self._q.get()
            if item is None:
                return
            yield item


def assistant_msg(blocks, usage=None):
    return {
        "type": "assistant",
        "message": {"role": "assistant", "model": "claude-opus-4-8",
                    "content": blocks, "usage": usage},
        "parent_tool_use_id": None,
        "session_id": "s",
    }


def text_block(t):
    return {"type": "text", "text": t}


def tool_use_block(name, inp, id="tu"):
    return {"type": "tool_use", "id": id, "name": name, "input": inp}


def result_msg(usage=None, result=None, is_error=False):
    return {
        "type": "result", "subtype": "success", "duration_ms": 1,
        "duration_api_ms": 1, "is_error": is_error, "num_turns": 1,
        "session_id": "s", "total_cost_usd": 0.0,
        "usage": usage, "result": result,
    }


def _usage(inp=0, out=0, cr=0, cw=0):
    return {"input_tokens": inp, "output_tokens": out,
            "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}


def _bare_coder():
    sc = SelfCoder.__new__(SelfCoder)   # no __init__: no DB/network
    sc.model = self_coder.MODEL_COMPLEX
    sc.jarvis_dir = self_coder.JARVIS_DIR
    return sc


def _run_task(sc, scripted, *, model="claude-opus-4-8", max_cost_usd=0.75,
              read_only=False, progress_callback=None, budget_tracker=None):
    return asyncio.run(sc._run_agentic_task(
        prompt="do the thing", model=model, max_tokens=4096, max_turns=5,
        read_only=read_only, max_cost_usd=max_cost_usd,
        progress_callback=progress_callback, transport=FakeTransport(scripted),
        budget_tracker=budget_tracker,
    ))


# ─────────────────────────────────────────────────────────────────────────────
# 1. Cost accounting.
# ─────────────────────────────────────────────────────────────────────────────

class TestCostAccounting:
    def test_final_totals_come_from_result_message_not_summed(self):
        # Assistant reports 10 out; Result reports 100 out (cumulative). The
        # authoritative total is the ResultMessage's — NOT 10+100 (no double count).
        sc = _bare_coder()
        out = _run_task(sc, [
            assistant_msg([text_block("working")], usage=_usage(inp=5, out=10)),
            result_msg(usage=_usage(inp=20, out=100), result="done"),
        ])
        assert out["output_tokens"] == 100
        assert out["input_tokens"] == 20

    def test_falls_back_to_streamed_usage_when_no_result(self):
        # If the stream ends without a ResultMessage, totals fall back to the
        # streamed AssistantMessage usage so spend is still recorded.
        sc = _bare_coder()
        out = _run_task(sc, [
            assistant_msg([text_block("partial")], usage=_usage(inp=7, out=9)),
        ])
        assert out["input_tokens"] == 7
        assert out["output_tokens"] == 9


# ─────────────────────────────────────────────────────────────────────────────
# 2. Mid-loop budget break (from streamed usage, before a result arrives).
# ─────────────────────────────────────────────────────────────────────────────

class TestBudgetBreak:
    def test_breaks_when_streamed_cost_exceeds_cap(self):
        # 40k output tokens on Opus ($25/M) ≈ $1.00 > $0.75 cap → break on the
        # assistant message, before the (cheap) result is ever processed.
        sc = _bare_coder()
        out = _run_task(sc, [
            assistant_msg([text_block("expensive")], usage=_usage(out=40_000)),
            result_msg(usage=_usage(out=1), result="should-not-be-used"),
        ], max_cost_usd=0.75)
        assert out["over_budget"] is True
        assert out["output_tokens"] == 40_000        # streamed, not the result's 1
        assert out["final_text"] != "should-not-be-used"

    def test_no_break_when_under_cap(self):
        sc = _bare_coder()
        out = _run_task(sc, [
            assistant_msg([text_block("cheap")], usage=_usage(out=10)),
            result_msg(usage=_usage(out=10), result="done"),
        ], max_cost_usd=0.75)
        assert out["over_budget"] is False


# ─────────────────────────────────────────────────────────────────────────────
# 2b. Task-budget tracker is fed by the stream loop (item 9). The countdown the
#     model sees is sourced from THIS running total — non-cache input+output.
#     (The hook that injects it fires only under the real CLI, so this pins the
#     client-side accounting half; injection-into-context is live-verified.)
# ─────────────────────────────────────────────────────────────────────────────

class TestBudgetTrackerFed:
    def test_stream_loop_counts_input_output_and_cache_write_not_cache_read(self):
        # The countdown unit is every NEW token: input + output + cache-WRITE
        # (first-time file reads land in cache-write). cache-READ is the stable
        # prefix re-scanned each turn and must NOT count (it would double-count).
        from core import task_budget
        sc = _bare_coder()
        tracker = task_budget.BudgetTracker(60_000)
        _run_task(sc, [
            assistant_msg([text_block("a")],
                          usage=_usage(inp=100, out=50, cw=2000, cr=9999)),
            assistant_msg([text_block("b")],
                          usage=_usage(inp=200, out=25, cw=500, cr=40000)),
            result_msg(usage=_usage(inp=300, out=75), result="done"),
        ], budget_tracker=tracker)
        # (100+50+2000) + (200+25+500) = 2875 fresh tokens; cache-read excluded.
        assert tracker.used_tokens == 2875
        assert tracker.remaining == 60_000 - 2875

    def test_tracker_optional_none_is_safe(self):
        sc = _bare_coder()
        out = _run_task(sc, [
            result_msg(usage=_usage(out=5), result="done"),
        ], budget_tracker=None)
        assert out["final_text"] == "done"


# ─────────────────────────────────────────────────────────────────────────────
# 3. Final-text extraction.
# ─────────────────────────────────────────────────────────────────────────────

class TestFinalText:
    def test_prefers_result_message_result(self):
        sc = _bare_coder()
        out = _run_task(sc, [
            assistant_msg([text_block("chatter")], usage=_usage(out=5)),
            result_msg(usage=_usage(out=5), result="the answer"),
        ])
        assert out["final_text"] == "the answer"

    def test_falls_back_to_last_assistant_text(self):
        sc = _bare_coder()
        out = _run_task(sc, [
            assistant_msg([text_block("only text")], usage=_usage(out=5)),
            result_msg(usage=_usage(out=5), result=None),
        ])
        assert out["final_text"] == "only text"


# ─────────────────────────────────────────────────────────────────────────────
# 4. Progress callbacks fire once per tool_use block, with mapped names.
# ─────────────────────────────────────────────────────────────────────────────

class TestProgressCallbacks:
    def test_callback_per_tool_use_with_short_names(self):
        sc = _bare_coder()
        seen = []
        _run_task(sc, [
            assistant_msg([
                tool_use_block("Read", {"file_path": "voice/x.py"}, id="t1"),
                tool_use_block("mcp__self_coder_files__write_file",
                               {"path": "tools/y.py", "content": "x"}, id="t2"),
            ], usage=_usage(out=5)),
            result_msg(usage=_usage(out=5), result="done"),
        ], progress_callback=lambda m: seen.append(m))
        assert any("Step 1: Read" in m for m in seen)
        assert any("Step 2: write_file" in m for m in seen)


# ─────────────────────────────────────────────────────────────────────────────
# 5. read-only is STRUCTURAL: execute_task(read_only=…) propagates into
#    build_sdk_options(read_only=…), which (per test_sdk_tool_surface) resolves to
#    a session with NO write tools. Fake transport keeps this off the real CLI.
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def isolated_execute(monkeypatch):
    """Stub execute_task's side-effecting bookkeeping so only the read_only
    propagation is exercised (no DB, no Langfuse, no recall)."""
    monkeypatch.setattr(self_coder.langfuse_tracing, "record_generation",
                        lambda *a, **k: None)

    def _make(scripted):
        sc = _bare_coder()
        sc._today_spend = lambda: 0.0
        sc._record_spend = lambda amount=0.0: 0.0
        sc._recall_failed_attempts = lambda *a, **k: ""
        return sc, FakeTransport(scripted)

    return _make


class TestExecuteTaskReadOnlyIsStructural:
    def _capture_read_only(self, monkeypatch):
        captured = {}
        real = sdk_bridge.build_sdk_options

        def cap(read_only=False, **kw):
            captured["read_only"] = read_only
            return real(read_only=read_only, **kw)

        monkeypatch.setattr(sdk_bridge, "build_sdk_options", cap)
        return captured

    def test_read_only_true_locks_write_tools(self, isolated_execute, monkeypatch):
        captured = self._capture_read_only(monkeypatch)
        sc, transport = isolated_execute([result_msg(usage=_usage(out=1),
                                                     result="ok")])
        sc.execute_task("look at the logs", read_only=True, auto_commit=False,
                        _log_reflection=False, _transport=transport)
        assert captured["read_only"] is True

    def test_build_path_enables_write_tools(self, isolated_execute, monkeypatch):
        captured = self._capture_read_only(monkeypatch)
        sc, transport = isolated_execute([result_msg(usage=_usage(out=1),
                                                     result="ok")])
        sc.execute_task("add a feature", read_only=False, auto_commit=False,
                        _log_reflection=False, _transport=transport)
        assert captured["read_only"] is False

    def test_read_only_options_have_no_write_server_or_tools(self):
        # Object-level structural check (complements the real system:init test):
        # a read-only build registers no files MCP server and allowlists no write
        # tools, so write_file/patch_file simply do not exist in the session.
        ro = sdk_bridge.build_sdk_options(read_only=True)
        assert sdk_bridge.FILES_MCP_SERVER_NAME not in ro.mcp_servers
        assert sdk_bridge.WRITE_FILE_QUALIFIED not in ro.allowed_tools
        assert sdk_bridge.PATCH_FILE_QUALIFIED not in ro.allowed_tools
        build = sdk_bridge.build_sdk_options(read_only=False)
        assert sdk_bridge.FILES_MCP_SERVER_NAME in build.mcp_servers
        assert sdk_bridge.WRITE_FILE_QUALIFIED in build.allowed_tools
