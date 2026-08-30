# Jarvis Mac-Control Capability Audit — 2026-06-28

Read-only static analysis. No code changed, nothing triggered (no vision clicks,
macro replays, or bulk closes run). File:line refs to `~/Documents/jarvis`.

**Architecture note up front:** at startup `voice_assistant.py:716-727` prefers
`ComputerUseControl` and assigns it to `self.vision_control`; the legacy
`VisionControl` is loaded **only if Computer Use init fails**. So in normal
operation the *active* on-screen controller is `computer_use_control.py`, and
`vision_control.py` is dormant. This matters because — see §3 — the dormant
module has the **tighter** destructive gate and the active one has the **looser**
one. The `action_type="vision"` path drives whichever is loaded (the two share a
drop-in `do_task`/`resume`/`cancel` API).

---

## MODULE 1 — `tools/mac_automations.py` (window layouts, app close, file ops)

### 1. What it does today
- **Window layouts:** `save_layout(name)` (:676) snapshots each visible app's
  front-window position/size to SQLite; `apply_layout(name)` (:725) restores it;
  `list_layouts` (:237). Built-ins `_layout_coding` (:469), `_layout_focus`
  (:503), `_layout_gaming` (:517) via `_exec_layout` (:458).
- **Single-window tiling:** `_apply_window_layout(app,x,y,w,h)` (:329) moves/resizes
  a window with a 3-attempt AppleScript/System-Events fallback, **unminimizing**
  first. Reached by the "put X on the left/right" CORRECTION patterns
  (voice_assistant.py:3523-3569) → half-screen tiling.
- **App closing:** `_exec_close_frontmost` (:536), `_exec_close_except` (:544),
  `list_closeable_apps` (:549, **preview-only, quits nothing**), `_close_apps_except`
  (:569) — enumerates visible processes and **graceful-quits** (`tell app … to
  quit`, not kill) everything except a keep-list ∪ `PROTECTED_APPS` (:24 — finder,
  dock, systemuiserver, spotlight, python/uvicorn, etc.).
- **File organizing:** `_exec_organize_folder` (:601) moves files into a
  destination; `_exec_organize_by_type` (:627) sorts by extension into
  `TYPE_FOLDERS` (:31). Uses `_safe_move` (:70).
- **App launching:** `_exec_open_apps` (:663).
- **Stored automations / learning:** `save_automation` (:175), `get_automation`
  (:196, fuzzy), `list_automations` (:228), `delete_automation` (:246),
  `execute_automation`/`_exec_action` dispatcher (:258/:286),
  `learn_from_instruction` (:780).

### 2. How it's invoked
- `action_type="mac_automation"` → `_handle_mac_automation` (voice_assistant.py:3404),
  reached via the `mac_control`/`mac_automation` keyword lists (:191/:220) and
  `_keyword_classify`. Live on **both** voice and web (server.py:1490-1498).
- Web read endpoint `/api/automations`-style at server.py:881-885 exposes
  `list_automations` + `list_layouts` (**read-only**, no execution).
- All save/apply/list/learn/correction/close branches are reachable. No dead path
  found here.

### 3. Known failure modes (from history)
- **RESOLVED:** "close everything" mass-quit with **no gate** (TESTING_REPORT S12,
  line 1037, then route at old :3312). Now staged through the `bulk_app_close`
  strict gate (see §4). Confirmed fixed in current code.

### 4. Safety gates
- **Close-everything: GATED ✓.** `_handle_mac_automation` (:3572) previews via
  `list_closeable_apps`, then `_stage_pending_action({"kind":"bulk_app_close",…})`
  — the unified `_pending_message` gate with **strict** confirm phrases + 120s/
  4-turn TTL; executor `_exec_bulk_app_close` (:1862). Names exactly which apps
  will quit before confirming. Same-kind collision guard. This is consistent with
  the unified pattern. Graceful `quit` + `PROTECTED_APPS` are belt-and-suspenders.
- **File organize/move: NOT gated.** `_exec_organize_*` move files immediately
  when reached through a stored automation. Reversible-ish (move, not delete) but
  no confirmation. Lower risk than a delete, but unguarded.
- **Layout save/apply: non-destructive** (window geometry only).

### 5. Permissions / environment
- **Accessibility** (System Events window position/size, process enumeration) and
  **Automation/AppleEvents** (per-app `activate`/`quit`). If Accessibility is
  revoked, all window moves silently return `False` (the 3-attempt block ends in
  `return False`) and closes degrade. **Finder** desktop-bounds used for screen
  size (:310).

