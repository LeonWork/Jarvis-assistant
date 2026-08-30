"""Two-layer AX trust check + stale-TCC-cache resilience.

Why this exists
---------------
`AccessibilityControl.available` used to mean only "the AX framework imported".
That is not the same as "AX actually works". macOS has a nasty failure mode:
after an OS update `AXIsProcessTrusted()` can keep returning True while every
real AX call is refused with `kAXErrorAPIDisabled` (-25211) or
`kAXErrorCannotComplete` (-25204), and there is *no* API to invalidate that
stale trust cache. A process that trusts the flag alone will then silently fail
every click instead of falling back to vision.

The design (from the AX-first scoping session)
----------------------------------------------
* Layer 1 — cheap: `AXIsProcessTrusted()`.
* Layer 2 — a real probe: read `AXRole` off the system-wide element and classify
  the returned `AXError`. On a healthy trusted machine this reads back
  `err == kAXErrorSuccess` with value 'AXSystemWide' (measured).
* Classification (`classify`): the stale signature is *trusted flag True* **and**
  the probe refused with APIDisabled/CannotComplete. A genuinely-absent element
  (kAXErrorNoValue / attribute-unsupported) is a different code and must NOT be
  read as a trust problem — it must not trigger degradation.
* Ladder: on the stale signature, retry the probe 3× at 5s (covers transient
  post-update warm-up). If still stale, degrade **stickily**, emit one actionable
  message, and report unusable so all targeting routes to vision automatically.
* A short TTL cache keeps per-click overhead near zero in the normal case.

Everything that touches the framework is injectable so the classification and
ladder can be tested deterministically without a real (unreproducible) stale
cache.
"""
import threading
import time

# ── AX framework import (graceful; real error codes when present) ───────────
try:
    from ApplicationServices import (
        AXUIElementCreateSystemWide,
        AXUIElementCopyAttributeValue,
        AXIsProcessTrusted,
        kAXErrorSuccess,
        kAXErrorAPIDisabled,
        kAXErrorCannotComplete,
    )
    _AX = True
except Exception:  # pragma: no cover - exercised only where pyobjc is absent
    _AX = False
    # Literal fallbacks so classify() stays meaningful (and testable) without
    # the framework. These are the documented HIServices AXError values.
    kAXErrorSuccess = 0
    kAXErrorAPIDisabled = -25211
    kAXErrorCannotComplete = -25204

_ROLE_ATTR = "AXRole"

# Trust states.
TRUSTED = "trusted"      # probe read back a value → AX is usable
UNTRUSTED = "untrusted"  # flag False → permission not granted (recoverable)
STALE = "stale"          # flag True but probe refused → the dangerous case
UNKNOWN = "unknown"      # flag True, probe failed for an unrelated reason


def classify(trusted: bool, probe_err: int) -> str:
    """Map (trusted-flag, probe AXError) to a trust state. Pure — the crux.

    A successful probe wins outright: if we can read AXRole, AX works. Otherwise
    a False flag is plainly untrusted. A True flag with an *access-refused* error
    is the stale-cache signature; a True flag with any other error (e.g. the
    element genuinely has no value) is inconclusive, NOT a trust problem.
    """
    if probe_err == kAXErrorSuccess:
        return TRUSTED
    if not trusted:
        return UNTRUSTED
    if probe_err in (kAXErrorAPIDisabled, kAXErrorCannotComplete):
        return STALE
    return UNKNOWN


_STALE_MESSAGE = (
    "Accessibility looks stale after an OS update — re-grant me in "
    "System Settings → Privacy, or restart me."
)


def _default_is_trusted() -> bool:  # pragma: no cover - needs real framework
    return bool(AXIsProcessTrusted())


def _default_probe() -> int:  # pragma: no cover - needs real framework
    """Read AXRole off the system-wide element; return only the AXError code."""
    sw = AXUIElementCreateSystemWide()
    err, _value = AXUIElementCopyAttributeValue(sw, _ROLE_ATTR, None)
    return err


class AXTrust:
    """Cached, resilient AX-usability check. Thread-safe.

    `is_usable()` is the hot path called before AX operations: it returns a
    cached verdict (TTL) so the probe isn't re-run on every click. When the cache
    is cold and the state is STALE, it runs the retry-then-degrade ladder once;
    after a sticky degrade it short-circuits to False with no further probing.
    """

    def __init__(
        self,
        *,
        is_trusted=None,
        probe=None,
        sleep=None,
        clock=None,
        message_sink=None,
        ttl: float = 45.0,
        retries: int = 3,
        retry_interval: float = 5.0,
    ):
        self._is_trusted = is_trusted or _default_is_trusted
        self._probe = probe or _default_probe
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._sink = message_sink
        self._ttl = ttl
        self._retries = retries
        self._retry_interval = retry_interval

        self._lock = threading.Lock()
        self._cached: bool | None = None
        self._cached_at = 0.0
        self._degraded = False   # sticky once stale survives the retries
        self._warned = False     # one-time actionable message guard

    # ── introspection ──────────────────────────────────────────────────────

    def state(self) -> str:
        """One classification pass (no ladder). Handy for diagnostics/tests."""
        return classify(self._is_trusted(), self._probe())

    @property
    def degraded(self) -> bool:
        return self._degraded

    # ── hot path ────────────────────────────────────────────────────────────

    def is_usable(self) -> bool:
        with self._lock:
            if self._degraded:
                return False
            now = self._clock()
            if self._cached is not None and (now - self._cached_at) < self._ttl:
                return self._cached
            result = self._evaluate()
            self._cached = result
            self._cached_at = now
            return result

    def _evaluate(self) -> bool:
        st = classify(self._is_trusted(), self._probe())
        if st in (TRUSTED, UNKNOWN):
            # UNKNOWN = framework works, permission granted, probe inconclusive:
            # let the real AX call try and fall back to vision per-call rather
            # than disabling everything.
            return True
        if st == UNTRUSTED:
            # Not sticky: the TTL window re-checks so granting permission recovers.
            return False
        # STALE → the ladder.
        return self._ladder()

    def _ladder(self) -> bool:
        for _ in range(self._retries):
            self._sleep(self._retry_interval)
            if classify(self._is_trusted(), self._probe()) == TRUSTED:
                return True
        # Still stale after retries → degrade stickily + warn once.
        self._degraded = True
        self._warn_once()
        return False

    def _warn_once(self):
        if self._warned:
            return
        self._warned = True
        if self._sink:
            try:
                self._sink(_STALE_MESSAGE)
            except Exception:
                pass

    # ── test / restart support ──────────────────────────────────────────────

    def reset(self):
        """Drop the cache + degrade flag (a real recovery needs a restart)."""
        with self._lock:
            self._cached = None
            self._cached_at = 0.0
            self._degraded = False
            self._warned = False
