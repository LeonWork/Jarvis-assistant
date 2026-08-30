# Jarvis Codebase & Project-State Audit — 2026-06-28

Read-only investigation. No code changed, nothing committed. File:line references
are to `~/Documents/jarvis` unless noted.

---

## 1. REPO STRUCTURE

### Top-level (`~/Documents/jarvis`)
- `main.py` — entry point; `run_text_mode()` / `run_voice_mode()` (main.py:73, 157).
- `core/` — conversation + intelligence layer (11 modules).
- `tools/` — integrations & capabilities (26 modules).
- `agents/` — autonomous agents: `control_agent.py`, `mac_agent.py`,
  `mac_controller.py`, `self_coder.py` (69 KB).
- `voice/` — voice pipeline; `voice_assistant.py` is **187 KB** (the monolith),
  plus `always_listener.py`, `speaker.py`, `wake_word.py`, `listener.py`.
- `web/` — `server.py` is **93 KB** (FastAPI + WebSocket + the Jarvis Console UI),
  `templates/`, `static/`.
- `config/` — `config.py`, Google creds/token, Spotify cache.
- `memory/` — `memory.py` (SQLite layer).
- `tests/` — voice-pipeline + deep tests.
- Stray dir literally named `{core,agents,tools,voice,mobile,memory,config,logs}`
  (a brace-expansion that never expanded — empty, harmless, but should be removed).
- `jarvis-repo.zip` (1.7 MB) checked into the working tree — likely shouldn't be there.
- Many report `.md`/`.txt` artifacts: `CURRENT_STATUS.md`, voice test reports, and
  several internal audit write-ups (the largest ~100 KB). Those internal audits are
  point-in-time assessments of a live personal instance and are not included in the
  public repository.

### Local sibling repos
- `~/Documents/jarvis-mobile` — Expo/React-Native app, own git repo. Last touched
  2026-06-24. `node_modules` present.
- `~/Downloads/jarvis-voice-ui` — standalone `index.html` (35 KB) + prompt notes.

### Module presence (all PRESENT as files)
| Area | File |
|---|---|
| self_coder | `agents/self_coder.py` |
| control agent (unified `do`) | `agents/control_agent.py` |
| workflow engine | `tools/workflows.py` |
| monitors | `tools/monitors.py`, `core/proactive_alerts.py` |
| pattern_gap_detector | folded into `voice/voice_assistant.py` (`pattern_gap_teach` kind) + `web/server.py` |
| phrase_learner | `tools/phrase_learner.py` |
| initiative layer | `tools/initiative.py` |
| mode system | `voice/voice_assistant.py` (`_focus_mode_on/off`, business/learn modes) |
| focus_timer | `voice/voice_assistant.py:589, 3281–3322` |
| morning_briefing | `core/proactive_alerts.py:407` |
| mission_manager | `tools/missions.py`, wired at `voice/voice_assistant.py:561, 667` |
| deep_research | `tools/research.py` (+ refs in self_coder / voice_assistant) |
| mac_automation | `tools/mac_automations.py` (33 KB) |
| screen_watcher | `tools/screen_watcher.py` |
| browser_agent | `tools/browser_agent.py` |
| vision_control | `tools/vision_control.py` |
| computer_use_control | `tools/computer_use_control.py` (Computer Use API) |
| macro_recorder | `tools/macro_recorder.py` |
| skill_library | `tools/skill_library.py` |
| gmail/calendar | `tools/gmail_calendar.py` (41 KB), `tools/gmail.py` (read/modify), `tools/auth_google.py` |
| security / pending-message gate | `voice/voice_assistant.py` (unified gate), `web/server.py` |
| accessibility control | `tools/accessibility_control.py` (40 KB) |
| imessage / instagram / spotify / workspaces | present in `tools/` |

### Stubbed / partial / scaffolding (flagged)
- **Gmail send via voice is a hard stub**: `voice/voice_assistant.py:1983`
  `'gmail': self._send_pending_gmail_stub  # SCAFFOLDING`; the stub at
  :2024–2041 returns `"[gmail stub] Would send to …"` and **does not send**.
  Note: this is the *voice-dispatched compose/send* path; the **gmail_reply**
  path is real (see §3).
- **Instagram send is a hard-stop stub**: `voice/voice_assistant.py:2019` —
  `_handle_instagram` deliberately blocked.
- Remaining grep hits for "placeholder/stub" are `{{param}}` template placeholders
  in `skill_library.py` / `control_agent.py` and a Gmail reply prompt guard
  (`gmail_calendar.py:280`) — **not** unfinished code.
- No `TODO`/`FIXME`/`NotImplementedError` markers found in `core/tools/agents/voice/web`.

