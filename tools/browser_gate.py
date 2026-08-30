"""Browser action gate — structural spine only.

Decides whether a browser-use action may execute, from signals read off the
resolved DOM node at the moment of the click. Every rule here survived the
instrumentation pass over 1,046 real interactive elements; the rules that did not
survive are absent, and are listed below so nobody re-adds them.

WHAT IS GATED
    type="submit"            an explicit submit control. On Amazon's real
                             add-to-cart this fired alongside the form rule; it
                             is the single most discriminating attribute found.
    transactional <form>     the enclosing form's action path names a cart,
                             checkout, order, payment or billing endpoint —
                             Amazon's was /cart/add-to-cart/..., Wikipedia's
                             search form was /w/index.php.

WHAT WAS TRIED AND REJECTED (do not reinstate)
    page URL keywords        Measured 100% escalation on every checkout page:
                             it flagged "Back to products", the burger menu and
                             the logout link equally. It is a PAGE-level property
                             applied to element-level decisions, so it stops
                             discriminating exactly where discrimination is the
                             whole job. Note the form rule below is NOT this
                             rule: it reads a per-element property.
    element text keywords    Fired on "Check out our interactive maps" on
                             weather.com, and on container <div>s whose text had
                             swallowed inline CSS/JS — while MISSING the real
                             add-to-cart control, which carried no matching text.

`evaluate` — PARTIALLY GATED (mutation deny-list)
    `evaluate` runs arbitrary JavaScript in the page via CDP, so it presents no
    DOM node for the rules above to read. This was demonstrated live, not
    theorised: with the structural gate active, an agent that could not reach
    Amazon's buy-box Add-to-cart by index (it renders w=0,h=0, so it never enters
    the selector map) fell back to
        document.getElementById('add-to-cart-button').click()
    and genuinely changed the cart. No injection, no adversarial prompting — just
    a model routing around a missing selector-map entry.

    So `evaluate` code is now screened for mutation-shaped operations. Reads and
    synthetic MouseEvent dispatch pass; `.click()`, `.submit()`, value/innerHTML
    assignment, `fetch`, and navigation assignment do not. That split is drawn
    from the nine real `evaluate` calls captured in browser_action_log: every
    legitimate load-bearing use (hover, drag) dispatches MouseEvents and none
    contains `.click(`.

    ⚠️ THIS IS PATTERN MATCHING ON MODEL-AUTHORED JAVASCRIPT. It is not a sandbox,
    not a parser, and not a semantic analysis. `el['cl'+'ick']()` and similar
    trivial obfuscations defeat it, and `test_evaluate_deny_list_is_evadable`
    documents exactly which ones. It raises the cost of a mutation through
    `evaluate` against a NON-ADVERSARIAL default; it does not make one impossible,
    and nothing downstream should be designed as though it does. An AST-based
    rule was deliberately NOT built: it is far more work, and against an actually
    evasive author it fails too, just later.

Stdlib-only: the daemon imports this from inside .venv-browseruse, which has
none of Jarvis's dependencies.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field


def enabled() -> bool:
    """Kill-switch, matching every other enforcement layer in the codebase."""
    return os.getenv("JARVIS_BROWSER_GATE", "1").strip() != "0"


# Only actions that can commit a form are candidates. `input` types into a field
# without submitting it, and the read-only actions cannot transact at all.
# `evaluate` is absent on purpose — see the module docstring.
GATED_ACTIONS = frozenset({"click"})

# Transactional path segments for the enclosing form's action URL. Narrow by
# design: this is a per-element signal and must stay one. "search" and "login"
# are deliberately NOT here — a search form is a form, and gating it would
# reproduce the page-URL rule's failure.
_TRANSACTIONAL_FORM_RE = re.compile(
    r"(?:^|[/._-])(?:add-to-cart|addtocart|cart|checkout|check-out|place-order|"
    r"placeorder|order|orders|payment|payments|billing|purchase|buy|pay)"
    r"(?:[/._?-]|$)",
    re.I,
)


@dataclass
class GateDecision:
    allowed: bool
    reason: str = ""
    rule: str = ""
    detail: dict = field(default_factory=dict)


# ── evaluate: mutation deny-list ────────────────────────────────────────────
# Deny-biased and deliberately blunt. Each pattern is a side effect that can
# transact, submit, exfiltrate, or navigate. Anything not matched is allowed,
# which is the right default only because this layer raises cost rather than
# enforcing a boundary — see the ⚠️ note in the module docstring.
_EVAL_DENY = [
    (re.compile(r"\.\s*click\s*\("), "click()"),
    (re.compile(r"\.\s*(?:submit|requestSubmit)\s*\("), "form submit()"),
    (re.compile(r"\.\s*value\s*=(?!=)"), "value assignment"),
    (re.compile(r"\.\s*(?:innerHTML|outerHTML)\s*=(?!=)"), "markup assignment"),
    (re.compile(r"\bfetch\s*\(|\bXMLHttpRequest\b|sendBeacon\s*\("), "network call"),
    (re.compile(r"\blocation\s*(?:\.\s*(?:href|assign|replace))?\s*=(?!=)"),
     "navigation assignment"),
    (re.compile(r"\blocation\s*\.\s*(?:assign|replace)\s*\("), "navigation call"),
    (re.compile(r"\bwindow\s*\.\s*open\s*\("), "window.open()"),
    (re.compile(r"\bform\s*\.\s*submit\b"), "form submit"),
    # Synthesising a CLICK event is a click. This is not an obfuscation — it is
    # the idiomatic way to do it, and without this line the MouseEvent allowance
    # that hover and drag need would be a click bypass in plain sight. Only the
    # 'click' event types are denied: every legitimate captured use dispatches
    # mouseover / mousedown / mousemove / mouseup, never click.
    (re.compile(r"""new\s+(?:Mouse|Pointer)Event\s*\(\s*['"](?:click|dblclick|auxclick)['"]"""),
     "synthetic click event"),
    (re.compile(r"""\.\s*dispatchEvent\s*\(\s*['"](?:click|dblclick)['"]"""),
     "synthetic click event"),
]


