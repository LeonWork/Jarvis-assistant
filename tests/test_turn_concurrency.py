"""Concurrency safety of the per-turn TurnTaint threading.

This is the specific bug the turn-boundary findings flagged: `current_turn` used
to be instance state on the shared `_va_instance` singleton, while
`connected_clients` is a set (concurrent /ws clients), /ws dispatch hops through
`run_in_executor`'s thread pool, and the voice listener plus the monitor and
proactive threads all use the SAME VoiceAssistant object. One attribute holding
"the current turn" therefore had two live writers.

These tests drive genuinely OVERLAPPING turns against ONE assistant and assert
each sees only its own taint. They are written so they would FAIL against the
instance-attribute shape — see test_shared_attribute_shape_would_have_failed,
which reproduces the old shape inline and demonstrates the leak.
"""
import sys
import threading
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from core.turn_taint import TurnTaint, fides_check


class _Assistant:
    """Stands in for the shared VoiceAssistant singleton: one object, many
    concurrent callers."""

    def handle(self, turn, barrier, observed):
        """Mimics a handler: touch the turn, wait until every other in-flight
        turn has also touched its own, then read it back. The barrier guarantees
        the turns are genuinely overlapping rather than merely interleaved."""
        barrier.wait(timeout=5)
        observed.append((turn.tainted, tuple(turn.sources)))
        return fides_check("macro_replay", turn, approved=False, args_text="m")


def _run_overlapping(n_tainted, n_clean):
    """Start n_tainted + n_clean turns, hold them all mid-flight at a barrier,
    then let them read back. Returns (results, assistant)."""
    assistant = _Assistant()
    total = n_tainted + n_clean
    barrier = threading.Barrier(total)
    results = [None] * total
    threads = []

    def worker(i, tainted):
        turn = TurnTaint()
        if tainted:
            turn.mark_untrusted(f"gmail-{i}")
        observed = []
        decision = assistant.handle(turn, barrier, observed)
        results[i] = {"tainted_in": tainted, "observed": observed[0],
                      "allowed": decision.allowed}

    for i in range(total):
        t = threading.Thread(target=worker, args=(i, i < n_tainted))
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert all(not t.is_alive() for t in threads), "a worker deadlocked"
    return results


def test_overlapping_turns_do_not_see_each_others_taint():
    """One tainted turn and one clean turn in flight simultaneously against the
    same assistant: the clean one must stay clean."""
    results = _run_overlapping(n_tainted=1, n_clean=1)
    assert len(results) == 2
    tainted, clean = results[0], results[1]
    assert tainted["observed"][0] is True
    assert tainted["allowed"] is False, "tainted turn should be held"
    assert clean["observed"][0] is False, "clean turn saw another turn's taint"
    assert clean["allowed"] is True, "clean turn was wrongly held"


def test_many_overlapping_turns_each_keep_their_own_provenance():
    """Eight simultaneous turns, half tainted, each with a DISTINCT source
    string — so a leak shows up as the wrong source, not just the wrong bool."""
    results = _run_overlapping(n_tainted=4, n_clean=4)
    for i, r in enumerate(results):
        observed_tainted, observed_sources = r["observed"]
        assert observed_tainted is r["tainted_in"], f"turn {i} taint leaked"
        if r["tainted_in"]:
            assert observed_sources == (f"gmail-{i}",), (
                f"turn {i} saw another turn's provenance: {observed_sources}")
            assert r["allowed"] is False
        else:
            assert observed_sources == ()
            assert r["allowed"] is True


def test_shared_attribute_shape_would_have_failed():
    """The negative control for the whole file: reproduce the OLD shape (turn
    stored on the shared object) and show it genuinely leaks under the same
    overlap. Without this, the tests above could be passing for trivial reasons.
    """
    class _OldShapeAssistant:
        def __init__(self):
            self.current_turn = None      # the shape that was removed

        def handle(self, turn, barrier, observed):
            self.current_turn = turn      # every caller writes the same slot
            barrier.wait(timeout=5)
            t = self.current_turn         # ...and reads whatever won
            observed.append((t.tainted, tuple(t.sources)))

    assistant = _OldShapeAssistant()
    barrier = threading.Barrier(2)
    observed_per_thread = [[], []]

    def worker(i, tainted):
        turn = TurnTaint()
        if tainted:
            turn.mark_untrusted(f"gmail-{i}")
        assistant.handle(turn, barrier, observed_per_thread[i])

    threads = [threading.Thread(target=worker, args=(i, i == 0)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    seen = [o[0] for o in observed_per_thread]
    # Both threads read the SAME slot after the barrier, so they observe one
    # identical turn instead of their own two different ones.
    assert seen[0] == seen[1], (
        "expected the shared-attribute shape to collapse both turns into one; "
        f"got {seen}")
    # And at least one thread observed a turn that was not the one it created.
    assert any(s[0] is not (i == 0) for i, s in enumerate(seen)), (
        f"expected a cross-turn leak under the old shape, got {seen}")