### 6. Code-health flags
- `_get_screen_size` (:310) and layouts assume the **main display only** — no
  multi-monitor / "move to display N" support.
- Hardcoded `PROCESS_NAMES` (:332) and `VARIANTS` (voice_assistant.py:3532) app
  maps need manual upkeep per app.
- AppleScript window coords are **logical points** (System Events), so Retina-safe
  — no 2× bug here.
- Broad `except Exception: return False / pass` in `_apply_window_layout`,
  `_get_screen_size`, `_safe_move` callsites can swallow real errors silently.

---

## MODULE 2 — `tools/vision_control.py` (legacy PyAutoGUI JSON-loop vision) — DORMANT

### 1. What it does today
Screenshot → Claude-Vision plan → execute actions: `click`, `double_click`,
`type`, `press` (incl. `cmd+t` chords), `scroll`, `wait`, `move` (`_execute_action`
:255). `do_task` loop capped at `_MAX_STEPS=12` (:301); `capture_and_describe`
(:109); `resume` (:370); `cancel` (:385). **Retina-aware:** divides model pixel
coords by `_scale_factor()` (:70) before pyautogui.

### 2. How it's invoked
`action_type="vision"` (keyword list :293, `_keyword_classify` :373) →
`_handle_vision` (:3353) → `route_vision_command` (:399). Triggers: "do this/that
on my screen", "take over/control/operate my screen", "fill this out". **But** this
class is only instantiated as the **fallback** if `ComputerUseControl` fails to
init (voice_assistant.py:721-727) — so under normal startup it never runs.

### 3. Known failure modes (from history)
- **RESOLVED:** S8 finding — loose bare-"yes"/"continue"/"proceed" resume + no TTL
  + `auto_approve=True` cascade (old `:326-337/:356`). Current code removed the
  in-router resume (comment :407-411): pause now arms the unified `vision_resume`
  gate, and `do_task` re-gates **every** destructive step via a single
  `approved_plan` (no blanket auto-approve). Fixed.

### 4. Safety gates (the TIGHT path)
- `_safety_block` (:222): scans the **initial task string** for `_BLOCKED_CONTEXTS`
  (system settings/keychain) and `_FINANCIAL`; requires a specific `_APPROVAL_PHRASE`
  to bypass.
- `_is_destructive(action)` (:241) joins **all** `action.values()` — so a click
  whose model-supplied `label` is "Send"/"Delete"/"Buy" **is** caught. Destructive
  step → `self._pending` → `_handle_vision` arms `vision_resume` (STRICT confirm +
  TTL). Consistent with the unified gate.
- **Caveat:** destructive-click detection depends on the model populating an
  accurate `label`; an unlabeled click slips through.

### 5. Permissions / environment
**Screen Recording** (screenshots) + **Accessibility** (pyautogui input).
`pyautogui.FAILSAFE=True`. If pyautogui import fails, `available=False` and every
action returns a skipped string.

### 6. Code-health flags
Comparatively clean. Its main problem is **strategic**: it holds the better gate
but is dormant (see §3 of Module 3).

---

## MODULE 3 — `tools/computer_use_control.py` (Anthropic Computer Use API) — ACTIVE DEFAULT

### 1. What it does today
Native Computer Use loop (`_TOOL_TYPE="computer_20241022"`, dedicated beta client
:69-78). Claude self-drives: screenshot/click/type/key/scroll/mouse_move/drag via
`_execute_action` (:118). `do_task` capped at `_MAX_STEPS=20` (:269); `resume`
(:390); `cancel` (:418); `capture_and_describe` (:244). Drop-in API-compatible with
VisionControl.

### 2. How it's invoked
Same `action_type="vision"` path — it **is** `self.vision_control` at runtime
(voice_assistant.py:718). So `_handle_vision`/`route_vision_command` drive it. Live
on voice + web. Reachable.

### 3. Known failure modes (from history)
Not separately red-teamed in TESTING_REPORT (it post-dates most sessions — PR #2,
commit bb101df). The gap below is found by static analysis this session.

### 4. Safety gates — ⚠️ **PRIMARY FINDING: clicks are not gated**
- `do_task` pauses only when
  `_is_destructive(action_type + " " + action_desc)` is true (:342), where
  `action_desc = action.get("text","") or str(action.get("coordinate",""))` (:341).
