# AX hit-test spike — can capture enrich clicks synchronously?

**Item 17, Piece D. Measured 2026-08-25 on macOS 26.5.2 (build 25F84).**
Re-run `./.venv/bin/python3 scripts/spike_ax_hittest.py` after an OS update
before trusting any of this.

## The question

Learn-by-demonstration capture wants to record *what was clicked* (an AX element
with a role/title/identifier), not just *where* — absolute coordinates are what
makes the current macro recorder brittle. `AXUIElementCopyElementAtPosition` is
the primitive that turns one into the other, and it does not exist anywhere in
the repo yet.

The CGEventTap callback in `tools/macro_recorder.py:_on_event` must return
promptly. A callback that overruns gets the tap disabled by the OS with
`kCGEventTapDisabledByTimeout` — which would stop capture silently, mid-recording.
So: enrich inline, or store the raw event and enrich on a background thread?

## Numbers

Latency covers the hit-test **plus** reading `AXRole` / `AXTitle` /
`AXIdentifier` — a bare hit-test that returns an element you then have to
interrogate is not the real cost.

### Phase 1 — the primitive in isolation (605 samples, 11×11 grid per app)

| App | kind | p50 | p95 | cold first touch | warm max |
|---|---|---|---|---|---|
| Finder | native AppKit | 0.41 ms | 0.72 ms | 52.3 ms | 9.5 ms |
| Safari | WebKit | 0.29 ms | 0.66 ms | 48.3 ms | 9.5 ms |
| Google Chrome | Chromium | 0.29 ms | 0.55 ms | 31.4 ms | 4.2 ms |
| Code | Electron | 0.31 ms | 0.48 ms | 27.2 ms | 2.7 ms |
| Spotify | Electron | 0.17 ms | 0.39 ms | 28.0 ms | 2.3 ms |
| System Settings\* | native | 0.28 ms | 0.81 ms | 83.6 ms | 24.7 ms |

\* measured in a separate run — System Settings takes longer than the harness's
8s raise window to launch from cold, so the scripted pass skips it unless it is
already open.

**Pooled (excl. System Settings): p50 0.30 ms, p95 0.64 ms, max 52.3 ms.**
Element resolution succeeded on 599/605 samples; the six misses were all Finder
window chrome.

The per-app maximum is **always the first sample for that app** — the cost of
establishing the AX connection to a process. It does not recur.

### Phase 2 — the same work inside a real tap callback

This is the number that matters, and phase 1 systematically understates it by
roughly **12×**. Inside the callback the AX call contends with the app
processing the very click that triggered it.

| run | enrichment | p50 | p95 | cold | warm max | tap-disable events |
|---|---|---|---|---|---|---|
| B1 | no (control) | 0.00 ms | 0.00 ms | — | — | USER_INPUT ×1 |
| A1 | yes | 4.32 ms | 5.64 ms | 34.4 ms | 6.05 ms | none |
| A2 | yes | 4.37 ms | 5.03 ms | 4.6 ms | 5.63 ms | none |
| B2 | no (control) | 0.00 ms | 0.00 ms | — | — | USER_INPUT ×1 |

**`kCGEventTapDisabledByTimeout` never fired — not once, in any run.**

The `kCGEventTapDisabledByUserInput` events are unrelated to enrichment. Across
two orderings they follow run *position*, not condition: in the first ordering
the event landed on the run that came first (which was `A`); with the order
alternated it landed on both controls and neither enrich run. That is noise from
the focus/click transition, and the A/B/A/B ordering in the script exists
specifically so a single run can't be misread as causal.

## Recommendation

**Enrich mouse-down events synchronously. Do not build the deferred-enrichment
machinery.**

- Steady-state cost is ~4.4 ms p50 / ~5–6 ms p95 per click, with a warm ceiling
  under 10 ms. macOS's tap timeout is on the order of a second; this is well
  inside it, and the OS never once complained across 120 enriched callbacks.
- A background-enrichment design would have to re-hit-test *after* the UI has
  already moved on from the click, which is strictly less accurate — the element
  under that point may no longer be the element that was clicked. Deferring
  trades correctness for headroom that the measurements say is not needed.

Three constraints to carry into implementation:

1. **Clicks only, not keystrokes.** All of the above is at ~11 clicks/sec. A
   keystroke stream runs far faster and, more to the point, a keystroke goes to
   whatever is already focused — there is no target to hit-test. Enrichment
   belongs on `kCGEventLeftMouseDown` / `kCGEventRightMouseDown` only.
2. **Absorb the cold first touch.** 27–84 ms on the first click into each new
   app is inside the timeout but is a real hiccup. It is per-process and does not
   recur, so it is tolerable; it is not worth pre-warming.
3. **Store the raw event first, then attach enrichment.** Not for latency —
   for failure isolation. If a hit-test throws or returns nothing (6/605 samples
   resolved no element), capture must degrade to today's coordinate-only event
   rather than dropping the step. Enrichment is additive metadata, never a
   precondition for recording.

## Not covered

- Latency under real user input bursts (measured with synthetic clicks at a
  fixed 90 ms cadence).
- Whether captured role/title/identifier are *stable enough across sessions* to
  resolve deterministically at replay time. That is the harder question and it is
  independent of this one — a fast hit-test that yields unstable identifiers
  would still not give a replayable recipe.
- System Settings under the scripted harness (see the note above).
