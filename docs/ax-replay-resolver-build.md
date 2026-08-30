# Replay resolver — build report

**Item 17, Piece E-A (prerequisites) and E-B (the resolver).**
Built 2026-08-27 on macOS 26.5.2 (build 25F84), single display 1470×956 @2×.
Implements [ax-replay-resolver-findings.md](ax-replay-resolver-findings.md).
Commits `dbf8c8e` (Piece A) and `429f01c` (Piece B).

Tests: **1059 passed, 1 skipped** (65 new). Every claim below marked ✅ was
checked against live state, not tests.

---

## Piece A — prerequisites, verified against real state

### A1. `find_by_label` matches AXIdentifier ✅

Verified against the exact captured step from the findings pass
(`identifier: "First Text View"`):

```
find_by_label('First Text View')      -> role=AXTextArea id=First Text View
case-insensitive ('first text view')  -> True
NEGATIVE  partial id ('First Text')   -> False
NEGATIVE  substring-into-_NS ('41')   -> False
REGRESSION  title match ('Bold')      -> True
```

Displayed text keeps **substring** semantics; the identifier matches only on
**exact** equality. That asymmetry is deliberate — identifiers are frequently
AppKit's `_NS:<digits>` nib artifacts, so substring-matching them would let a
label like `"41"` collide with `_NS:41` and silently widen every existing
caller's match set. The two negative controls above are what pin that.

### A2. Capture stores the element frame ✅

Recorded live; offsets reconstruct the original point exactly:

```json
{"x": 474, "y": 282, "role": "AXTextArea", "identifier": "First Text View",
 "frame": [146.0, 103.0, 656.0, 384.0], "frame_offset": [0.5, 0.4661]}
```

```
recorded=(474,282)  frame=[146,103,656,384]  offset=[0.5,0.4661]  -> (474,282)
recorded=(310,387)  frame=[146,103,656,384]  offset=[0.25,0.7396] -> (310,387)
recorded=(186,83)   frame=[177,79,16,16]     offset=[0.5625,0.25] -> (186,83)
```

Two extra attribute reads on an element already in hand — no second hit-test.
The offset is computed **at capture time** on purpose: it is only meaningful
against the frame measured in the same instant, and deriving it later from a
re-read frame would silently use post-click geometry.

### A3. `get_app` no longer serves a dead pid ✅ — and the obvious fix was wrong

⚠️ **Flag against the brief.** The task described this as one problem. It is
two, needing two different mechanisms, and the first fix I wrote passed the
simple test and still failed under real timing.

**Two distinct staleness modes:**

| mode | symptom | what fixes it |
|---|---|---|
| quit + relaunch | list serves the **dead pid** | re-resolve via `runningApplicationsWithBundleIdentifier_` — a separate API surface that answers live |
| launched after we started | app **absent entirely**, no bundle id to re-resolve with | only a runloop spin surfaces it (measured: absent before, present after) |

**Two measurements that changed the implementation:**

1. `isTerminated()` returns **False** for an entry whose process is long gone.
   The intuitive cheap check does not work; `os.kill(pid, 0)` is the ground
   truth.
2. Both caches answer stale if first queried in the gap between the old instance
   dying and the new one registering — **and that answer then sticks**. My first
   version resolved cleanly in a simple test and then served pid `22103` for
   eight seconds while `pgrep` said `22252`. A dead resolved pid now forces one
   re-resolve.

Verified under adversarial timing (a lookup deliberately issued *during* the
relaunch gap, which is what defeated version one):

```
primed:  _running_app = 22518   pgrep = [22518]
during-gap resolve -> 22518     pgrep = []          # nothing running
  t~0.5: pgrep=[22740] resolved=22740 MATCH=True windows=1 frames=True
  t~1..7: … MATCH=True at every sample
RESULT: PASS — never served a dead pid
```

And the original findings-pass scenario: `find_all_elements` **0 → 1**,
`list_windows` **0 → 1**, resolved pid tracks `pgrep`.

**`mac_automations._ax_read_frames` needs no separate patch** ✅ — it reaches AX
through the same `get_app`, so `verify_layout` is covered by this fix. Confirmed
live after a relaunch (`frames=True` at every sample above). One caveat worth
recording: an early check of mine reported it still empty, which turned out to be
the app not yet having a window 3s after launch, not a resolution failure.

---

## Piece B — the resolver

New module [tools/macro_resolver.py](../tools/macro_resolver.py). Not an
extension of `perform_action`, for the reason the findings pass measured:
`_execute_plan` falls back to `vision.do_task()` on its element-miss branch,
which is exactly where a resolver lands on failure.

### Which tier real targets actually land in

Measured by running the real cascade against step dicts built by the **real**
enrichment function at each point:

| app | target | identifier | tier |
|---|---|---|---|
| Safari | `SidebarButton`, `BackButton`, `ReloadButton` | yes | **identifier** |
| Safari | page paragraph, table cell, cell text | none | **frame** |
| TextEdit | text body | `First Text View` | **frame** (handed over — no pressable action) |
| TextEdit | title strip after a layout change | none | **coordinate** |
| Chrome | page area (transient `AXScrollArea`) | none | **all three fail** |

### End-to-end, tiers 1 and 2, across a real window move ✅

Recorded in Safari, then replayed after moving the window from `(0,33)` to
`(120,90)`:

```
RECORDED  (44,237)  role=AXStaticText id=''             frame=[40,225,282,18]
RECORDED  (530,47)  role=AXButton     id='ReloadButton' frame=[529,43.5,23.5,32]

▸ step 1/2 via frame
▸ step 2/2 via identifier — Reload this page
>> Ran macro — Replayed all 2 actions (1× frame, 1× identifier).
```