---

## 2. RECENT GIT HISTORY (last 30, newest first)

Attribution: **Leon / <redacted-email>** (see §4).

### Infra / merges
- c3c4fc9 (06-26) Merge PR #4 reconcile-control-vision
- e12f76e (06-26) Merge PR #3 unified-control-agent
- 5d4d5b1 (06-26) Merge PR #2 mac-control-brainstorm
- 2485cb8 (06-26) resolve gh by absolute path + LaunchAgent PATH `/opt/homebrew/bin`

### Features
- 733a2c9 (06-26) reconcile unified control agent with Computer Use + action log
- 43f41e2 (06-26) unified `do(goal)` control agent + skill library + hardened self-coder push
- bb101df (06-27*) Mac control — Computer Use API, Shortcuts, remote screen, action rollback
- 6492663 / 45e5a46 (06-25/26) Claude→ElevenLabs streaming pipeline (~60% latency cut)
- f1352e3 (06-22) Jarvis Console web UI + `/api/agenda`
- 3507f6b (06-20) Gmail archive + mark read/unread + active-thread pronoun tracking
- 77e7e84 (06-20) Gmail read-only integration + thread prioritization

### Fixes
- ac41307 (06-25) calendar NL parsing — day/AM-PM/conflict detection
- 8fda70c (06-25) explicit mode-exit command; focus-mode DND fix
- e7f40b5 (06-25) generalize pending-action gate with **TTL** across vision/initiative/bulk/pattern-gap/contact; fix mission-learn event-loop freeze
- b950c51 (06-24) close Gmail reply auto-send gap → unified pending-message gate; restrict network exposure

### Test/audit journal (06-24 → 06-25)
- 12 dated "test: session N" commits + "audit:" commits — an extensive red-team log.
  Recurring themes recorded in messages: **stale-pending no-TTL was the dominant root
  cause** (now addressed), instant-map substring false-positives, mode-misroutes,
  cough detector over-suppressing barge-in.

\* commit bb101df carries date 06-27 but sits below 06-26 commits (rebase/author-date skew).

---

## 3. FEATURE COMPLETENESS

### Proactive context injection (editor/terminal → Claude) — **PRESENT**
- `core/editor_context.py` (19 KB): reads VS Code/Cursor `state.vscdb`
  (`_active_file_from_db` :121), window-title fallback (:146), language detection,
  terminal tail (`_read_terminal_tail` :194), error/test analysis
  (`_analyze_terminal` :213, pytest summary parse :233–251). `get_snapshot()` :92.
- `core/ambient_context.py` (15 KB): frontmost app, browser URL, terminal cwd,
  meeting detection (:89), 15s poll engine (`AmbientContextEngine` :185), injected
  into the system-prompt volatile suffix.
- Header comment (editor_context.py:21) states it's injected by
  conversation_manager into the volatile suffix. **Present and substantial.**

### Commitment + accountability tracker — **PRESENT (complete)**
- `core/commitment_tracker.py` (16 KB). Two-stage extraction: regex Stage-1
  (`COMMITMENT_PATTERNS` :45–51 includes `I'll`, `my goal is`, `remind me to`, etc.),
  Haiku Stage-2 (`_extract_with_haiku` :221).
- SQLite storage: `_ensure_table()` :61 (`CREATE TABLE commitments`), `add_commitment`
  :89, `get_open_commitments` :78, `mark_status` :119, `snooze` :130, fuzzy match :141.
- **9pm debrief**: `build_debrief()` (commitment_tracker.py:393) consumed by
  `CommitmentDebriefAlert` in `core/proactive_alerts.py:473` with `FIRE_HOUR = 21`
  (:479), fire-window check :487, hands accepted items to
  `va._start_commitment_review` (:500). Morning count via `morning_commitments_line()`
  wired into the 8am briefing (proactive_alerts.py:453). **Fully wired.**

### VS Code/Cursor deep integration — **PRESENT**
- Same `editor_context.py`. Active file (:121/:146), live error/diagnostic state +
  per-file spoken-error cooldown (`ERROR_ANNOUNCE_COOLDOWN = 300` :65), last test-run
  result (:233–251), full-file inject under 200 lines (`FULL_CONTENT_MAX_LINES` :60).
  Covers VS Code **and** Cursor (`_APP_SUPPORT/Cursor/...workspaceStorage` :52).

### Security: unified `_pending_message` gate, exact-phrase confirm, TTL — **PRESENT**
- Single staging slot in `voice/voice_assistant.py`: `_stage_pending_message` :1648,
  `_pending_message_check` :1687, `_confirm_pending_send` :1741.
