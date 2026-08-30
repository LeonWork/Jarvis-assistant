"""Item 9 — Task Budgets for the self-coder loop.

Pure-logic tests for core/task_budget.py (the tracker, the 20k floor, the
escalating in-context countdown line, the kill-switch) plus the SDK-bridge hook
registration. The INJECTION-INTO-CONTEXT path (the PreToolUse hook actually
reaching the model) is not fake-transport testable — hooks fire only via the
real CLI control protocol — and is covered by live verification instead.

Run: pytest tests/test_task_budget.py -v
"""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core import task_budget


# ── Floor + clamp ────────────────────────────────────────────────────────────

class TestClampFloor:
    def test_clamp_none_uses_default(self):
        assert task_budget.clamp_budget(None) == task_budget.DEFAULT_TASK_BUDGET_TOKENS

    def test_clamp_raises_below_floor_to_20k(self):
        assert task_budget.clamp_budget(5_000) == 20_000
        assert task_budget.MIN_TASK_BUDGET_TOKENS == 20_000

    def test_clamp_keeps_value_above_floor(self):
        assert task_budget.clamp_budget(100_000) == 100_000

    def test_tracker_floor_enforced_on_init(self):
        assert task_budget.BudgetTracker(5_000).budget_tokens == 20_000

    def test_default_is_150k(self):
        assert task_budget.DEFAULT_TASK_BUDGET_TOKENS == 150_000


# ── Remaining accounting ─────────────────────────────────────────────────────

class TestRemaining:
    def test_remaining_decrements_with_usage(self):
        t = task_budget.BudgetTracker(60_000)
        t.update(10_000)
        assert t.remaining == 50_000

    def test_remaining_never_negative(self):
        t = task_budget.BudgetTracker(20_000)
        t.update(999_999)
        assert t.remaining == 0

    def test_update_clamps_negative_to_zero(self):
        t = task_budget.BudgetTracker(60_000)
        t.update(-5)
        assert t.used_tokens == 0
        assert t.remaining == 60_000


# ── Escalating countdown line (what the model actually sees) ──────────────────

class TestCountdownLine:
    def test_healthy_message(self):
        t = task_budget.BudgetTracker(60_000)
        t.update(1_000)
        line = t.countdown_line()
        assert "Task budget:" in line
        assert "low" not in line.lower()
        assert "exhausted" not in line.lower()

    def test_low_message_at_or_below_quarter(self):
        t = task_budget.BudgetTracker(60_000)
        t.update(45_000)  # 15k / 60k = 25% remaining -> low
        assert "low" in t.countdown_line().lower()

    def test_exhausted_message_and_stop_instruction(self):
        t = task_budget.BudgetTracker(20_000)
        t.update(20_000)
        line = t.countdown_line()
        assert "exhausted" in line.lower()
        assert "stop now" in line.lower()

    def test_countdown_accuracy_matches_real_usage(self):
        # The number shown must equal budget - used, formatted with separators.
        t = task_budget.BudgetTracker(60_000)
        t.update(12_345)
        line = t.countdown_line()
        assert f"{47_655:,}" in line   # remaining
        assert f"{60_000:,}" in line   # ceiling
        assert f"{12_345:,}" in line   # used


# ── Kill-switch ──────────────────────────────────────────────────────────────

class TestKillSwitch:
    def test_enabled_by_default(self, monkeypatch):
        monkeypatch.delenv("JARVIS_TASK_BUDGETS", raising=False)
        assert task_budget.budgets_enabled() is True

    def test_disabled_when_zero(self, monkeypatch):
        monkeypatch.setenv("JARVIS_TASK_BUDGETS", "0")
        assert task_budget.budgets_enabled() is False

    def test_enabled_when_one(self, monkeypatch):
        monkeypatch.setenv("JARVIS_TASK_BUDGETS", "1")
        assert task_budget.budgets_enabled() is True


# ── The PreToolUse hook ──────────────────────────────────────────────────────

class TestBudgetHook:
    def test_hook_returns_countdown_as_additional_context(self):
        t = task_budget.BudgetTracker(60_000)
        t.update(5_000)
        hook = task_budget.make_budget_hook(t)
        out = asyncio.run(hook({"tool_name": "Read"}, "tu_1", None))
        spec = out["hookSpecificOutput"]
        assert spec["hookEventName"] == "PreToolUse"
        assert spec["additionalContext"] == t.countdown_line()

    def test_hook_records_each_injection(self):
        t = task_budget.BudgetTracker(60_000)
        hook = task_budget.make_budget_hook(t)
        asyncio.run(hook({"tool_name": "Read"}, "tu_1", None))
        t.update(30_000)
        asyncio.run(hook({"tool_name": "Grep"}, "tu_2", None))
        assert len(t.injections) == 2
        assert t.injections[0] != t.injections[1]  # countdown changed


# ── SDK-bridge hook registration + kill-switch wiring ────────────────────────

class TestBridgeRegistration:
    def _pre_tool_hooks(self, options):
        matchers = options.hooks["PreToolUse"]
        hooks = []
        for m in matchers:
            hooks.extend(m.hooks)
        return hooks

    def test_no_tracker_only_deny_hook(self):
        from agents import sdk_bridge
        opts = sdk_bridge.build_sdk_options()
        hooks = self._pre_tool_hooks(opts)
        assert sdk_bridge.deny_builtin_bash_hook in hooks
        assert len(hooks) == 1

    def test_tracker_adds_budget_hook_when_enabled(self, monkeypatch):
        monkeypatch.setenv("JARVIS_TASK_BUDGETS", "1")
        from agents import sdk_bridge
        t = task_budget.BudgetTracker(60_000)
        opts = sdk_bridge.build_sdk_options(budget_tracker=t)
        hooks = self._pre_tool_hooks(opts)
        assert sdk_bridge.deny_builtin_bash_hook in hooks
        assert len(hooks) == 2  # deny + budget

    def test_killswitch_off_omits_budget_hook_even_with_tracker(self, monkeypatch):
        monkeypatch.setenv("JARVIS_TASK_BUDGETS", "0")
        from agents import sdk_bridge
        t = task_budget.BudgetTracker(60_000)
        opts = sdk_bridge.build_sdk_options(budget_tracker=t)
        hooks = self._pre_tool_hooks(opts)
        assert len(hooks) == 1  # deny only
