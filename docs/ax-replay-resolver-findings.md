# Replay resolver — findings

**Item 17, Piece E. Observational only — no resolver built here.**
Measured 2026-08-27 on macOS 26.5.2 (build 25F84), single display 1470×956 @2×.
Re-run with `./.venv/bin/python3 scripts/probe_replay_resolver.py`.

Follows [ax-hittest-spike.md](ax-hittest-spike.md) (Piece D: can capture enrich
clicks?) and [ax-identifier-stability.md](ax-identifier-stability.md) (Piece B:
is what it captures stable?). This piece asks the next question: **can anything
in the codebase turn a captured step back into a click?**

## Method

Code read end to end: `tools/macro_recorder.py`, `tools/accessibility_control.py`,
`tools/mac_control_safety.py`, `tools/control_verification.py`,
`tools/mac_automations.py` (apply/verify layout), `agents/control_agent.py`,
`voice/voice_assistant.py` (the `macro_replay` pending kind).

The `macros` table was empty, so every claim below about captured data is
measured against a macro recorded live by the real `MacroRecorder` against a
scratch TextEdit document, not against a hand-written example.

## 0. What a real captured step actually contains

Recorded live, dumped verbatim from `macros.events`:

```json
[
  {"delay": 0.89,  "app": "TextEdit", "type": "click", "button": "left",
   "x": 474, "y": 282, "role": "AXTextArea", "identifier": "First Text View"},
  {"delay": 0.38,  "app": "TextEdit", "type": "click", "button": "left",
   "x": 310, "y": 218, "role": "AXTextArea", "identifier": "First Text View"},
  {"delay": 0.368, "app": "TextEdit", "type": "click", "button": "left",
   "x": 186, "y": 83,  "role": "AXButton"}
]
```

Row: `app_context='TextEdit'`, `window_bounds='{"x":146,"y":71,"w":656,"h":422}'`.