- For a **click** (`left_click`/`double_click`/etc.) there is **no `text`**, so
  `action_desc` is just the coordinate tuple string. `_DESTRUCTIVE_KEYWORDS`
  (send/buy/pay/delete/submit/…) can therefore **never** match a click. **Result:
  Claude clicking a "Buy", "Send", "Delete", "Confirm order", or "Submit" button
  executes with no confirmation.** Only `type`/`key` actions whose typed text
  contains a destructive word are gated. This is the **same bug class** as the
  browser bare-click/extract issue — and here it sits on the **default** Mac
  controller, guarding **irreversible** actions (purchases, deletions).
- `_safety_block` (:195) only scans the **initial task string**, not per step — a
  benign-sounding task ("tidy up this page") that navigates into a payment/settings
  screen is never re-checked.
- The paused-action gate that *does* exist (`type`-with-destructive-text) is wired
  through `_pending` → `vision_resume` like the legacy path, so when it triggers it
  is consistent; the problem is how rarely it triggers.

### 5. Permissions / environment
**Screen Recording** + **Accessibility** (pyautogui). Computer-use **beta header**
on a dedicated client. `pyautogui.FAILSAFE=True`. `_display_size` logical.

### 6. Code-health flags
- **Duplicated safety lists** "mirrored from vision_control.py" (comment :48) — and
  already **drifting**: vision has `reserve`/`confirm order`; CU lacks them. One
  source of truth needed.
- Inverted safety posture vs the dormant legacy module (§Architecture note).

---

## MODULE 4 — `tools/macro_recorder.py` (Quartz CGEventTap record / replay)

### 1. What it does today
- **Record:** `start_recording` (:103) installs a CGEventTap on a CFRunLoop in a
  background thread; `_on_event` (:145) captures left/right clicks (global coords),
  scroll deltas, and keydowns with modifier flags + Unicode char / special-key map.
- **Manage:** `stop_recording(name)` (:196), `name_last_recording` (:236),
  `list_macros` (:247), `delete_macro` (:344), `_bump_run_count` (:333).
- **Replay:** `replay(name, smart=True)` (:271) — "smart" brings the recorded app
  frontmost (`open -a` + 1.2s sleep) then replays every event via pyautogui
  (`_play_one` :304), inter-event delay capped at `_CAP_DELAY=3s`.

### 2. How it's invoked
`action_type="macro"` (keyword list :299, `_keyword_classify` :367-371) →
`_handle_macro` (:3374) → `route_macro_command` (:355). "run/play/replay my X
macro" → `replay()`. Live on voice + web (TESTING_REPORT S5 confirms web wiring).

### 3. Known failure modes (from history)
Only read-only macro commands were exercised live (S5: "what macros do I have",
"stop recording" no-op). Replay was never run against real state in testing.

### 4. Safety gates — ⚠️ **PRIMARY FINDING: none**
`replay()` executes **immediately** on a name match — **no confirmation, no
`_pending`, not wired to the unified gate.** A recorded macro can click and type
anything; "run my X macro" fires it outright. Mitigations are weak: the user
authored the macro, and a name must match a saved row. Compared to every other
destructive Mac action (close-everything, vision destructive step), macro replay is
the **only one with zero gate**.

### 5. Permissions / environment
**Accessibility** required for **both** record (CGEventTap) **and** replay
(pyautogui) — documented in the header (:14). No Screen Recording needed (no
screenshots). If pyautogui import fails, `available=False`.

### 6. Code-health flags
- **Absolute-coordinate replay.** Capture uses `CGEventGetLocation` (global points);
  replay uses pyautogui (logical points) — same coordinate space, so likely
  Retina-consistent, but **fragile to window moves, resolution changes, or a
  different display** between record and replay. "smart" only re-fronts the app; it
  does **not** re-anchor coordinates to the window, so a moved window misfires.
- `keycode_*` unmappable keys are **silently skipped** (:322) → lossy replay.
- `_play_one` (:304) wraps each step in a broad try/except that prints and
  continues — a failed/mis-landed step is swallowed and replay marches on.

---

## MODULE 5 — `tools/screen_watcher.py` (context injection + proactive agent)

