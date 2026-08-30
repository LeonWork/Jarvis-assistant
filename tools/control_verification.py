"""Runtime verification gate for Jarvis Mac-control actions.

The model is still responsible for deciding whether an observation proves the
goal, but it may not declare success after a state-changing tool until it has
used a read-back tool.  Keeping this policy outside the prompt makes the closed
loop deterministic and testable.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any


OBSERVATION_TOOLS = frozenset({
    "ax_read",
    "native_ui_snapshot",
    "describe_screen",
})

TOOL_FAMILIES = {
    "run_applescript": "scripting",
    "run_jxa": "scripting",
    "run_shortcut": "shortcuts",
    "open_app": "workspace",
    "native_ui_action": "native_accessibility",
    "ax_action": "python_accessibility",
    "vision_task": "vision",
    "click": "vision",
    "type_text": "vision",
    "press_key": "vision",
    "run_shell": "shell",
    "run_skill": "learned_skill",
}

MUTATING_TOOLS = frozenset({
    "open_app",
    "run_applescript",
    "run_jxa",
    "run_shortcut",
    "ax_action",
    "native_ui_action",
    "vision_task",
    "click",
    "type_text",
    "press_key",
    "run_shell",
    "run_skill",
})

_READ_ONLY_SHELL = re.compile(
    r"^\s*(?:"
    r"ls|pwd|cat|head|tail|wc|rg|grep|find|stat|file|ps|pgrep|whoami|id|uname|date|"
    r"which|command\s+-v|env|printenv|defaults\s+read|git\s+(?:status|log|diff|show|branch)"
    r")(?:\s|$)",
    re.IGNORECASE,
)

_FAILED_OUTCOME = re.compile(
    r"(?i)(?:^BLOCKED\b|\bfailed\b|\berror\b|timed out|permission (?:is )?not granted|"
    r"isn't available|is unavailable|couldn't|could not)"
)

_APPROVAL_BLOCK = re.compile(r"(?i)^BLOCKED\b.*pending (?:your )?approval")


def requires_verification(tool: str, arguments: dict[str, Any]) -> bool:
    """Return whether a successful invocation can change external state."""
    if tool not in MUTATING_TOOLS:
        return False
    if tool == "run_shell":
        return not bool(_READ_ONLY_SHELL.match(str(arguments.get("command", ""))))
    return True


def outcome_succeeded(result: str) -> bool:
    return not bool(_FAILED_OUTCOME.search(result or ""))


def tool_family(tool: str) -> str:
    return TOOL_FAMILIES.get(tool, tool)


def action_fingerprint(tool: str, arguments: dict[str, Any]) -> str:
    payload = f"{tool}\0{_compact(arguments)}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()


@dataclass
class ActionReceipt:
    step: int
    tool: str
    arguments: str
    result: str
    mutation: bool
    observation: bool
    allowed: bool
    family: str
    success: bool
    failure: bool = False
    duplicate: bool = False


@dataclass
class VerificationTracker:
    max_failures: int = 4
    receipts: list[ActionReceipt] = field(default_factory=list)
    pending_action: ActionReceipt | None = None
    verification_count: int = 0
    failure_count: int = 0
    duplicate_blocks: int = 0
    family_blocks: int = 0
    recovered_cycles: int = 0
    last_failure: str = ""
    _recovery_active: bool = False
    _failed_fingerprints: set[str] = field(default_factory=set, repr=False)
    _failed_families: set[str] = field(default_factory=set, repr=False)
    _attempted_families: list[str] = field(default_factory=list, repr=False)

    def recovery_block_reason(self, tool: str, arguments: dict[str, Any]) -> str | None:
        if not requires_verification(tool, arguments):
            return None
        if action_fingerprint(tool, arguments) in self._failed_fingerprints:
            return "exact repeat of failed tool arguments"
        family = tool_family(tool)
        if self.needs_recovery and family in self._failed_families:
            return f"strategy family `{family}` already failed in this recovery cycle"
        return None

    def record_recovery_block(self, *, step: int, tool: str,
                              arguments: dict[str, Any], reason: str) -> ActionReceipt:
        family = tool_family(tool)
        duplicate = reason.startswith("exact repeat")
        result = (
            f"RECOVERY_REQUIRED: blocked {reason} for `{tool}`. "
            "Choose a different tool family or materially different approach."
        )
        receipt = ActionReceipt(
            step=step,
            tool=tool,
            arguments=_compact(arguments),
            result=result,
            mutation=False,
            observation=False,
            allowed=False,
            family=family,
            success=False,
            failure=True,
            duplicate=duplicate,
        )
        self.receipts.append(receipt)
        self.failure_count += 1
        if duplicate:
            self.duplicate_blocks += 1
        else:
            self.family_blocks += 1
        self.last_failure = result
        self.pending_action = None
        self._recovery_active = True
        self._remember_family(family)
        return receipt

    def record(self, *, step: int, tool: str, arguments: dict[str, Any],
               result: str, allowed: bool = True) -> ActionReceipt:
        observation = tool in OBSERVATION_TOOLS
        action = requires_verification(tool, arguments)
        success = allowed and outcome_succeeded(result)
        approval_blocked = bool(_APPROVAL_BLOCK.search(result or ""))
        mutation = action and success
        failure = action and allowed and not success and not approval_blocked
        family = tool_family(tool)
        receipt = ActionReceipt(
            step=step,
            tool=tool,
            arguments=_compact(arguments),
            result=(result or "")[:500],
            mutation=mutation,
            observation=observation,
            allowed=allowed,
            family=family,
            success=success,
            failure=failure,
        )
        self.receipts.append(receipt)
        if mutation:
            self.pending_action = receipt
            self._remember_family(family)
        elif failure:
            self.failure_count += 1
            self.last_failure = (result or f"{tool} failed")[:500]
            self._failed_fingerprints.add(action_fingerprint(tool, arguments))
            self._failed_families.add(family)
            self.pending_action = None
            self._recovery_active = True
            self._remember_family(family)
        elif observation and success and self.pending_action is not None:
            self.pending_action = None
            self.verification_count += 1
            if self._recovery_active:
                self.recovered_cycles += 1
                self._recovery_active = False
                self._failed_families.clear()
        return receipt

    @property
    def needs_verification(self) -> bool:
        return self.pending_action is not None

    @property
    def needs_recovery(self) -> bool:
        return self._recovery_active and self.pending_action is None

    @property
    def recovery_exhausted(self) -> bool:
        return self.needs_recovery and self.failure_count >= self.max_failures

    def reminder(self) -> str:
        tool = self.pending_action.tool if self.pending_action else "action"
        return (
            f"Verification required: `{tool}` changed external state. Use ax_read, "
            "native_ui_snapshot, or describe_screen now. Confirm the observed state "
            "actually satisfies the GOAL; if it does not, change strategy."
        )

    def recovery_reminder(self) -> str:
        attempted = ", ".join(self._attempted_families) or "unknown"
        remaining = max(0, self.max_failures - self.failure_count)
        return (
            "RECOVERY_REQUIRED: the last action failed; its sanitized result is already in context. "
            f"Attempted strategy families: {attempted}. Do not repeat identical tool arguments. "
            "Inspect state if useful, then choose a DIFFERENT strategy family from scripting, "
            "shortcuts, native_accessibility, python_accessibility, vision, workspace, or shell. "
            f"Recovery attempts remaining: {remaining}."
        )

    def exhausted_message(self) -> str:
        attempted = ", ".join(self._attempted_families) or "unknown"
        return (
            f"I couldn't safely complete that after {self.failure_count} failed or blocked recovery attempts "
            f"across {attempted}. The last blocker was: {self.last_failure[:300]}"
        )

    def summary(self) -> dict[str, Any]:
        return {
            "actions": sum(1 for receipt in self.receipts if receipt.mutation),
            "observations": sum(1 for receipt in self.receipts if receipt.observation),
            "verified_cycles": self.verification_count,
            "failed_actions": self.failure_count,
            "duplicate_blocks": self.duplicate_blocks,
            "family_blocks": self.family_blocks,
            "recovered_cycles": self.recovered_cycles,
            "attempted_families": list(self._attempted_families),
            "recovery_exhausted": self.recovery_exhausted,
            "verified": not self.needs_verification and not self.needs_recovery,
            "receipts": [receipt.__dict__.copy() for receipt in self.receipts],
        }

    def _remember_family(self, family: str):
        if family not in self._attempted_families:
            self._attempted_families.append(family)


def _compact(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except Exception:
        text = str(value)
    return text[:500]
