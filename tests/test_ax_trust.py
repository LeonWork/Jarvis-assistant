"""P1 — AX trust check + stale-TCC-cache resilience (tools/ax_trust.py).

The dangerous macOS failure mode: after an OS update AXIsProcessTrusted() can
still report True while every real AX call fails with kAXErrorAPIDisabled or
kAXErrorCannotComplete, and there is no API to invalidate that stale cache. A
cheap trusted-flag check alone therefore can't tell "healthy" from "stale".

These tests pin the classification logic (the trickiest part) deterministically
via injected AXError codes, plus the retry-then-degrade ladder via an injected
sleep/clock — a real stale-cache state can't be safely induced on demand. The
one path exercised against the real machine (normal-trusted) is a live check in
the session report, not here.
"""
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

import tools.ax_trust as axt
from tools.ax_trust import (
    AXTrust,
    classify,
    TRUSTED,
    UNTRUSTED,
    STALE,
    UNKNOWN,
)

# The real AXError codes (mirrored so tests don't depend on framework import).
ERR_SUCCESS = 0
ERR_API_DISABLED = -25211
ERR_CANNOT_COMPLETE = -25204
ERR_NO_VALUE = -25212
ERR_ATTR_UNSUPPORTED = -25205


# ── classification: the crux ───────────────────────────────────────────────

def test_probe_success_is_trusted_regardless_of_flag():
    # If we can actually read AXRole, we are usable no matter what the flag says.
    assert classify(True, ERR_SUCCESS) == TRUSTED
    assert classify(False, ERR_SUCCESS) == TRUSTED


def test_flag_false_is_untrusted():
    assert classify(False, ERR_CANNOT_COMPLETE) == UNTRUSTED
    assert classify(False, ERR_API_DISABLED) == UNTRUSTED


def test_stale_cache_signature_is_trusted_flag_plus_disabled_probe():
    # THE signature: flag says trusted but the probe is refused.
    assert classify(True, ERR_API_DISABLED) == STALE
    assert classify(True, ERR_CANNOT_COMPLETE) == STALE


def test_genuinely_absent_element_is_not_a_trust_problem():
    # trusted flag + an unrelated code (no-value / unsupported) must NOT be read
    # as a stale cache — it must not trigger the degrade path.
    assert classify(True, ERR_NO_VALUE) == UNKNOWN
    assert classify(True, ERR_ATTR_UNSUPPORTED) == UNKNOWN


# ── is_usable: normal-trusted, cache, untrusted ────────────────────────────

def _trust(probe_seq, *, trusted=True, ttl=45.0, retries=3, interval=5.0):
    """Build an AXTrust with injected probe results + a fake clock/sleep."""
    seq = list(probe_seq)
    calls = {"probe": 0, "sleep": [], "warn": []}
    clock = {"t": 1000.0}

    def probe():
        i = min(calls["probe"], len(seq) - 1)
        calls["probe"] += 1
        return seq[i]

    def sleep(s):
        calls["sleep"].append(s)
        clock["t"] += s  # advancing the clock during sleeps is realistic

    t = AXTrust(
        is_trusted=lambda: trusted,
        probe=probe,
        sleep=sleep,
        clock=lambda: clock["t"],
        message_sink=lambda m: calls["warn"].append(m),
        ttl=ttl,
        retries=retries,
        retry_interval=interval,
    )
    return t, calls, clock


def test_normal_trusted_is_usable_and_caches_the_probe():
    t, calls, _ = _trust([ERR_SUCCESS])
    assert t.is_usable() is True
    assert t.is_usable() is True
    # Second call inside TTL must reuse the cache, not re-probe.
    assert calls["probe"] == 1
    assert calls["sleep"] == []  # never entered the ladder


def test_untrusted_is_not_usable_and_is_not_sticky():
    # Not granted yet → route to vision, but recover on the next TTL window once
    # the user grants (no permanent degrade).
    t, calls, clock = _trust([ERR_CANNOT_COMPLETE, ERR_SUCCESS], trusted=False)
    assert t.is_usable() is False
    clock["t"] += 100.0  # past the 45s TTL
    # Now the user has granted: flag flips to trusted + probe succeeds.
    t._is_trusted = lambda: True
    assert t.is_usable() is True
    assert calls["warn"] == []  # untrusted never emits the stale-cache warning


def test_absent_element_is_usable_and_never_enters_the_ladder():
    t, calls, _ = _trust([ERR_NO_VALUE])
    assert t.is_usable() is True  # UNKNOWN → let per-call vision fallback handle it
    assert calls["sleep"] == []
    assert calls["warn"] == []


# ── the retry-then-degrade ladder ──────────────────────────────────────────

def test_stale_signature_retries_then_degrades_with_one_time_message():
    # Probe stays refused forever while the flag says trusted → 3 retries @ 5s,
    # then a sticky degrade + exactly one actionable message.
    t, calls, _ = _trust([ERR_API_DISABLED], retries=3, interval=5.0)
    assert t.is_usable() is False
    assert calls["sleep"] == [5.0, 5.0, 5.0]
    assert len(calls["warn"]) == 1
    assert "stale" in calls["warn"][0].lower()

    # Sticky: further calls short-circuit to False, no new probes, no new message.
    probes_after = calls["probe"]
    assert t.is_usable() is False
    assert calls["probe"] == probes_after   # no re-probe once degraded
    assert len(calls["warn"]) == 1          # message stays one-time


def test_stale_that_recovers_during_retries_is_usable_and_silent():
    # First probe refused, but a retry succeeds (transient post-update warm-up).
    t, calls, _ = _trust([ERR_API_DISABLED, ERR_SUCCESS], retries=3, interval=5.0)
    assert t.is_usable() is True
    assert calls["sleep"] == [5.0]   # recovered on the first retry
    assert calls["warn"] == []       # no degrade, no warning
    assert t.is_usable() is True     # cached healthy


# ── AccessibilityControl integration: available reflects trust ─────────────

def test_accessibility_control_available_follows_trust_checker():
    import tools.accessibility_control as acmod
    if not acmod._AX:
        pytest.skip("AX framework not importable in this environment")
    ac = acmod.AccessibilityControl()

    # Force a degraded trust checker → available must report False so all
    # targeting transparently routes to the vision fallback.
    stale, _, _ = _trust([ERR_API_DISABLED], retries=0)
    assert stale.is_usable() is False
    ac._trust = stale
    assert ac.available is False

    # A healthy checker → available True (framework present + probe OK).
    ok, _, _ = _trust([ERR_SUCCESS])
    ac._trust = ok
    assert ac.available is True
