"""FIDES turn-taint invariant (Layer B of the tool-output firewall).

Invariant
---------
A destructive or externally-communicating tool may not fire in a turn whose
context consumed untrusted content, unless a staged-and-CONFIRMED approval exists
for that specific action.

This layer ONLY ADDS a precondition. An untainted turn behaves exactly as today;
a tainted turn promotes any gated-set tool to require-approval even if it would
not otherwise need one. It composes with — never replaces — the existing
approval_store / pending-action gate and mac_control_safety checks.

Design notes
------------
* Taint is carried by an explicit ``TurnTaint`` object threaded through dispatch.
  We deliberately do NOT use contextvars: tool work is offloaded across the
  ``run_in_executor`` thread hop already present in the server, which a ContextVar
  would not survive. An explicit object created in the worker thread and passed by
  argument survives by construction.
* ``fides_check`` is decoupled from approval_store: the caller computes ``approved``
  (from the existing approval gate, or the control-agent's ``approve_risky`` flag)
  and stages the approval. This keeps the invariant unit-testable and lets it
  reuse whichever approval mechanism already guards a given call site.
* Kill-switch: ``JARVIS_FIDES_INVARIANT=0`` disables the gate (fail-open).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

# Reuse the single source of truth for "is this action irreversible/state-changing"
# instead of duplicating the verb list. mac_control_safety already reconciles the
# two on-screen controllers' destructive lists.
from tools.mac_control_safety import is_destructive


def _enabled() -> bool:
    return os.getenv("JARVIS_FIDES_INVARIANT", "1").strip() != "0"


# Tool/action identifiers that are destructive or externally-communicating. This
# is the union called out in the audit design: approval-store send/commit/archive
# kinds, iMessage send, calendar writes, self-coder commit/push, and the
# control-agent's raw shell/script tools.
#
# Deliberately ABSENT: a browser kind. The audit design listed "browser_submit",
# but no call site ever emitted it — it was gated in name only for the whole time
# it sat here, which is worse than an acknowledged gap because it reads as
# coverage. Browser page content is firewalled and can taint a turn (see
# browser_agent.run_task), but nothing is gated on that taint yet: the browser's
# hands live inside the browser-use daemon subprocess, so the kind to gate has to
# come out of the daemon-governance design, not be guessed at here.
GATED_KINDS = frozenset({
    "gmail_send", "gmail_reply", "bulk_archive",
    "imessage_send",
    "calendar_write",
    "self_coder_commit", "self_coder_push",
    "run_shell", "run_applescript", "run_jxa", "run_shortcut", "run_skill",
    # save_skill persists a model-authored recipe (name/description/body) that is
    # re-injected into a FUTURE session's system prompt and can later execute via
    # run_skill. A tainted turn must not plant one unheld — otherwise injection can
    # smuggle a poisoned skill past this turn's gate and detonate it in a later,
    # clean turn (FIDES is per-turn; the deferred run is caught by run_skill's
    # execution gate, this closes the plant side).
    "save_skill",
    "instagram_post",
    # Mac Bridge action path: acts on an opaque handle whose destructive label
    # never appears in args_text, so it must be gated by KIND — otherwise a
    # tainted turn could drive a bridge "press Send" unheld (P3a).
    "native_ui_action",
    # Macro replay fires a stored stream of raw clicks/keystrokes at absolute
    # screen coordinates. Its args_text is only the macro NAME, so the destructive
    # fallback in is_gated() can never see what the macro actually does — a macro
    # called "morning setup" may click Send or Place Order. Gate it by KIND, for
    # the same reason native_ui_action is: the payload is opaque at the call site.
    "macro_replay",
})


def is_gated(kind: str, args_text: str = "") -> bool:
    """True if a tool call named ``kind`` (optionally with freeform ``args_text``)
    counts as destructive/external for the invariant. A tool is gated if it is an
    explicitly-listed kind OR its arguments read as a destructive on-screen action
    (reusing mac_control_safety, so e.g. an AppleScript that "sends" is caught)."""
    if kind in GATED_KINDS:
        return True
    if args_text and is_destructive(args_text):
        return True
    return False


@dataclass
class TurnTaint:
    """Per-turn taint state. Created fresh at each turn boundary (one per received
    /ws message, per voice utterance, or per control-agent do()/workflow run) and
    threaded explicitly through dispatch. Taint accumulates within the turn and is
    never reset mid-turn (a workflow's later step stays tainted by an earlier one).
    """
    tainted: bool = False
    sources: list[str] = field(default_factory=list)
    flags: list[dict] = field(default_factory=list)

    def mark_untrusted(self, source: str, flags: list[dict] | None = None) -> None:
        """Record that untrusted content from ``source`` entered this turn's
        context. Called by the output firewall when it flags a tool result."""
        self.tainted = True
        if source and source not in self.sources:
            self.sources.append(source)
        if flags:
            self.flags.extend(flags)


@dataclass
class Decision:
    allowed: bool
    reason: str = ""


def fides_check(kind: str, turn: TurnTaint | None, *, approved: bool,
                args_text: str = "") -> Decision:
    """Decide whether tool ``kind`` may fire, per the FIDES invariant.

    Allowed when ANY of: the invariant is disabled; no turn context was threaded
    (fail-open on wiring gaps); the turn is untainted; the tool is not gated; or a
    confirmed approval already exists (``approved=True``). Otherwise blocked.
    """
    if not _enabled():
        return Decision(True)
    if turn is None or not turn.tainted:
        return Decision(True)
    if not is_gated(kind, args_text):
        return Decision(True)
    if approved:
        return Decision(True)
    srcs = ", ".join(turn.sources) or "untrusted content"
    return Decision(
        False,
        f"This turn read {srcs}, so '{kind}' is held for your confirmation "
        f"before it can run (FIDES injection guard).",
    )
