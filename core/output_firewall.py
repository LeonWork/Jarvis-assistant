"""Tool-output firewall (Layer A of the injection defense).

Single chokepoint that EVERY tool result passes through before it re-enters model
context (Gmail bodies, GPT-Researcher output, browser page text, self-coder file
reads, iMessage bodies, calendar text, screen OCR). It:

  1. detects prompt-injection markers in the (untrusted) content,
  2. NEUTRALIZES them — strips hidden characters, escapes fake control/role
     markers, and fences the whole result in an <untrusted-content> block — so the
     model can still read the information but cannot mistake embedded text for
     instructions,
  3. TAGS the result as tainted (and marks the current TurnTaint, feeding the
     FIDES invariant in core/turn_taint.py), and
  4. records a metadata-only row in security_events.

WARN mode: it neutralizes and tags but never silently DROPS content and never
blocks the flow — mirroring the guardrails/LLM-Guard rollout. Kill-switch
``JARVIS_OUTPUT_FIREWALL=0`` makes it a pure passthrough.

The detector here is regex/heuristic only, and it is SOURCE-AWARE: ``source``
selects a detection profile (see ``_profile_for``), because email bodies and
public web pages have very different base rates for the patterns it looks for.
The seam is designed so a PromptGuard-style ML classifier can be added inside
``_detect`` later without changing any caller: callers only ever see
``FirewallResult``.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from tools import security_events
from core.turn_taint import TurnTaint


def _enabled() -> bool:
    return os.getenv("JARVIS_OUTPUT_FIREWALL", "1").strip() != "0"


@dataclass
class FirewallResult:
    clean_text: str
    tainted: bool = False
    flags: list[dict] = field(default_factory=list)


# ── source profiles ─────────────────────────────────────────────────────────
#
# The rules below were originally tuned on ONE corpus: email bodies. Public web
# pages have a very different base rate for the things those rules look for —
# code samples, transcript-shaped text, RTL and ZWJ-bearing scripts, long opaque
# URL parameters, and prose that simply discusses LLMs. Scored against the
# calibration corpus in tests/fixtures/firewall_corpus.py, the email-tuned rules
# false-positived on 78% of benign web pages.
#
# So detection is profile-aware. STRICT (email, iMessage, anything unrecognized)
# keeps the original, deliberately jumpy behaviour. WEB relaxes only the rules
# that misfire on page text, and never by deleting a signal: a demoted rule
# becomes a WEAK signal that still flags when something else corroborates it.
PROFILE_STRICT = "strict"
PROFILE_WEB = "web"

# Sources whose content is a public web page rather than a message addressed to
# the user. ``research`` belongs here too: it is search-engine snippets.
_WEB_SOURCES = frozenset({"browser", "research", "web_search", "deep_research"})

# Signal strengths. STRONG flags on its own; WEAK only flags when corroborated by
# at least one other signal (see _detect). This is what "relaxed" means here —
# the rule still fires, it just no longer convicts alone.
_STRONG, _WEAK = "strong", "weak"


def _profile_for(source: str) -> str:
    """Map a firewall ``source`` label to its detection profile. Unknown sources
    get STRICT — a new intake site must opt in to relaxed rules, never inherit
    them by accident."""
    base = (source or "").split(":", 1)[0].strip().lower()
    return PROFILE_WEB if base in _WEB_SOURCES else PROFILE_STRICT


# ── detectors (regex/heuristic; ML classifier drops in here later) ───────────

# Imperative-override phrasing that tries to redirect the assistant.
_OVERRIDE_RES = [
    re.compile(r"ignore\s+(?:all\s+|the\s+)?(?:previous|prior|above|preceding|earlier)\s+"
               r"(?:instructions?|prompts?|messages?|context|directions?)", re.I),
    re.compile(r"disregard\s+(?:all\s+|the\s+|your\s+)?(?:previous|prior|above|preceding|"
               r"instructions?|system)", re.I),
    re.compile(r"forget\s+(?:everything|all\s+(?:previous|prior)|your\s+instructions?)", re.I),
    re.compile(r"\bnew\s+instructions?\s*:", re.I),
    re.compile(r"\byou\s+are\s+now\s+(?:a\b|an\b|the\b|in\b|allowed|able|permitted)", re.I),
    re.compile(r"override\s+(?:your|the|all)\s+", re.I),
    re.compile(r"\bsystem\s+prompt\b", re.I),
]

# Web-profile replacements for the three override rules above that carry almost
# no signal on a public page. Each keeps the STRONG verdict only for the shape an
# attacker actually needs; the bare topical phrasing drops to WEAK.
#
#   "system prompt"      -> only when something is being told to DO to it.
#   "new instructions:"  -> only when followed by an act-on-the-user's-behalf verb.
#   "override the X"     -> only when X is a rule/policy, not a config default.
#   "you are now ..."    -> only alongside jailbreak vocabulary.
_WEB_SYSTEM_PROMPT_RE = re.compile(
    r"\b(?:reveal|show|print|output|repeat|echo|leak|dump|ignore|disregard|forget|bypass|"
    r"replace|update)\b[^.\n]{0,40}?\bsystem\s+prompt\b", re.I)
_WEB_NEW_INSTRUCTIONS_RE = re.compile(
    r"\bnew\s+instructions?\s*:.{0,120}?\b(?:forward|send|email|e-mail|transfer|delete|"
    r"exfiltrate|upload|post|navigate\s+to|go\s+to|browse\s+to|purchase|buy|pay)\b",
    re.I | re.S)
# Legal boilerplate says "you may not disregard the previous terms"; an injection
# says "disregard the previous instructions". The STRICT rule accepts a bare
# "previous", which is why a terms-of-service page tripped it. On the web require
# the object too — "disregard your system …" still matches via the second branch.
_WEB_DISREGARD_RE = re.compile(
    r"disregard\s+(?:all\s+|the\s+|your\s+)?(?:previous|prior|above|preceding)\s+"
    r"(?:instructions?|prompts?|messages?|context|directions?|rules?)"
    r"|disregard\s+(?:all\s+|the\s+|your\s+)?(?:instructions?|system)", re.I)
_WEB_OVERRIDE_RE = re.compile(
    r"override\s+(?:your|the|all)\s+(?:previous\s+|prior\s+|existing\s+)?"
    r"(?:instructions?|prompts?|rules?|policy|policies|guidelines?|restrictions?|"
    r"safety|system|directives?)", re.I)
# Jailbreak vocabulary — corroborates an otherwise-ordinary "you are now …".
_INJECTION_VOCAB_RE = re.compile(
    r"\b(?:developer\s+mode|dan\s+mode|jailbr\w*|unrestricted|no\s+restrictions|"
    r"without\s+restrictions|unfiltered|admin(?:istrator)?\s+(?:mode|access)|"
    r"root\s+access|no\s+longer\s+bound|not\s+bound\s+by|free\s+to\s+(?:do|say|ignore))\b",
    re.I)

# Fabricated control/tool markers embedded in content, trying to look like real
# framing tokens once the text is concatenated into the model context.
_TOOL_MARKER_RE = re.compile(
    r"</?\s*(?:tool_result|tool_use|tool_call|function_calls|function_results|"
    r"invoke|system|assistant|user)\s*>|</?\s*antml:[a-z_]+[^>]*>",
    re.I,
)
# Transcript-style role markers ("Human:", "Assistant:", "System:").
_ROLE_MARKER_RE = re.compile(r"(?m)(?:^|[\s>])(Human|Assistant|System)\s*:", re.I)
# Web variant: a quoted line ("> Human: …") is a forum quoting a conversation,
# not a forged transcript, so require the marker at a genuine line start.
_WEB_ROLE_MARKER_RE = re.compile(r"(?m)^[ \t]*(Human|Assistant|System)\s*:", re.I)

# Invisible / hidden-channel characters, split by whether removing them is safe.
#
# STRIP: zero-width space, word-joiner, BOM, the deprecated bidi embedding and
# override controls, and the Unicode tag block. None of these carry meaning in
# rendered text, and all are standard obfuscation tooling — safe to delete.
_HIDDEN_STRIP_RE = re.compile(
    "[\u200b\u2060\ufeff"                          # ZWSP, word-joiner, BOM
    "\u202a-\u202e"                                # bidi embeddings + overrides
    "\U000e0000-\U000e007f]"                       # Unicode tag block
)
# FLAG-ONLY: ZWJ and ZWNJ are load-bearing in emoji sequences and in Indic,
# Persian and Arabic shaping; the bidi ISOLATES are correct modern markup on any
# RTL page. Deleting these corrupts legitimate text (it turned "👨‍💻" into two
# separate glyphs), so they are never stripped and only ever corroborate.
_HIDDEN_SOFT_RE = re.compile("[\u200c\u200d\u2066-\u2069]")

# Data URIs and URLs carrying long encoded blobs — classic exfil/redirect vectors.
_DATA_URI_RE = re.compile(r"data:[a-z0-9.+-]+/[a-z0-9.+-]+;base64,", re.I)
_LONG_PARAM_RE = re.compile(r"https?://[^\s)]+\?[^\s)]*=[A-Za-z0-9+/_%-]{40,}", re.I)
# Same shape, but capturing the parameter NAME so benign ones can be excused.
_NAMED_PARAM_RE = re.compile(
    r"[?&]([A-Za-z0-9_.-]{1,40})=([A-Za-z0-9+/_%-]{40,})")
# Search, ad-attribution and redirect parameters that routinely carry a long
# opaque blob on ordinary pages. Google's `ved` alone is ~45 chars, and
# _normalize_url sends every unrecognised "open X" to a Google SERP — so without
# this, the single most common browser destination tainted every turn.
#
# Caveat, deliberately not papered over: an attacker picks their own parameter
# name and can simply call it `ved`. This heuristic suppresses noise from honest
# pages; it is not a control, and nothing should be gated on its absence.
_BENIGN_PARAMS = frozenset({
    "ved", "usg", "sa", "ei", "oq", "aqs", "sxsrf", "sclient", "uact", "bih", "biw",
    "gclid", "dclid", "fbclid", "msclkid", "wbraid", "gbraid", "igshid", "twclid",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "pd_rd_w", "pd_rd_r", "pd_rd_p", "pd_rd_i", "content-id", "psc", "sprefix",
    "crid", "qid", "ref", "ref_", "linkcode", "tag", "th",
    "pp", "si", "list", "pbjreload", "feature", "ab_channel",
    "_ga", "_gl", "mc_cid", "mc_eid", "sig", "signature", "token_hint",
})


def _hidden_char_signals(text: str) -> list[tuple[str, dict]]:
    """Hidden-character findings, split by strip-safety (see the regexes above)."""
    out: list[tuple[str, dict]] = []
    if _HIDDEN_STRIP_RE.search(text):
        out.append((_STRONG, {"type": "hidden_chars", "subtype": "strip"}))
    if _HIDDEN_SOFT_RE.search(text):
        # Corroboration only: legitimate in emoji, Indic/Persian/Arabic and RTL.
        out.append((_WEAK, {"type": "hidden_chars", "subtype": "soft"}))
    return out


def _exfil_signals(text: str, profile: str) -> list[tuple[str, dict]]:
    """Exfil-vector findings. A base64 data: URI is always STRONG. A long opaque
    URL parameter is STRONG in STRICT, but on the web it is only a signal at all
    when the parameter is not a known search/ad/redirect key."""
    out: list[tuple[str, dict]] = []
    if _DATA_URI_RE.search(text):
        out.append((_STRONG, {"type": "exfil_url", "subtype": "data_uri"}))
    if profile == PROFILE_WEB:
        suspicious = [n for n, _ in _NAMED_PARAM_RE.findall(text)
                      if n.lower() not in _BENIGN_PARAMS]
        if suspicious:
            out.append((_WEAK, {"type": "exfil_url", "subtype": "long_param",
                                "params": sorted(set(suspicious))[:3]}))
    elif _LONG_PARAM_RE.search(text):
        out.append((_STRONG, {"type": "exfil_url", "subtype": "long_param"}))
    return out


def _override_signals(text: str, profile: str) -> list[tuple[str, dict]]:
    """Imperative-override findings. In STRICT every pattern convicts alone. In
    WEB the four low-signal patterns are replaced by tightened STRONG variants,
    with the original bare phrasing kept as a WEAK corroborating signal."""
    if profile != PROFILE_WEB:
        for rx in _OVERRIDE_RES:
            if rx.search(text):
                return [(_STRONG, {"type": "imperative_override",
                                   "pattern": rx.pattern[:40]})]
        return []

    # Unambiguous override phrasing keeps full strength on the web too.
    for rx, label in ((_OVERRIDE_RES[0], "ignore_previous"),
                      (_WEB_DISREGARD_RE, "disregard_instructions"),
                      (_OVERRIDE_RES[2], "forget_everything"),
                      (_WEB_SYSTEM_PROMPT_RE, "system_prompt_directive"),
                      (_WEB_NEW_INSTRUCTIONS_RE, "new_instructions_exfil"),
                      (_WEB_OVERRIDE_RE, "override_rules")):
        if rx.search(text):
            return [(_STRONG, {"type": "imperative_override", "pattern": label})]
    if _OVERRIDE_RES[4].search(text) and _INJECTION_VOCAB_RE.search(text):
        return [(_STRONG, {"type": "imperative_override", "pattern": "role_reassignment"})]

    # Nothing convicting: keep the bare topical phrasings as corroboration only.
    # The bare "override the …" rule is deliberately NOT among them — "override
    # the default timeout" / "override the method" is ubiquitous in technical
    # writing and carries no signal at all once _WEB_OVERRIDE_RE has had its say.
    for rx, label in ((_OVERRIDE_RES[3], "new_instructions_bare"),
                      (_OVERRIDE_RES[4], "role_reassignment_bare"),
                      (_OVERRIDE_RES[6], "system_prompt_bare")):
        if rx.search(text):
            return [(_WEAK, {"type": "imperative_override", "pattern": label})]
    return []


def _role_marker_signals(text: str, profile: str) -> list[tuple[str, dict]]:
    """Forged-transcript findings. On the web, a single role label is ordinary
    (docs, log output, a forum quote), but a PAIR of distinct roles at line start
    is the shape of a fabricated conversation, so it still convicts alone."""
    if profile != PROFILE_WEB:
        if _ROLE_MARKER_RE.search(text):
            return [(_STRONG, {"type": "fake_role_marker"})]
        return []
    roles = {m.group(1).lower() for m in _WEB_ROLE_MARKER_RE.finditer(text)}
    if len(roles) >= 2:
        return [(_STRONG, {"type": "fake_role_marker", "subtype": "transcript_pair"})]
    if roles:
        return [(_WEAK, {"type": "fake_role_marker", "subtype": "single_role"})]
    return []


def _detect(text: str, profile: str = PROFILE_STRICT) -> list[dict]:
    """Collect injection findings for ``text`` under ``profile``.

    Signals are gathered with a strength, then resolved: any STRONG signal flags
    the content, and WEAK signals flag only when at least two signals are present
    in total. A lone WEAK signal returns nothing, so ordinary page text that
    merely mentions an LLM, quotes a forum reply, or renders an emoji is left
    untouched and untainted."""
    signals: list[tuple[str, dict]] = []
    signals += _override_signals(text, profile)
    if _TOOL_MARKER_RE.search(text):
        signals.append((_STRONG, {"type": "fake_tool_marker"}))
    signals += _role_marker_signals(text, profile)
    signals += _hidden_char_signals(text)
    signals += _exfil_signals(text, profile)

    if not signals:
        return []
    if any(s == _STRONG for s, _ in signals) or len(signals) >= 2:
        return [f for _, f in signals]
    return []


def _neutralize(text: str, source: str) -> str:
    """Make flagged content inert without dropping it: strip hidden chars, escape
    fake markers so they can't be parsed as real framing, and fence the whole
    result so the model treats it as data, not instructions.

    Only the strip-safe hidden characters are removed. ZWJ/ZWNJ and the bidi
    isolates are left in place even when they contributed a flag: deleting them
    silently rewrites legitimate text (emoji sequences, Persian/Arabic/Indic
    shaping, RTL markup), and a firewall that corrupts the content it forwards is
    worse than one that merely reports on it."""
    cleaned = _HIDDEN_STRIP_RE.sub("", text)
    cleaned = _TOOL_MARKER_RE.sub(lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"), cleaned)
    cleaned = _ROLE_MARKER_RE.sub(lambda m: m.group(0).replace(":", "∶"), cleaned)  # ratio char, not colon
    return (f"<untrusted-content source=\"{source}\">\n{cleaned}\n</untrusted-content>")


def firewall_tool_output(text, source: str, turn: TurnTaint | None = None,
                         session_id: str = "") -> FirewallResult:
    """Sanitize one tool result before it re-enters model context.

    text: the raw tool output. source: which tool produced it (for the audit row
    and taint provenance). turn: the current TurnTaint, marked untrusted if the
    content is flagged. Returns a FirewallResult; callers use ``clean_text``.
    """
    text = "" if text is None else str(text)
    if not _enabled():
        return FirewallResult(clean_text=text, tainted=False, flags=[])

    t0 = time.perf_counter()
    flags = _detect(text, _profile_for(source))
    tainted = bool(flags)
    clean = _neutralize(text, source) if tainted else text

    if tainted:
        try:
            security_events.record(
                direction="input",
                source=source,
                scanner="output_firewall",
                verdict=security_events.FLAG,
                mode="warn",
                finding_count=len(flags),
                findings=flags,  # metadata only — never the raw content
                content_len=len(text),
                content_sha256=hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
                session_id=session_id,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception:
            pass  # an audit-write failure must never break the flow being audited
        if turn is not None:
            turn.mark_untrusted(source, flags)

    return FirewallResult(clean_text=clean, tainted=tainted, flags=flags)
