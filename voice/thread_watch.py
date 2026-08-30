"""Guarded threads + liveness heartbeat for the voice pipeline.

Written after the 2026-07-24 hang, where the assistant went silently deaf and
the logs offered nothing to go on: no traceback, no last-known-good marker, just
an abrupt end to voice activity in a process that was still alive at ~3.4% CPU.
Diagnosing it meant checking CPU by hand, watching the OS mic meter, and
grepping an empty error log. This module exists so that never costs that again.

Two pieces:

  • spawn(name, target) — a daemon thread whose unhandled exceptions are LOGGED
    with a full traceback instead of vanishing. A bare threading.Thread that
    dies mid-flight leaves no trace in this app's logs, and a dead pipeline
    thread is indistinguishable from an idle one.

  • Heartbeat — each critical thread calls beat() as it works; a monitor logs a
    periodic "alive" line and, more usefully, shouts the moment a thread stops
    beating. A future hang shows up as a log line at the time it happens rather
    than as silence someone has to notice.

Both are deliberately dependency-free and cheap: beat() is a dict store on the
hot path (~31 calls/sec per thread), which is GIL-atomic and needs no lock.
"""

from __future__ import annotations

import threading
import time
import traceback


def spawn(name: str, target, *args, log=print, **kwargs) -> threading.Thread:
    """Start a daemon thread that reports its own death.

    Returns the started thread. Exceptions are logged, not re-raised — the point
    is visibility, not changing failure behaviour.
    """
    def _run():
        try:
            target(*args, **kwargs)
        except BaseException as e:  # noqa: BLE001 - the whole point is catching all
            log(f"[ERR THREAD] {name} DIED: {e!r}")
            log(traceback.format_exc())
        else:
            log(f"[DBG THREAD] {name} exited")

    t = threading.Thread(target=_run, name=name, daemon=True)
    t.start()
    return t


class Heartbeat:
    """Liveness tracker for a set of named threads.

    Usage:
        hb = Heartbeat(interval=60.0, stall_after=15.0)
        hb.start()
        ...
        hb.beat("capture")      # from inside the capture loop
    """

    def __init__(self, interval: float = 60.0, stall_after: float = 15.0,
                 log=print):
        self.interval = interval
        self.stall_after = stall_after
        self.log = log
        self._last: dict[str, float] = {}
        self._counts: dict[str, int] = {}
        self._stalled: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ── hot path ─────────────────────────────────────────────
    def beat(self, name: str):
        self._last[name] = time.monotonic()
        self._counts[name] = self._counts.get(name, 0) + 1

    def register(self, name: str):
        """Declare a thread up front so a never-started one is still reported."""
        self._last.setdefault(name, time.monotonic())
        self._counts.setdefault(name, 0)

    # ── monitor ──────────────────────────────────────────────
    def snapshot(self) -> dict[str, float]:
        """Seconds since each tracked thread last beat."""
        now = time.monotonic()
        return {n: now - t for n, t in self._last.items()}

    def _check(self):
        ages = self.snapshot()
        for name, age in sorted(ages.items()):
            if age > self.stall_after:
                if name not in self._stalled:
                    self._stalled.add(name)
                    self.log(f"[WARN HEARTBEAT] {name} has not ticked for "
                             f"{age:.1f}s (last of {self._counts.get(name, 0)} "
                             f"ticks) — pipeline thread may be blocked")
            elif name in self._stalled:
                self._stalled.discard(name)
                self.log(f"[HEARTBEAT] {name} recovered — ticking again")

    def _loop(self):
        last_report = time.monotonic()  # not 0.0 — that fires a report instantly
        while not self._stop.is_set():
            self._stop.wait(1.0)
            if self._stop.is_set():
                break
            self._check()
            now = time.monotonic()
            if now - last_report >= self.interval:
                last_report = now
                ages = self.snapshot()
                parts = [f"{n} {a * 1000:.0f}ms ago" for n, a in sorted(ages.items())]
                self.log(f"[HEARTBEAT] {', '.join(parts) or 'nothing registered'}")

    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="heartbeat",
                                        daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread = None
