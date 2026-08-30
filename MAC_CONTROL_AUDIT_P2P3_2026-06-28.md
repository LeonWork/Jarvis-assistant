# Mac-Control Audit — P2/P3 Re-Examination (post gate-sessions) — 2026-06-28

Read-only follow-up to `MAC_CONTROL_AUDIT_2026-06-28.md`. Re-checks the P2/P3
items against the **current** code, after the three gate sessions (Computer Use
made functional + click-gated; macro replay gated). No code changed.

> **STATUS UPDATE (2026-06-29): ALL items R1–R5 resolved.** R1+R2 closed in
> commit `ff4b6b0`; R3+R4+R5 closed in commit `eb3cbc6`. Per-section status
> markers and a resolution log are below; the gap descriptions are kept for
> historical context. old #8 / old #10 were already corrected to non-issues.

**P1 status (for reference):** both resolved.
- Computer Use destructive clicks → gated via per-step task-intent
  (`computer_use_control.py:344, 395-396`), routed through `vision_resume`.
- Macro replay → gated as `kind="macro_replay"` (`macro_recorder.py:383+`,
  spec in `voice_assistant.py`).

Two original items changed enough to re-state; the rest stand.

---

## Re-ranked remaining gaps (by current security value × broken-ness)

### R1 — Destructive detection is keyed on TASK WORDING, not on-screen content (merges old #4 + #6) — ✅ DONE (`ff4b6b0`)
**Resolved.** Computer Use now adds a per-step on-screen signal:
`_destructive_click_label()` crops the click target from a fresh screenshot,
reads the button label via a cheap vision call, and runs the shared destructive
check on it — so a click gates if the typed text, the task wording, **or** the
on-screen label is destructive. Live-verified: benign-worded task on a "Place
Order" button now gates; same wording on a "Continue" button still passes.
vision_control kept its label-based per-step detection (already wording-
independent), brought to shared-list parity. Original gap below.

This is the shared root cause of the two original items, and it's now the
sharpest residual edge because Computer Use is the live default.

- **Per-step `_safety_block` still only screens the initial task string.** Both
  loops call it once before step 1 (`vision_control.py:316`,
  `computer_use_control.py:317`) and never again. A **benign-worded** task
  ("tidy up this page", "help me finish this") that then navigates into a
  **System Settings / banking / payment** screen is never re-screened — the
  block only fires if the *original task text* contained a financial/settings
  keyword.
- **Computer Use click-gating doesn't cover this either.** The new gate pauses
  clicks only when `task_destructive = _is_destructive(task)` is true
  (`computer_use_control.py:344`). A benign-worded task whose model clicks a
  **"Delete" / "Send" / "Buy" / "Confirm"** button is **not** gated — the click
  action carries only a coordinate, no label, and the task wasn't flagged.
- **The dormant legacy path is actually stricter here.** `VisionControl._is_destructive`
  inspects the action's **label** (`vision_control.py:242, 350` — joins
  `action.values()`), so it catches a destructive *button* click even under a
  benign task description. The active Computer Use path cannot (no label in the
  Computer Use schema). So the "inverted posture" (old #4) is **reduced but not
  eliminated**: the live controller still has a narrower destructive-click net
  than the dormant one for benign-worded tasks.
- **Why it matters:** the one scenario the click-gate was meant to stop — Claude
  clicking an irreversible button — still slips through whenever the *task* isn't
  worded destructively. That's a plausible real path ("clean up my cart" →
  clicks "Place order").
- **Fix direction (next session):** judge destructiveness from **on-screen
  content at click time**, not task wording — e.g. OCR / a cheap vision read of
  the region around the click target, or re-run `_safety_block` against the
  latest screenshot each step (financial/settings detection per-step). This is
  the real engineering item behind both old #4 and #6.