- **Dual TTL**: `_PENDING_TTL_SECONDS = 120` and `_PENDING_TTL_TURNS = 4`
  (:1543–1544); expiry check `_pending_expired` :1678–1683; stale sends silently
  dropped before firing (:1716, :1763).
- Exact confirm-phrase routing (send/cancel) drives the executor; non-send kinds
  (`pattern_gap_teach`, `contact_lookup`, `calendar_create`, `initiative_accept`,
  bulk ops) fold into the same gate via `_stage_pending_action`.
- Integrations stage through it: `gmail_calendar.py:887` (gmail_reply),
  `gmail.py:576` and `gmail_calendar.py:788` (`_stage_pending_action`),
  web path `web/server.py:1267–1274, 1916–1953`. **Consistent, single-gate design.**

### JARVIS_API_TOKEN enforcement on LAN — **PRESENT**
- `web/server.py`: `_ensure_api_token()` :109 auto-generates a 32-byte urlsafe token
  and persists to `.env` (:113–121). `_valid_token()` :133.
- **HTTP guard** middleware `_http_token_guard` :652 rejects non-loopback requests
  lacking `?token=`/`X-Jarvis-Token`; loopback exempt.
- WebSocket path enforces the same (:1141 comment + checks).
- **Caveat:** loopback is fully exempt by design — anything on `127.0.0.1` bypasses
  the token. Fine for a single-user Mac; worth noting for the threat model.

---

## 4. KNOWN OPEN ISSUES

### Plist disappearance — **ONE deletion captured, since restored; currently present**
Raw from `~/jarvis-plist-watch/`:
- `fswatch.log`: at **2026-06-25 22:58:33** —
  `…/com.jarvis.assistant.plist IsFile Removed`. Re-created **2026-06-26 21:43:40**
  (`Created`), then an atomic rewrite **2026-06-26 23:26:06** (`.tmp.* … Renamed`,
  consistent with a tool writing the plist via temp-file-rename).
- `poll.log`: `*** TRANSITION present -> MISSING ***` at **2026-06-25 22:58:38**,
  stayed MISSING through ~23:47 on 06-25 (lines 194–223+). Now continuously
  `present` (tail shows `present` every 30s through 2026-06-28 18:23).
- `snapshot_20260625_225838.txt` was taken at the moment of the deletion.
- **No `eslogger.log` file exists** — the ES-logger watcher
  (`com.jarvis.plistwatch.eslogger.plist` / `eslogger_watch.sh`) is installed but
  produced no output file, so we have **no attributed culprit PID** for the deletion.
- Interpretation (factual): exactly one real removal at 06-25 22:58, ~22h outage,
  restored 06-26 21:43. The atomic rename at 23:26 suggests the LaunchAgent install
  path (or self_coder/LaunchAgent PATH fix commit 2485cb8 at 06-26 23:26) rewrites
  it. Cause of the original 22:58 deletion remains uncaptured by eslogger.

### Token tracking — **wired correctly; "0" is a per-process artifact, not a bug**
- `core/api_client.py:166–189` accumulates `_global_tokens` (input/output/cost/
  cache_read/cache_write/last_call) on every non-stream response.
- `get_token_stats()` :57 returns it; `web/server.py:851, 871–875` exposes
  `session_tokens`, `session_cost`, `last_call_tokens`, cache counts.
- **Why it can read 0:** `_global_tokens` is module-global, **per Python process**,
  and **reset on start** (`reset_token_stats` :61). If the web server displays its own
  process's counter while Claude calls happen in the same process it climbs; but a
  freshly (re)started server, or any **streaming** call (the new Claude→ElevenLabs
  streaming path returns the stream context directly at api_client.py:159–160 and
  **bypasses the usage accounting block**), contributes **0**. Since the latency work
  moved the hot path to streaming, the headline counter can legitimately sit near 0.
  → Likely fix area: account usage on the streaming path too. (Reported, not changed.)

### ElevenLabs quota — **handled in code; fallback path exists**
- `voice/speaker.py:375`: on `401` with `"quota"` in the reason →
  `"🔇 ElevenLabs quota exhausted — switching to Mac voice"` (:377). So the code
  degrades gracefully to the macOS voice. No standing quota error in logs was
  inspected here; only the handler was confirmed present. Billing not checked (as asked).

### Git config — commits attributed to:
- `git config --global user.name` → **Leon**
- `git config --global user.email` → **<redacted-email>**
- Matches the last 30 commits' author. (Note the git-config spelling and the
  session's spelling differ in capitalisation only — same address.)