Identical result before and after the move. The frame tier re-found the
paragraph at the window's new position; the identifier tier never cared.

### End-to-end, tier 3 and the safety gate ✅

Recorded in TextEdit with `JARVIS_MACRO_AX_ENRICH=0` — a real supported
configuration, not a hand-written step — which produces coordinate-only steps:

```
RECORDED  (474,282) role=<none> id=<none> frame=<none>

WITHOUT APPROVAL
>> Stopped at step 1 of 1. That step in TextEdit could only be located by screen
   position — I couldn't verify what I'd actually be clicking. …
   resolver pending after gate (must be None): None      # no armed leftover

WITH EXPLICIT APPROVAL
▸ step 1/1 via coordinate
>> Ran macro — Replayed all 1 actions (1× coordinate).
```

### Abort semantics, with a real failure ✅

Produced by resizing the Safari window between record and replay — translation-
based rebasing cannot follow a resize, which is the honest failure mode:

```
>> Stopped at step 51 of 51 (click in Safari). I couldn't work out what it
   should click: identifier: step has no identifier; frame: no AXToolbar
   elements in Safari; coordinate: role mismatch at (694,47): recorded
   AXToolbar, found AXGroup. I stopped there rather than run the remaining
   1 action(s) …
```

The step index, every tier attempted, and why each failed. Remaining steps did
not run. **Coordinate approval did not rescue it** — approval waives the
strategy, never the role check.

### Kill-switch and the second approval ✅

```
[1] resolver ON, no approval  -> gated;  needs_coordinate_approval = True
[2] JARVIS_MACRO_RESOLVER=0   -> "Ran macro — 1 actions replayed."  (legacy)
[3] first confirm  -> gated, re-staged {'coordinate_approved': True}
    second confirm -> "Replayed all 1 actions (1× coordinate)."
    re-staged again: 1   (no loop)
```

---

## Flags against the brief

Five places where the specification and the real code did not line up. All are
implemented as specified except where noted.

**1. Tier 1 and tier 2 are not disjoint.** The brief defines tier 2 as "if
identifier lookup *fails*". But it also says tier 2 exists for elements whose
only action is something like `AXShowMenu` — and those are found by identifier
perfectly well; it is their *actuation* that fails. `ac.click()` on the recorded
`AXTextArea` returns `False`. So a tier-1 hit with no pressable action hands the
element it already found to tier 2's geometry rather than re-finding it. This is
what the brief's own tier-2 rationale implies; it is not a disjoint cascade.

**2. A step with no recorded role cannot be role-checked.** Tier 3 compares
against a recorded role, and pre-enrichment macros have none. Failing them would
make every macro recorded before Piece D permanently unreplayable. They now
resolve **unverified** and the coordinate gate demands approval — which is
exactly the case that gate exists for. Flagging because it is a real widening of
tier 3 beyond "compare the role".

**3. The settle had to cover every tier, not just the hit-test.** The brief
scopes the settle buffer to tier 3. Measured: immediately after a window resize,
`find_all_elements(role="AXToolbar")` returned **0** for a toolbar that was
plainly there and that the same query finds once settled. Under abort-on-failure
a transient tree-walk miss is a *spurious abort*, so the quiet period now
precedes tier 1. Cost is bounded — it tops a short recorded delay up to 0.35s
(the same settle `apply_layout` uses) and costs nothing when the recorded delay
already exceeds it.

**4. "Normalized" implemented as offset-from-origin, not fractional scaling.**
Both are window-relative. Under a pure move they agree. Under a resize they
diverge, and offset is the better bet: real UI does not scale proportionally — a
toolbar button keeps its offset when a window is widened, so fractional
normalization would walk the click off it. Where a resize does invalidate the
offset, tier 3's role check is what catches it (demonstrated above).

**5. Abort-on-failure: implemented as specified, and I think it is right.** The
brief invited pushback. One concrete case nearly broke it — the transient
tree-walk miss in flag 3, which would have aborted a perfectly good macro — but
that was a missing settle, not a wrong policy, and it is fixed. I also extended
abort to failing *non-click* steps and to a window that cannot be read, which
the brief did not specify: continuing past either lands the rest of the macro in
the same unknown-state hazard. Worth knowing: abort makes the resolver
**stricter than legacy replay**, so a macro that used to "work" with two silently
failed clicks now stops. That is the intended trade, but it will be the first
thing anyone notices.

## Notes carried forward

- **The frame tier's ceiling is tree-walk coverage, not geometry.** `AXToolbar`
  was walkable (1 match) in one Safari window state and not walkable (0) in
  another, while remaining hit-testable throughout. This is Piece B's hit-test /
  tree-walk asymmetry reproducing in the resolver's own terms, and it is the
  main reason tier 3 still has to exist.
- **Volatile identifiers are rejected before the walk** — `?…&UUID=…` and
  `…&WebViewProcessID=…`, both measured on real Safari elements, change on every
  launch by construction. `_NS:<digits>` is *allowed*: nib-fragile across builds,
  but stable within a session, and cheap to verify by role.
- **The resolver holds its own `AccessibilityControl`.** `_safety_gate` arms
  `self._pending` on the instance it is called on, and the voice assistant shares
  one instance across the AX command path; borrowing it would let a gated replay
  step evict a pending AX action the operator was mid-confirmation on.
- **Not covered:** multi-display and multi-window (unchanged from Piece B);
  whether identifiers survive an app update; per-step resolution latency, which
  should sit near the 0.30 ms isolated hit-test cost rather than Piece D's 4.4 ms
  in-callback cost, but is unmeasured.