### R2 — Duplicated, slightly-drifting safety lists (old #3) — ✅ DONE (`ff4b6b0`)
**Resolved.** Hoisted into `tools/mac_control_safety.py` (single source) with
`is_destructive()` / `safety_block()`; both controllers import it (identity-
verified). Destructive list reconciled to the union, with bare `"confirm"`
dropped in favour of `"confirm order"/"confirm purchase"/"confirm payment"` to
avoid over-gating benign "Confirm" buttons (worse now that CU reads labels).
Original gap below.

Four list pairs are copy-pasted across `vision_control.py` (`:48-65`) and
`computer_use_control.py` (`:49-66`):
- `_BLOCKED_CONTEXTS`, `_FINANCIAL`, `_APPROVAL_PHRASES` — currently **identical**.
- Destructive list **still diverges**: vision `_DESTRUCTIVE` has `"confirm order"`
  (2-word) while CU `_DESTRUCTIVE_KEYWORDS` has `"confirm"` (bare, broader). Both
  now have `"reserve"`. So a "confirm …" task is caught by CU but only
  "confirm order" by legacy — exactly the silent drift this duplication invites.
- (Out of scope but worth noting: `browser_agent.py` likely holds a third copy.)
- **Fix direction:** hoist one shared `tools/_action_safety.py` (or similar) with
  the four lists + `is_destructive` / `safety_block`, import in both. Low-risk,
  removes the drift class entirely. Pairs naturally with R1 (one place to add
  per-step screening).

### R3 — Macro replay uses absolute coordinates, errors silently swallowed (old #5 + part of #8) — ✅ DONE (`eb3cbc6`)
**Resolved (warning + fail-loud; full re-anchoring deferred by design).**
`_play_one` now returns an error string instead of swallowing; `replay()`
collects failures and reports "Replayed N of M actions — K failed (#step …)"
with a per-step UI warning. Window-drift warning: the recorded app's front-
window geometry is captured at record time (new `window_bounds` column, idempotent
migration) and compared at the gate — if it moved/resized >20px the staged
confirmation names the drift specifically. Full coordinate re-mapping was
deferred (nontrivial); the concrete warning is the agreed bar. Live-verified:
no-drift → no warning, offset → warning; broken step → "1 of 2 … 1 failed".
Original gap below.

- `_play_one` replays raw captured coordinates (`macro_recorder.py:309`
  `pyautogui.click(e["x"], e["y"])`) with **no window re-anchoring** — fragile to
  window moves / resolution / display changes since record time. (Now *surfaced*
  in the gate confirmation message, per the macro session, but not engineered
  around — as the scope intended.)
- Worse together: each step is wrapped in a broad `except Exception` that just
  prints and continues (`macro_recorder.py:326`). So a **mis-landed** step
  (because a window moved) is silently skipped and replay **marches on** through
  the rest — a half-applied macro with no signal to Leon.
- **Fix direction (optional, lower priority):** re-anchor to the recorded app's
  front-window origin at replay (store window bounds at record time, offset at
  replay), and/or abort-and-report if a step lands outside the expected window
  rather than swallowing. The gate message already warns; this would make replay
  actually robust.

### R4 — Single-display assumption in layouts (old #7) — ✅ DONE (`eb3cbc6`)
**Resolved (explicit disclosure; full per-display tiling deferred).** Added
`_display_count()` (Quartz). Layout save/restore already uses GLOBAL coords
(multi-display-safe when arrangement is unchanged), so the gap was silence:
`save_layout`/`apply_layout` now append a disclosure on multi-monitor setups,
and the half-screen tiling path appends "tiled on your primary display — second-
monitor tiling isn't supported yet." Single-display behaviour unchanged (notes
only fire when >1 display; verified by forcing the count — this is a single-
display environment). Original gap below.

`_get_screen_bounds` (`mac_automations.py:57`) and `_get_screen_size`
(`:310`) both return the **main display only**; the half-screen tiling
(`:470`) and saved layouts therefore can't target a second monitor or
"move to display N". Low value unless Leon runs multi-monitor.