Note what is **not** there: no title on any step (TextEdit's text area has none),
no element geometry, no window identity, no per-step window bounds. This is
already the best case — Piece B measured identifier coverage at **0% on click
targets in both browsers**.

---

## 1. Two strategies is wrong. It is three, and the split is inverted.

### 1a. Nothing in the codebase can search by identifier

`find_by_label` matches `AXTitle`, `AXDescription`, and `AXValue` (the last only
for `_TEXT_VALUE_ROLES`) — [accessibility_control.py:443-462](../tools/accessibility_control.py#L443-L462).
`find_all_elements` takes `role`, `title`, `value` — no identifier parameter
([:412](../tools/accessibility_control.py#L412)). `AXIdentifier` is read nowhere
in the module.

Live, against the capture above:

```
find_by_label("TextEdit", "First Text View")   -> None
find_all_elements("TextEdit", role="AXTextArea")
    -> role=AXTextArea id=First Text View title=None actions=['AXShowMenu']
```

**The one field capture reliably obtained is unsearchable by every existing
finder.** An identifier-based tier needs a new primitive, not a reused one.

### 1b. `find_by_label` needs no focus, but has no window scoping either

Re-finding does **not** require the app to be frontmost. With Finder activated
in front of TextEdit, `find_by_label("TextEdit", "Bold")` and
`find_all_elements(role="AXTextArea")` both still resolved, and so did a
system-wide hit-test at the recorded coordinate. `get_app()` builds an
`AXUIElementCreateApplication` from a pid; nothing about reading requires focus.
(Acting on the result by clicking a coordinate obviously still does.)

There is no window-title matching because there is no window scoping at all:
`find_by_label` walks the **app** element, whose children include every window
*and the menu bar*. Live demonstration of the consequence:

```
find_by_label("TextEdit", "Bold")
    -> role=AXMenuItem id=_NS:41 title=Bold actions=['AXCancel','AXPress','AXPick']
```

A recorded click on a toolbar **button** labelled "Bold" resolves to the **menu
item** "Bold" — first substring hit in DFS order wins
(`first_only=True`, [:461](../tools/accessibility_control.py#L461)). This is the
same collision class P2 already fixed for `perform_action` by resolving on
INDEX instead of label; the fix does not extend to `find_by_label` itself, which
is exactly what a resolver would be calling.

### 1c. ⚠️ App restart breaks the *identity* tier, not the coordinate tier

`get_app` → `_running_app` → `NSWorkspace.sharedWorkspace().runningApplications()`
([:262](../tools/accessibility_control.py#L262)). That list is cached and needs a
runloop spin to refresh — `scripts/probe_ax_stability.py` already hit this and
worked around it with `pgrep`, but `accessibility_control.py` does not.

Measured, in one long-lived process across a TextEdit quit + relaunch:

| | pgrep | NSWorkspace | `find_all_elements(AXTextArea)` | `find_by_label("Bold")` | hit-test at (474,282) |
|---|---|---|---|---|---|
| fresh | 19817 | 19817 | 1 | — | — |
| after relaunch | **19965** | **19817** (stale) | **0** | **None** | `AXTextArea / First Text View` ✅ |
| +2s, new `AccessibilityControl()` | 19965 | 19817 (still stale) | **0** | — | — |

It does not self-heal on a timer, and constructing a fresh
`AccessibilityControl` does not help — `NSWorkspace.sharedWorkspace()` is a
process-wide singleton. The Jarvis server is precisely such a long-lived process.

`AXUIElementCopyElementAtPosition` does not go through `NSWorkspace` and resolved
the element perfectly at the same coordinate throughout.

**So the intuition behind the two-strategy split is backwards.** Identity-based
resolution was supposed to be the restart-tolerant one; in this codebase it is
the one that silently returns nothing after a restart, while raw coordinates keep
working. Any resolver must fix `get_app` (pid via `pgrep`/`NSRunningApplication`
refresh) *before* an identity tier means anything.

Adjacent, found-not-fixed: `mac_automations._ax_read_frames` reaches AX through
`ac.list_windows` → `get_app`, so `verify_layout` inherits the same stale-pid
blindness for an app it just relaunched.

### 1d. Finding the element does not mean you can click it

The recorded `AXTextArea`'s only action is `AXShowMenu`. `ac.click()` tries
`AXPress`, `AXPick`, `AXConfirm`, `AXOpen`, then a blind `AXPress`
([:525-535](../tools/accessibility_control.py#L525-L535)):

```
ac.click(AXTextArea) -> False
```

And even if `AXPress` existed, it would be the wrong gesture. The captured click
set a **caret position inside** the element. `AXPress` has no way to express
"at this point within you". Text areas, canvases, code editors, web content — a
large share of what anyone would record — are all in this bucket.

### 1e. The tier that is actually missing

| tier | how | when it applies | exists today |
|---|---|---|---|
| T1 | find element → AX action | element exposes a real action **and** is findable by title | `find_by_label` + `click`, with 1b's collision risk |
| **T2** | **find element → read `AXPosition`/`AXSize` → click at the recorded offset within it** | **anything findable, including text areas** | **nothing** |
| T3 | click the raw recorded coordinate | everything else | `_play_one` |

T2 is the tier worth building: it preserves intra-element position, self-corrects
for window move/resize, and works for elements with no pressable action. It is
also the only tier that makes the enrichment work pay off outside native apps.

**But capture does not record what T2 needs.** `_ax_enrich` stores role/title/
identifier and discards the element's frame
([macro_recorder.py:115](../tools/macro_recorder.py#L115)), so the offset of the
click *within* the element cannot be reconstructed. **This is a capture-side
change that has to land before a resolver can use T2 at all** — and it is nearly
free, since the element is already in hand inside the callback.

---

## 2. Staleness and drift

### Coordinates are absolute, and nothing normalizes them

Confirmed on the real capture — window at `(146, 71, 656, 422)`:

```
abs=(474,282)  rel_to_window=(328,211)  frac=(0.500,0.500)
abs=(310,218)  rel_to_window=(164,147)  frac=(0.250,0.348)
abs=(186, 83)  rel_to_window=( 40, 12)  frac=(0.061,0.028)
```

`CGEventGetLocation` gives global logical points and PyAutoGUI clicks in the same
space, so Retina scaling is a non-issue (module docstring, and the numbers
above bear it out at 2× backing scale). Only the absolute pair is stored.

### `window_bounds` exists and is populated — with four caveats

The column is real (idempotent `ALTER TABLE` migration,
[macro_recorder.py:168](../tools/macro_recorder.py#L168)) and was populated in
the live capture. What it is not:

1. **One bounds per macro, not per step.** Steps each carry their own `app`, but
   bounds are captured only for `_start_app` — a macro that touches two apps has
   geometry for one of them.
2. **Sampled at `stop_recording()`**, i.e. at the *end*
   ([:470](../tools/macro_recorder.py#L470)). If the window moved during
   recording, the stored bounds do not describe the coordinates of the early
   steps.
3. **Front window only.** Multi-window apps get whichever was front at stop time.
4. **Warn-only, and at the wrong moment.** The >20px move/resize check runs in
   `route_macro_command` at *staging* time
   ([:704-722](../tools/macro_recorder.py#L704-L722)) and only appends a sentence
   to the confirmation prompt. The gate has a 120s/4-turn TTL, so the window can
   move again between the warning and the confirm, and `replay()` never re-checks.

One thing it gets right: `_window_bounds` reads via System Events by **process
name**, not `NSWorkspace`, so unlike AX resolution it survives an app restart.

### Resolution and monitor arrangement: nothing at all

No code path anywhere reads display topology at record or replay time. Worth
knowing for the design: `CGDisplayBounds` origins mean a second display yields
coordinates outside `[0,w)×[0,h)` (often negative), so an absolute coordinate
recorded on an external monitor lands somewhere arbitrary — or off-screen —
once that monitor is gone. Only measured on a single display here; multi-display
remains untested, as it did in Piece B.

### Prior art for the geometry check

`mac_automations.verify_layout` / `_frame_matches` / `_compare_layout_to_frames`
is a working, tested, model-free tolerance comparison (±20px) that replaced a
vision read-back, with greedy per-app matching so one real window can't satisfy
two expectations. `apply_layout` also demonstrates the shape a per-step verify
wants: **act → 0.35s settle → AX read-back → verdict appended to the report.**
The 0.35s settle is not decoration; see §3 below.

---

## 3. What `_safety_gate` actually gates on

[accessibility_control.py:917-933](../tools/accessibility_control.py#L917-L933).
Four lines of logic, no AX in it at all:

```python
if approved: return None
block = safety_block(instruction) or safety_block(label or "")
if block: return block
if is_destructive(label or "") or is_destructive(instruction):
    self._pending = pending; return "…Say 'confirm'…"
```

It gates on **two strings** — the user's instruction and the resolved on-screen
label. It never inspects the element, the coordinate, or the action verb. The
`pending` dict is stored, not examined.

Measured:

```
is_destructive("")        -> False
safety_block("")          -> None
is_destructive("AXButton")-> False
_safety_gate("", "", False, …)     -> None          # passes
_safety_gate("Send", "", False, …) -> "That would 'Send' in Mail…"
```

**A macro step has no instruction, and outside native apps it has no title
either.** Feed a recorded step to `_safety_gate` and it is structurally inert: it
passes everything. It cannot fire on `role` (`is_destructive("AXButton")` is
False, and rightly so), and the only field it *could* read — title — is the one
Piece B measured at 0% coverage on browser click targets. The words it hunts for
("send", "delete", "submit", "pay") are exactly the button labels web content
does not expose.

So the question "does the gate need to know which resolution path was used?"
resolves into something sharper:

- **Yes, coordinate-only replay deserves stricter treatment** — clicking whatever
  now sits at (186, 83) is a categorically different act from pressing a verified
  element.
- **But it cannot be expressed by passing a different label to `_safety_gate`,
  because there is no label to pass.** Per-path strictness has to come from a
  different mechanism — a risk classification computed once per macro at record
  time (when the AX element *is* in hand and the labels do exist), or leaning
  harder on the whole-macro confirm that already exists.

Two more things a resolver must not miss:

- **Replay is already gated once, wholesale**, and correctly: `macro_replay` is a
  pending kind with strict confirm phrases and a TTL
  ([voice_assistant.py:1833](../voice/voice_assistant.py#L1833)), executed via
  `_exec_macro_replay`, and it is in `turn_taint`'s `GATED_KINDS`. Per-step
  gating is *additive* to that, never a replacement for it.
- **`_safety_gate` mutates `self._pending` on a shared instance**, which
  `resume()` later executes. A resolver that calls it would contend with the AX
  path's single pending slot — the same single-slot hazard the FIDES comment in
  `route_macro_command` already reasons about for the approval kind.

---

## 4. Failure and abort semantics

### What replay does today: continue, collect, report

[macro_recorder.py:568-590](../tools/macro_recorder.py#L568-L590) — sleep the
recorded delay, `_play_one`, and on error append to `failed`, emit a warning, and
**keep going**. Final message: *"Replayed 7 of 9 actions … 2 failed … The
recording's window may have moved."*

Continue-on-failure is defensible when a failed step is an inert click into empty
space. **It is wrong for a resolver.** If step 3 could not find its target, steps
4..n are typing and clicking into an unknown UI state. Deciding this is the real
semantic change the resolver forces, and for macros it is genuinely new ground —
nothing in `macro_recorder.py` has an abort path.

### Existing patterns, and whether they transfer

| pattern | what it is | transfers? |
|---|---|---|
| `_execute_plan` miss path | `el is None` → `vision.do_task(...)` — a **Computer Use LLM loop** ([:963-969](../tools/accessibility_control.py#L963-L969)) | ❌ and see the warning below |
| `control_verification.VerificationTracker` | `max_failures=4`, failed-fingerprint + failed-family blocking, `needs_recovery` / `needs_verification` | policy shape yes, code no — it is built around tool names, tool families and `reminder()` text fed back into a prompt |
| `apply_layout` | act → settle → AX read-back with tolerance → verdict in the report | ✅ closest structural precedent |
| `control_agent.do()` | per-tool FIDES check, firewall on tool output, receipt per step | ✅ for shape; it is an LLM loop, so not for code |

> ⚠️ **`_execute_plan` hides an LLM round-trip in its failure path.** The obvious
> LLM to avoid is `perform_action`'s `call_model`. The non-obvious one is that
> `_execute_plan` — which looks model-free — calls `vision.do_task()` whenever
> the element is missing, i.e. on exactly the branch a resolver hits when
> resolution fails. Reusing `_execute_plan` would therefore reintroduce a
> per-step model call precisely where the design forbids it.

### Recommended (not built)

Abort by default on a **resolution** failure: report the step index, what was
expected and what was found, and leave the remainder unrun. Keep
continue-on-failure only for steps that resolved fine but whose *action* failed.
The two cases are distinguishable and should not share semantics.

---

## 5. Primitive audit — what each one does today

| primitive | what it actually does | LLM in path | assumes an LLM plan as input |
|---|---|---|---|
| `find_by_label(app, label)` | DFS over the **whole app** (windows + menu bar), first substring hit on `AXTitle`/`AXDescription`/`AXValue`. No identifier. No window scoping. No focus needed. | no | no |
| `find_all_elements(app, role, title, value)` | same walk, all matches, `_MAX_NODES=4000` cap | no | no |
| `_interactive_elements(app, max_items=40)` | action-based interactivity, dedupes on `(role, label)`, **drops every unlabelled control**, returns live element refs with indices | no | no — but it is built to *feed* one |
| `click(element)` | `AXPress`→`AXPick`→`AXConfirm`→`AXOpen`, then blind `AXPress`. Returns False for action-less elements. | no | no |
| `_safety_gate(label, instruction, approved, pending)` | two `safety_block` + two `is_destructive` string checks; arms `self._pending` | no | **partly** — `instruction` is the user's NL command, which a macro step does not have |
| `_execute_plan(app, action, target, text, menu, item, element)` | dispatches `select_menu` / `set_value` / `click`; falls back to `find_by_label` then to **vision** | **yes, on the miss path** | **yes** — the signature *is* `perform_action`'s parsed JSON plan, and its verb vocabulary (`click`/`set_value`/`select_menu`) does not cover a macro step's (`click at point` / `scroll dy` / `key + mods`) |
| `perform_action(app, instruction)` | builds a prompt, `call_model(MODEL_SIMPLE)`, parses JSON, resolves by index, gates, executes | **yes** | **yes** |
| `resume()` | executes `self._pending` via `_execute_plan` | inherits | yes |

Net: **`find_by_label` and `_safety_gate` are the only two that are safe to call
from a resolver** — and §1a and §3 show that each is inert on the input a
recorded step actually provides.

---

## 6. Where the two-strategy split breaks

1. **It is three tiers, not two**, and the missing middle (identity → live
   geometry → coordinate) is the valuable one. It needs a capture-side change
   first: store the hit element's `AXPosition`/`AXSize`.
2. **The staleness ordering is inverted.** Coordinates survive an app restart;
   identity-based lookup silently does not, because of the `NSWorkspace` pid
   cache. Fixing `get_app` is a prerequisite, not a nicety.
3. **"Hit-test and compare role before clicking" is viable but weaker than it
   sounds.** With the UI settled it is rock solid — 10/10 identical samples at
   one point over 3s. In the moment right after a click it is not: the same
   untouched coordinate read `AXButton` → `AXMenuBar` → `AXGroup` across a single
   click and escape. Verification must therefore run *before* each click with the
   UI settled, and the only settle signal available is the recorded inter-step
   delay — which capture caps at `_CAP_DELAY = 3.0s`.
4. **Role alone is a weak discriminator where it matters most.** Piece B: all 121
   sampled points in Chrome resolved to one of **four** unlabelled `AXGroup`
   elements. A role match there rules out almost nothing.
5. **The identifier tier covered exactly one app** in everything measured so far
   (TextEdit's `First Text View`), and 0% of browser click targets.
6. **A found element may still be unclickable via AX** (§1d), so "identifier
   found" and "AX action available" are separate predicates, not one.

## Not covered

- Multi-display and multi-window, again (Piece B left the same gap).
- Whether `First Text View`-class identifiers survive an app **update**.
- Replay-time cost of hit-test + geometry read per step. It should sit near the
  0.30 ms isolated figure rather than Piece D's 4.4 ms in-callback figure — there
  is no click being processed concurrently — but that is inference, not
  measurement.
- Whether registering as a real assistive client would expose web-content
  identifiers. Still the highest-leverage open question from Piece B, and it
  determines whether tiers T1/T2 ever apply outside native apps at all.