### Focus-mode barge-in / quiet_mode — **NOT extended to the barge-in monitor**
- `quiet_mode` is only consulted in **post-transcription routing**:
  `always_listener.py:697` (`if self.quiet_mode:`) and the debug line :694.
- The **live barge-in monitor** (always_listener.py:360–375) fires purely on RMS vs
  the learned echo gate (`if rms > self._barge_gate:` :367) with **no quiet_mode /
  ui_muted / DND check**. So loud room noise still triggers barge-in (cough-check
  window) even in quiet/focus mode.
- Focus mode itself only sets the **listener's `do_not_disturb`** flag
  (`_focus_mode_on` voice_assistant.py:2671–2673), which gates routing, **not** the
  barge-in RMS monitor.
- **Conclusion: confirmed — quiet_mode gating still only affects the routing/status
  field, not the barge-in monitor.** (Matches the open-issue hypothesis.)

---

## 5. GMAIL / CALENDAR STATE (Phase 7)

### OAuth scopes — **FULL access already granted** (key finding)
`config/google_token.json` actually holds **all 5** scopes (verified via JSON parse;
the file lists readonly first, which a naive grep truncates to):
```
gmail.readonly, gmail.send, gmail.modify,
calendar.readonly, calendar.events
```
`refresh_token` present. `SCOPES` in `tools/gmail_calendar.py:34–45` matches.
→ The earlier belief that the token is "read-only" is **stale** — send + modify +
calendar.events are live on the current token.

### Gmail functions that exist
**`tools/gmail.py`** (read + reversible modify only; explicitly *not* send — header
comment :8):
- `list_recent_threads` :74, `get_thread` :134, `prioritize_threads` :294,
  `summarize_priority_inbox` :320.
- Reversible writes (gmail.modify): `archive_thread` :429, `mark_read` :435,
  `mark_unread` :439, bulk `archive_threads` :443 / `mark_read_threads` :449,
  `promotional_threads` :453, `handle_modify_command` :510.

**`tools/gmail_calendar.py`** (the send-capable class):
- `send_email(to, subject, body, confirm=True)` :213
- `draft_reply(email, reply_body)` :242
- `send_reply(email, reply_body, confirm=True)` :293
- Calendar: `create_event` :451, plus conflict detection (`find_conflicts`) and the
  NL create flow around :760–805.

### Wired into the pending-action gate vs not
- **Gmail reply → WIRED.** The NL reply flow stages through the unified gate as
  `kind="gmail_reply"` (`gmail_calendar.py:887`, `_stage_pending_message`); send fires
  only after exact-phrase confirm via `_confirm_pending_send`. The 06-24 commit
  b950c51 closed the auto-send gap.
- **Gmail compose/send (fresh email) → NOT wired (stub).** Voice dispatch for
  `kind="gmail"` hits `_send_pending_gmail_stub` (voice_assistant.py:1983, 2024) which
  only returns `"[gmail stub] Would send…"`. So arbitrary "send an email to X" via
  voice is **scaffolding, not functional** — even though `send_email()` exists in
  `gmail_calendar.py` and the scope is granted.
- **Calendar create → WIRED** through `_stage_pending_action` with conflict-aware
  confirmation (`gmail_calendar.py:788`); direct create only when no conflict
  (explicit command).
- **Archive / mark / bulk → WIRED** via `_stage_pending_action` / bulk-active gate
  (`gmail.py:576`, `gmail_calendar.py` bulk path).

### Net Phase-7 picture
The hard blocker for "send new email by voice" is **not** OAuth (scope is live) — it's
the deliberate stub at voice_assistant.py:2024. Replacing that stub with a call to
`GmailCalendar.send_email(..., confirm=...)` staged through the existing
`gmail_reply`-style gate is the remaining work; the reply path is a working template.

---

## Summary of the highest-signal findings
1. **OAuth is already full** (send/modify/calendar.events on the live token) — Phase-7
   planning can assume send capability without a re-auth.
2. **Voice "compose & send email" is a stub** (voice_assistant.py:2024); reply, archive,
   calendar-create are real and gated.
3. **Token counter reads ~0 because the streaming hot path skips usage accounting**
   (api_client.py:159) and the counter is per-process/reset-on-start — not a display bug.
4. **Barge-in still ignores quiet_mode** (always_listener.py:367 fires on RMS only);
   focus mode only sets listener DND, which gates routing, not barge-in.
5. **Plist was really deleted once (06-25 22:58), down ~22h, restored 06-26 21:43**;
   eslogger captured nothing, so the original culprit is still unidentified.
6. Pending-action security model is unified and TTL-bounded (120s / 4 turns) — solid.
7. Cleanups worth noting: stray `{core,agents,…}` dir, committed `jarvis-repo.zip`.