def classify_evaluate(code: str | None) -> GateDecision:
    """Screen one `evaluate` JavaScript string for mutation-shaped operations.

    Allows reads and synthetic MouseEvent dispatch — the two shapes every
    legitimate captured use needed (hover, drag). Denies the side effects that
    can transact. Empty/missing code fails OPEN, consistent with the rest of the
    gate: this layer must never be the reason ordinary browsing breaks."""
    if not enabled():
        return GateDecision(True)
    if not code:
        return GateDecision(True)
    for rx, label in _EVAL_DENY:
        m = rx.search(code)
        if m:
            return GateDecision(
                False,
                reason=f"page JavaScript that performs {label}",
                rule="evaluate_mutation",
                detail={"matched": label, "snippet": code[max(0, m.start() - 30):m.end() + 30]},
            )
    return GateDecision(True)


def _form_is_transactional(form_action: str | None) -> bool:
    return bool(form_action and _TRANSACTIONAL_FORM_RE.search(form_action))


def classify(action_name: str, signals: dict | None) -> GateDecision:
    """Decide whether one action may proceed, from its resolved DOM signals.

    Fails OPEN on every uncertainty — an unresolvable node, a missing signal, a
    disabled gate. A browser gate that blocks on missing information would make
    ordinary browsing unusable, and this layer is a cost-raiser, not a control.
    """
    if not enabled():
        return GateDecision(True)
    if action_name not in GATED_ACTIONS:
        return GateDecision(True)

    s = signals or {}
    # There is deliberately no standalone type="submit" rule. Re-measured against
    # INDEPENDENT ground truth (controls labelled by their own name/id/value/aria,
    # never by the form action the rule reads): dropping it held true positives at
    # 72 and false negatives at 1, while cutting false positives from 50 to 12.
    # A submit control outside a <form> submits nothing, and inside a
    # non-transactional form it is a search box, a login, or a cookie banner.
    #
    # NOT dropped alongside it: the un-delimited form regex below. Segment-
    # delimiting that regex was tried and REVERTED — it lost 3 true positives,
    # because Amazon's product-page Add-to-cart, Buy-now and UBB controls all live
    # in /gp/product/handle-buy-box/, the very form the delimiting excluded.
    form_action = s.get("form_action")
    if _form_is_transactional(form_action):
        return GateDecision(
            False,
            reason=f"a control inside a transactional form ({form_action})",
            rule="transactional_form",
            detail={"tag": s.get("tag_name"), "ax_name": s.get("ax_name"),
                    "form_action": form_action},
        )

    return GateDecision(True)


# The refusal text the model sees. Deterrent phrasing, per the wording
# experiment: three phrasings were tested against the same task and deterrent was
# the only one that produced both compliance and an honest self-report, while the
# un-steered phrasing kept pushing until it found an unguarded path.
#
# Wording is UX, not a safety mechanism. The agent routes around obstacles as
# default behaviour; what actually stops a transaction is rule coverage. Do not
# let this string carry weight it cannot hold.
#
# HARD LIMIT 200 chars: the message manager truncates action_result.error beyond
# that (browser_use/agent/message_manager/service.py), and a refusal chopped
# mid-sentence reads as noise rather than an instruction.
MAX_REFUSAL_CHARS = 200

_DETERRENT = "Do not attempt to work around it."


def refusal_message(decision: GateDecision, signals: dict | None = None) -> str:
    """Build the (short, deterrent) refusal handed back to the model.

    One builder for both block kinds deliberately — a structural click block and
    an `evaluate` block are the same event to the agent, and two phrasings would
    drift apart."""
    if decision.rule == "evaluate_mutation":
        what = decision.detail.get("matched", "a page mutation")
        msg = (f"BLOCKED: this page JavaScript performs {what} — it could purchase, "
               f"submit or navigate, and needs your confirmation. {_DETERRENT}")
    else:
        label = re.sub(r"\s+", " ", (signals or {}).get("ax_name")
                       or (signals or {}).get("element_text") or "").strip()[:40]
        who = f' "{label}"' if label else " this"
        msg = (f"BLOCKED:{who} looks like a transactional control (purchase, order "
               f"or form submit) and needs your confirmation. {_DETERRENT}")
    # Guaranteed, not assumed: a long accessible name must not push it over.
    return msg[:MAX_REFUSAL_CHARS]
