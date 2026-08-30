"""
Shared safety lists + predicates for Mac on-screen control.

Single source of truth for the two screen-control loops (vision_control.py and
computer_use_control.py) so they cannot drift apart. They had already drifted:
vision_control listed "confirm order" while computer_use_control listed a bare
"confirm" — meaning identical on-screen actions were gated differently depending
on which controller happened to be active. Everything safety-related now lives
here; both controllers import it.
"""

# Contexts we never auto-touch without an explicit approval phrase in the command.
BLOCKED_CONTEXTS = [
    "system settings", "system preferences", "system pref",
    "keychain", "privacy & security", "privacy and security",
]

FINANCIAL = [
    "bank", "banking", "paypal", "venmo", "coinbase", "binance", "wallet",
    "credit card", "debit card", "wire transfer", "e-transfer", "etransfer",
    "wealthsimple", "robinhood", "stripe dashboard", "chequing", "savings account",
]

APPROVAL_PHRASES = [
    "i approve", "yes do it", "go ahead anyway", "i authorize",
    "do it on my", "you have my permission", "approved",
]

# Irreversible / state-changing actions → require a fresh confirmation mid-task.
# Reconciled union of the two controllers' previously-drifted lists.
#
# Drift resolution — bare "confirm" was dropped (computer_use_control had it,
# vision_control did not): as a substring it over-matches benign UI — "Confirm
# password", "Confirm email address", cookie-banner "Confirm" — and that
# over-gating gets worse now that computer_use_control reads actual button LABELS
# on screen, where a lone "Confirm" button would pause every time. The genuinely
# destructive confirm intents are enumerated explicitly instead ("confirm order"
# / "confirm purchase" / "confirm payment"), which read as real button text
# without the false-positive blast radius of the bare word.
DESTRUCTIVE = [
    "send", "buy", "purchase", "pay", "checkout", "place order",
    "confirm order", "confirm purchase", "confirm payment",
    "delete", "remove", "submit", "post", "publish", "transfer", "book", "reserve",
]


import re as _re

# Filler articles/determiners stripped before matching so a spoken/on-screen
# phrase like "place the order" or "confirm the purchase" still hits the
# enumerated "place order" / "confirm purchase" terms. Without this, inserting
# "the"/"a"/"my" between the verb and noun was a silent gating hole — a
# destructive button that read as benign (confirmed: is_destructive("place the
# order") was False while "place order" was True). Stripping only collapses these
# words to spaces, so it can never create a NEW match for a single-word term.
_FILLER_RE = _re.compile(r"\b(?:the|a|an|this|that|my|your|our)\b")


def is_destructive(text: str) -> bool:
    """True if `text` mentions an irreversible / state-changing action.

    Matches against both the raw text and an article-normalized form so multi-
    word terms ("place order", "confirm purchase") still fire when a determiner
    is spoken in the middle ("place the order", "confirm my purchase")."""
    low = (text or "").lower()
    if any(w in low for w in DESTRUCTIVE):
        return True
    normalized = _re.sub(r"\s+", " ", _FILLER_RE.sub(" ", low)).strip()
    return any(w in normalized for w in DESTRUCTIVE)


def safety_block(task: str) -> str | None:
    """Refuse System-Settings / financial contexts unless the command carries an
    explicit approval phrase. Returns a refusal string to speak, or None to
    proceed. Shared by both screen-control loops so the refusal wording and the
    gated contexts stay identical."""
    low = (task or "").lower()
    if any(p in low for p in APPROVAL_PHRASES):
        return None
    for term in BLOCKED_CONTEXTS:
        if term in low:
            return (
                "I won't touch System Settings without explicit approval. "
                "Say it again with 'I approve' to proceed."
            )
    for term in FINANCIAL:
        if term in low:
            return (
                f"That looks financial ('{term}'). I won't act on banking or "
                "payment screens unless you say 'I approve'."
            )
    return None
