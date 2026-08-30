"""Task Budgets for the self-coder loop (item 9).

Surfaces a running TOKEN-budget countdown into the self-coder model's own
context each turn ("Budget remaining: X / Y tokens"), so the model self-moderates
its scope/effort as the budget depletes — instead of only being cut off
externally by the USD/iteration caps with no warning.

The budget is ADVISORY. The existing per-task USD cap (max_cost_usd) and the
iteration cap (max_turns) remain the hard backstops that actually stop the loop;
hitting the token budget only escalates the in-context message. The floor of
20,000 tokens means the loop never starts (or is clamped) below that.

Mechanics: the self-coder streams AssistantMessage.usage per turn and feeds the
cumulative fresh throughput — input + output + cache-WRITE (every NEW token,
counted once; cache-READ is excluded as it re-scans the stable prefix each turn)
— into a shared BudgetTracker; a PreToolUse hook
(in-process) reads that tracker and injects the countdown line as
`hookSpecificOutput.additionalContext` before each tool call. Injected content is
APPENDED (never mutates the cached prefix), so it does not bust prompt caching.

Kill-switch: JARVIS_TASK_BUDGETS (default on; set to "0" to disable — the hook is
then never registered and the loop behaves exactly as before).
"""

import os

# Floor: the loop must never start with — or degrade below — this budget.
MIN_TASK_BUDGET_TOKENS = 20_000
# Default ceiling (Y) when a caller doesn't specify one. Sized (from live probe
# data) to roughly the fresh-throughput envelope — input+output+cache-write — of
# a full ~$0.75 build task, so "remaining" depletes to near-zero right as the USD
# backstop would bite. Reading two whole large files ≈ 48k of this budget.
DEFAULT_TASK_BUDGET_TOKENS = 150_000


def budgets_enabled() -> bool:
    """Kill-switch: on unless JARVIS_TASK_BUDGETS is explicitly '0'."""
    return os.getenv("JARVIS_TASK_BUDGETS", "1").strip() != "0"


def clamp_budget(requested: int | None) -> int:
    """Resolve the budget ceiling (Y): None → default; anything below the
    20,000-token floor is raised to the floor."""
    if requested is None:
        requested = DEFAULT_TASK_BUDGET_TOKENS
    return max(int(requested), MIN_TASK_BUDGET_TOKENS)


class BudgetTracker:
    """Shared running-usage state: written by the self-coder stream loop
    (cumulative non-cache input+output tokens), read by the countdown hook.

    Advisory only — it never breaks the loop. `injections` records every
    countdown line the hook emitted, for observability and live verification.
    """

    # Show the "low — wrap up" message once remaining falls to this fraction.
    LOW_FRACTION = 0.25

    def __init__(self, budget_tokens: int | None = None):
        self.budget_tokens = clamp_budget(budget_tokens)
        self.used_tokens = 0
        self.injections: list[str] = []

    def update(self, used_tokens: int) -> None:
        """Set cumulative work-tokens used so far (input + output + cache-write;
        cache-read excluded)."""
        self.used_tokens = max(0, int(used_tokens))

    @property
    def remaining(self) -> int:
        return max(0, self.budget_tokens - self.used_tokens)

    def countdown_line(self) -> str:
        """The exact string injected into the model's context each turn."""
        rem = self.remaining
        used = self.used_tokens
        y = self.budget_tokens
        if rem <= 0:
            return (
                f"⛔ Task budget exhausted: 0 / {y:,} tokens remaining "
                f"(used {used:,}). Stop now — make no further tool calls; report "
                f"what you've completed and what still remains."
            )
        if rem <= y * self.LOW_FRACTION:
            return (
                f"⚠️ Task budget low: {rem:,} / {y:,} tokens remaining "
                f"(used {used:,}). Wrap up — finish the current edit, skip "
                f"nice-to-haves, and report."
            )
        return (
            f"🧮 Task budget: {rem:,} / {y:,} tokens remaining "
            f"(used {used:,}). Spend it on what matters; don't over-read."
        )


def make_budget_hook(tracker: BudgetTracker):
    """Build the PreToolUse hook that injects `tracker`'s current countdown into
    the model's context before each tool call. Kept SDK-import-free (returns a
    plain dict) so it can live in core/ without a claude_agent_sdk dependency."""

    async def budget_countdown_hook(input_data, tool_use_id, context):
        line = tracker.countdown_line()
        tracker.injections.append(line)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": line,
            }
        }

    return budget_countdown_hook