### R5 — Hardcoded app-name maps (old #9) — ✅ DONE (`eb3cbc6`)
**Resolved.** Consolidated the two drifted maps (`PROCESS_NAMES`, `VARIANTS`)
into one shared resolver `tools/mac_apps.py`: `resolve_app()` (case-insensitive +
fuzzy — "vscode"/"vs code"/"VS Code" all map the same), `process_name()`,
`app_for_process()`. Both call sites import it; the local maps are gone.
Live-verified consistent resolution across phrasings. Original gap below.

`PROCESS_NAMES` and `VARIANTS` were static app→process maps that needed manual
upkeep per app — cosmetic / maintenance only.

---

## Corrections to the original audit (items that were overstated)

### old #10 — "screen_watcher vision polling = standing token cost" — **largely inaccurate**
- `ScreenWatcher`'s own vision pathway is **off by default**: gated behind
  `getattr(self, "vision_enabled", False)` (`screen_watcher.py:172`), and
  `vision_enabled` is **never set True anywhere** in the codebase (grep-confirmed).
  So screen_watcher contributes **zero** standing vision cost. (`VISION_COOLDOWN=120`
  at `:84` is moot while disabled.)
- The real periodic vision cost lives in **`ambient_context._maybe_vision`**
  (`core/ambient_context.py:232`), and it's already well-bounded: only for
  `VISION_ELIGIBLE_APPS`, a hard `VISION_MIN_GAP=60s` floor (`:65`), re-capture
  the same app at most every `VISION_PERIOD=300s` (`:66`), and skipped during
  meetings. It calls `capture_and_describe` (`:256`) which uses `MODEL_SIMPLE`
  (sonnet-4-6). So: a real but modest, rate-limited cost — **not** an unbounded
  poll, and **not** in screen_watcher. Drop this as a concern or re-file it as
  "ambient vision uses sonnet-4-6 per eligible-app capture" if cost-tuning.

### old #8 — "broad error-swallowing" — **mostly acceptable, one real spot**
38 `except Exception` across the three modules, but the bulk are in
`screen_watcher._update_*` (`:224, 300, 318, 331, 382, 425`) and are **read-only
context refreshers** — swallowing there is appropriate (a failed context read
shouldn't crash the poll loop). The one that actually matters is the macro
replay swallow (folded into **R3** above). `_apply_window_layout`'s `return False`
on error (`mac_automations.py`) is intentional fallback control flow, not a bug.

---

## Resolution log (all closed)
| Item | Status | Commit | Notes |
|---|---|---|---|
| R1 | ✅ done | `ff4b6b0` | Per-step on-screen click-label check on Computer Use; vision_control kept its label-based detection at shared-list parity |
| R2 | ✅ done | `ff4b6b0` | `tools/mac_control_safety.py` single source; `"confirm"` drift reconciled |
| R3 | ✅ done | `eb3cbc6` | Fail-loud replay reporting + record-time window-drift warning (full coordinate re-anchoring deferred) |
| R4 | ✅ done | `eb3cbc6` | `_display_count()` + multi-display disclosure on layouts/tiling (full per-display tiling deferred) |
| R5 | ✅ done | `eb3cbc6` | `tools/mac_apps.py` shared, case-insensitive + fuzzy app-name resolver |
| old #8 | non-issue | — | Read-only context-refresher swallows are fine; the one real spot was the macro swallow, fixed in R3 |
| old #10 | non-issue | — | screen_watcher vision is off by default; ambient_context vision is already rate-bounded |

### Deferred (documented, not gaps)
- **Macro coordinate re-anchoring** (R3): true offset/scale re-mapping of recorded
  events to the current window — the gate now warns instead.
- **Full per-display tiling / "move to display N"** (R4): half-screen tiling still
  targets the primary display; multi-monitor placement is disclosed, not supported.

All P1/R1–R5 Mac-control audit items are addressed.