### 1. What it does today
- **Context:** `get_active_app` (:21), `get_window_title` (:33, AX), `get_browser_url`
  (:51). `_watch_loop` (:141) polls fast context (app/title/url), clipboard
  (`_check_clipboard` :205), dwell triggers (:227), editor context (:270), terminal
  context (:358), and a periodic Claude-Vision screen summary (`_update_vision_context`
  :412 via `mac_controller.see_screen`). Exposed as `get_context`/`get_context_string`
  for system-prompt injection.
- **Proactive agent:** `enable_proactive_agent` (:435) + `_proactive_check` (:448) —
  surfaces "I noticed a terminal error… want me to diagnose?" on unacknowledged
  terminal errors, and stuck/loading-error states >30s. **Notify-only — does not act
  autonomously**, waits for confirmation.

### 2. How it's invoked
Started in voice_assistant (:683-688) and server (:449-450); context injected into
conversations (server :1788, voice :1119); proactive agent enabled at server :465.
Screen-awareness questions ("what's on my screen", clipboard, url) answered at
voice_assistant.py:1333-1368. It's a **read/context** module, not a command executor.

### 3 / 4. Failure modes & gates
No destructive surface; nothing to gate. Proactive agent only broadcasts.

### 5. Permissions / environment
**Screen Recording** (vision summary) + **Accessibility** (AX window titles) +
clipboard. If `mac_controller` is None, vision summary is silently disabled.

### 6. Code-health flags
- Periodic Claude-Vision summary = **ongoing token cost** while active.
- Broad try/except in the `_update_*` methods silently drops failures.

---

## DISPATCH / ROUTING SUMMARY
- `_keyword_classify` (voice_assistant.py:320) → `mac_control` / `vision` / `macro`
  / `accessibility`; action_type dispatch at :1295-1318; web mirror at
  server.py:1490-1530. All five modules reachable from **both** voice and web
  (corrected in TESTING_REPORT S5 — no module is web-dead).
- The only "wired-but-weak" analog of the browser bare-click bug is the **Computer
  Use click gate** (Module 3 §4) — reachable and active, but its destructive check
  can't see clicks.

---

## PRIORITIZED GAPS (ranked by broken-vs-working × user value)

### P1 — Real safety gaps on active, destructive paths
1. **Computer Use does not gate destructive clicks** (`computer_use_control.py:341-342`).
   The default Mac controller will click Buy/Send/Delete/Submit/Confirm buttons with
   no confirmation, because `_is_destructive` only sees typed text, never click
   targets. Highest priority: default path + irreversible actions. *Fix direction:*
   gate by the button/element label or screenshot OCR, or pause on **every** click in
   a financial/checkout/settings context; ideally route the pause through the existing
   `vision_resume` gate (already strict + TTL).
2. **Macro replay has no confirmation gate** (`macro_recorder.py:271`, route :380).
   The only destructive Mac action with zero gating. *Fix direction:* stage a
   `macro_replay` kind through the unified `_pending_message` gate (preview: macro
   name + action count + recorded app), mirroring `bulk_app_close`.

### P2 — Fragility / inverted posture
3. **Duplicated, drifting safety lists** across `vision_control.py` and
   `computer_use_control.py` (CU comment admits the mirror; `reserve`/`confirm order`
   already diverge). Consolidate into one shared constants module.
4. **Inverted safety posture:** the tighter gate lives in the dormant legacy module;
   the active Computer Use path is looser (consequence of #1). Worth an explicit
   decision: harden CU, or front it with the legacy gate.
5. **Macro absolute-coordinate replay** is fragile to window moves / resolution /
   display changes; "smart" replay only re-fronts the app, never re-anchors
   coordinates. Medium value (affects reliability, not safety).

### P3 — Lower
6. **Per-step `_safety_block` not applied** in either vision module — only the initial
   task string is screened, so a benign task that drifts into a payment/settings
   screen is never re-checked.
7. **Single-display assumption** in layouts/`_get_screen_size` — no multi-monitor or
   "move to display N".
8. **Broad error-swallowing** in `macro_recorder._play_one`, `screen_watcher._update_*`,
   and `mac_automations._apply_window_layout` hides real failures.
9. **Hardcoded app-name maps** (`PROCESS_NAMES`, `VARIANTS`) need manual upkeep.
10. **screen_watcher vision polling** is a standing Claude-Vision token cost while on.

### Already resolved (no action — verification only)
- Close-everything no-gate (S12) → now `bulk_app_close` strict gate. ✓
- Vision resume loose bare-yes / no-TTL / auto-approve cascade (S8) → now unified
  `vision_resume` gate + per-step re-gating. ✓
