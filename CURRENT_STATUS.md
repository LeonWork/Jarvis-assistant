# JARVIS — Session Status Report
**Updated:** 2026-06-11 (Phase 6/7 in progress)
**Branch:** `main`
**Say to resume:** "Read CURRENT_STATUS.md and continue where we left off"

---

## 1. Phase 5 — Complete ✅

### What's working:
- ✅ iMessage — send, read, draft, approval flow, fuzzy contact matching, scheduled sends, verbatim message content
- ✅ iMessage routing — both voice pipeline and chat UI use _keyword_classify for consistent routing
- ✅ Weather — live Open-Meteo API, correct Calgary temperature, 10-min cache
- ✅ Barge-in — tuned (BARGE_IN_FRAMES=4, GRACE_FRAMES=22, BARGE_IN_FACTOR=1.8, gate capped at 800)
- ✅ Stale transcript queue — transcripts older than 3s with low RMS discarded
- ✅ Mute button — physical UI button, ui_muted flag separate from voice quiet_mode
- ✅ Auto-restart — watch.sh with fswatch watches .py files, restarts on save
- ✅ Deepgram streaming STT — always listening, conversational window 10s
- ✅ ElevenLabs TTS — quota exhausted, falling back to Mac TTS until topped up
- ✅ Gmail + Calendar — connected, auto-refresh
- ✅ Spotify — connected, play/pause/skip/volume
- ✅ Mac control — apps, volume, screenshots, notes, workspaces
- ✅ Web UI — live stats (battery, CPU, RAM, weather, Spotify, calendar)
- ✅ Multi-client sync — web + iPhone see all messages simultaneously
- ⏸ Instagram DMs — paused (Graph API limitation for personal accounts, not business inbox)

---

## 2. Phase 6 — In Progress 🔄

### What's built:

#### agents/self_coder.py — SelfCoder
- Agentic loop with 5 tools: read_file, write_file, run_bash, list_files, git_commit
- Uses claude-fable-5 (MODEL_COMPLEX) — full code intelligence
- Max 20 iterations per task with full tool loop
- `execute_task(task)` — general coding task
- `fix_from_logs()` — reads jarvis_error.log + jarvis.log, diagnoses and fixes
- `research_and_learn(topic)` — web search + writes knowledge base to memory/knowledge/
- `git_commit(message)` — commit current changes

#### tools/workflows.py — WorkflowEngine
- Stored procedures in jarvis.db (workflows table)
- Step types: message (iMessage), email (Gmail), research, claude, notify
- `save_workflow()`, `load_workflow()`, `list_workflows()`, `run_workflow()`

#### tools/monitors.py — ProactiveMonitor
- Monitor 1: Email urgency (every 15 min) — scans for urgent keywords, notifies once per email
- Monitor 2: Calendar upcoming (every hour) — 25-min heads-up for events
- Monitor 3: Log error (every 5 min) — detects new errors in jarvis_error.log
- All monitors use voice_ui_emit to push spoken + UI notifications

#### Pattern gap detector (voice/voice_assistant.py)
- When `_dispatch_action()` returns None AND Claude signals a capability gap,
  Jarvis now asks: "I don't know that phrase yet. What should it mean?"
- User can answer with "it means [command]" or "say [response]" and Jarvis stores it as a learned phrase
- User can still request "add a handler" / "code it" to invoke SelfCoder for a real capability
- State stored in `self._pattern_gap`

#### tools/phrase_learner.py — Manual phrase learning / aliases — NEW
- Durable `learned_phrase_aliases` table stores exact phrase aliases and fixed response aliases
- Voice and web both understand teaching patterns:
  - `when I say [phrase], I mean [command]`
  - `when I say [phrase], say [response]`
  - unknown phrase follow-up: `it means [command]`
- Learned phrases are normalized so "hey Jarvis [phrase]" maps cleanly
- Learned aliases are included in memory context and visible via learned-pattern queries

#### tools/initiative.py — Approval-gated Jarvis initiative — NEW
- Jarvis can notice learning/building opportunities in normal conversation and ask permission to begin
- Examples:
  - "I'm thinking about Amazon FBA" → offers to start a learning pack
  - "How would I get started with local lead gen?" → offers learning/playbook setup
  - "I wish Jarvis could organize my downloads folder" → offers to draft/test a capability
- Suggestions are cooldown-logged in `initiative_log` so Jarvis does not nag about the same idea repeatedly
- Approval responses (`yes`, `go ahead`, `get started`) route into MissionManager learning or SelfCoder test-fix flow
- Rejections (`not now`, `skip`, `cancel`) are remembered as rejected

#### Adaptive UI Mode System — NEW
- `web/server.py` tracks `_jarvis_mode` and broadcasts `mode_change` events over WebSocket
- `/api/status` now includes `"mode"`
- UI panels in `web/templates/index.html` use `data-modes` and smooth mode transitions
- Header has a live mode indicator
- Supported modes now include idle, research, coding, calendar, music, messaging, focus, business, mission, and learning
- Mode-specific panels added:
  - Deep Research progress panel
  - iMessage draft/approval panel
  - Focus timer overlay
  - Now Playing music panel
  - Calendar panel
  - Business Command Center panel
- Chat/voice action routing sets modes for iMessage, Spotify, research, calendar, focus, business, and learning
- Research mode shows topic, percent, subtopics, cost, and elapsed time

#### Focus Timer — NEW
- `focus timer`, `pomodoro`, `focus for`, `work for`, etc. trigger focus mode
- Voice assistant turns on DND/UI mute while focus timer runs
- UI shows a full-screen focus overlay with countdown
- `stop focus timer`, `cancel focus`, and `end focus` stop the timer and return to idle

#### Morning Briefing Auto-Fire — NEW
- `config/config.py` now has:
  - `MORNING_BRIEFING_TIME = "08:00"`
  - `MORNING_BRIEFING_ENABLED = True`
- Server starts a morning briefing scheduler in lifespan
- Briefing includes weather, calendar, inbox, and now a money move from Mission Center
- Voice/web commands can set briefing time or toggle it:
  - `set briefing time to 7am`
  - `morning briefing`
  - `daily briefing`

#### tools/missions.py — MissionManager / Business Command Center — NEW
- Durable mission/operator brain backed by jarvis.db
- New tables:
  - `missions`
  - `mission_tasks`
  - `business_opportunities`
  - `domain_packs`
  - `action_proposals`
- `/api/business` returns missions, open tasks, opportunities, learning domains, proposals, selected mission detail, and next move
- Commands:
  - `business command center`
  - `mission mode`
  - `operator briefing`
  - `daily money move`
  - `new mission [title]`
  - `make me a mission`
  - `make me a mission about [topic]`
  - `learn [domain]`
  - `track opportunity [idea]`
  - `mission detail [id/title]`
  - `approve proposal [id]`
  - `reject proposal [id]`
- `learn [domain]` creates a domain learning pack, a learning mission, and an approval-gated proposal for a 30-day experiment mission
- `make me a mission` now creates a default "First money-making experiment" mission instead of falling through to a generic "Done."
- Business HUD shows next move, mission/task/idea counts, active missions, selected mission tasks, and pending proposals

### New voice commands:
| Command | Action |
|---|---|
| "Jarvis fix yourself" | Read logs + fix most recent error |
| "Jarvis read your logs" | Same as above |
| "Jarvis check your logs" | Same as above |
| "Jarvis debug yourself" | Same as above |
| "Jarvis what's broken" | Same as above |
| "Jarvis learn about [topic]" | Deep research → knowledge base file |
| "Jarvis research [topic]" | Same as above |
| "Jarvis add a feature [description]" | Execute coding task |
| "Jarvis commit your changes" | git add -A + commit |
| "Jarvis push to github" | git commit (push requires manual push) |
| "Jarvis run my [name] workflow" | Execute named workflow |
| "Jarvis what workflows do I have" | List saved workflows |
| "Jarvis business command center" | Enter business mode and show missions/next move |
| "Jarvis operator briefing" | Summarize active missions, tasks, proposals, and next move |
| "Jarvis daily money move" | Get one concrete money-focused action |
| "Jarvis make me a mission" | Create a default money-experiment mission |
| "Jarvis make me a mission about [topic]" | Create a mission for that topic |
| "Jarvis learn [domain]" | Build a domain learning pack + mission + proposal |
| "Jarvis approve proposal [id]" | Approve and execute a pending mission proposal |
| "Jarvis when I say [phrase], I mean [command]" | Teach a phrase alias |
| "Jarvis when I say [phrase], say [response]" | Teach a fixed response |
| "yes / go ahead / get started" after an initiative prompt | Start the proposed learning/building task |
| "not now / skip / cancel" after an initiative prompt | Reject the proposed task |

---

## 2b. Phase 7 — Browser + Screen Control (NEW)

Three new "hands" let Jarvis act on the web and the desktop, wired through the
same keyword classifier and `_dispatch_action()` routing as every other tool.

#### tools/browser_agent.py — BrowserAgent (Playwright)
- Persistent headed Chromium driven from Jarvis's sync handlers via a dedicated
  asyncio loop in a background thread (`run_coroutine_threadsafe`). One tab is
  kept alive across commands.
- `navigate`, `click`, `type_text`, `press`, `scroll`, `screenshot`,
  `extract_text`, `fill_form`, `wait_for`, `close`, `current_url`, `status`.
- **Vision-assisted clicking:** when CSS/text/role selectors fail, it screenshots
  the page, asks Claude Vision for the element's pixel coordinates, and clicks by
  position (`page.mouse.click`). The vision call runs in the calling thread so the
  browser loop never blocks.
- **Session persistence:** cookies/storage saved to `memory/browser_state.json`
  (Playwright `storage_state`) so logins survive restarts.
- `browser_history` table logs every action; surfaced at `/api/browser`.
- Voice/web: "go to [site]", "search for [thing] on [site]", "click [thing]",
  "type [text]", "scroll down", "read the page", "close the browser".
- Requires `playwright` + `python3 -m playwright install chromium`. If absent,
  every browser command returns a friendly install hint (no crash).

#### tools/vision_control.py — VisionControl (screen acts, not just observes)
- Loop: `screencapture` → Claude Vision → JSON action plan → execute via PyAutoGUI
  → re-screenshot, up to 12 steps.
- **Retina mapping:** measured scale factor (2.0 here) divides image-pixel coords
  to PyAutoGUI logical points.
- `execute_plan`, `do_task`, `resume`, `cancel`.
- **Safety:** System Settings/Preferences and financial/banking screens are
  blocked unless the command says "I approve"; destructive steps (send/buy/pay/
  delete/submit…) pause and wait for "go ahead" (pending plan stored on the
  instance; `_on_command_inner` intercepts the follow-up).
- Voice: "do [task] on my screen", "handle this for me", "fill this out".

#### tools/macro_recorder.py — MacroRecorder (record/replay)
- Records real clicks, keystrokes (unicode + modifiers + special keys), scrolls,
  and frontmost-app context via a macOS Quartz `CGEventTap` on a background
  CFRunLoop — no third-party capture dependency.
- Stores named macros in the new `macros` table with natural inter-event timing.
- Replay via PyAutoGUI with the recorded delays; **smart replay** brings the
  recorded app to the front first so coordinates land where captured.
- `start_recording`, `stop_recording(name)`, `replay`, `list_macros`,
  `delete_macro`.
- Voice: "start recording", "stop recording, call it [name]", "run my [name]
  macro", "what macros do I have".
- Needs Accessibility permission (System Settings → Privacy & Security →
  Accessibility → Terminal/Python) for both capture and replay.

#### Wiring
- `KEYWORD_ACTIONS` gained `browser`, `vision`, `macro`; `_keyword_classify` has
  precedence rules so macro beats the generic "run my " workflow pattern, vision
  excludes screen-awareness questions ("what's on my screen"), and browser web
  verbs beat mac_control's app "open ".
- `_dispatch_action()` routes the three new types to `_handle_browser` /
  `_handle_vision` / `_handle_macro`. All accept a `progress_callback`.
- `web/server.py` websocket handler runs them off-thread and streams progress to
  chat clients; `/api/status` includes a `browser` block; `/api/browser` returns
  status + recent history.
- `web/templates/index.html` has a BROWSER CONTROL panel (`data-modes="browser,
  vision"`) showing state, current URL, and a live activity feed.

## 3. Start Here Next Session

### Remaining Phase 6 work:
- Test self-coder on a real bug fix
- Create first real business workflows (morning briefing, client follow-up)
- Wire workflow_engine.notify_fn so workflow "notify" steps actually speak
- Consider: schedule-based workflow triggers (cron-style)
- Git push support exists through Codex/manual workflow; consider adding approval-gated in-app voice push
- Test pattern gap detector on an unknown command end-to-end
- Add a self-coder reflection log so Jarvis records what changed, what he learned, and what new capability exists after each code task
- Replace whole-file self-coder writes with patch-based edits and touched-file staging

### Phase 7 — Business Intelligence (proposed)
- Expand Mission Center into a true operator:
  - mission progress scoring
  - due dates and reminders
  - lead tracking
  - revenue/expense tracking
  - supplier/client follow-up workflows
  - domain-specific tools loaded on demand, e.g. Amazon FBA, SaaS, freelancing, content, local lead gen
- Add screen awareness:
  - summarize current page
  - extract tasks from visible content
  - compare products/opportunities
- Add approval-gated autonomy:
  - Jarvis proposes actions
  - user approves/rejects
  - Jarvis executes via workflows/self-coder/tools

---

## 4. Quick Reference

### Start everything
```bash
# Backend
~/Documents/jarvis/jarvis_ctl.sh start

# File watcher (only while developing)
~/Documents/jarvis/watch.sh

# Web UI
open http://localhost:8000

# Live logs
tail -f ~/Documents/jarvis/logs/jarvis.log
```

### Repos
- Backend: https://github.com/LeonWork/jarvis (branch: main)
- Mobile: Local only at ~/Documents/jarvis-mobile

### Key files
- agents/self_coder.py — self-coding agent (NEW Phase 6)
- tools/workflows.py — workflow engine (NEW Phase 6)
- tools/monitors.py — proactive monitors (NEW Phase 6)
- tools/missions.py — Mission Center, business command center, learning packs, proposals
- tools/phrase_learner.py — manual phrase aliases and learned speech patterns
- tools/initiative.py — approval-gated proactive learning/building suggestions
- voice/voice_assistant.py — keyword classifier, iMessage handler, gap detector
- voice/always_listener.py — Deepgram pipeline, barge-in logic
- web/server.py — WebSocket handler, routing, stats API
- tools/imessage.py — contact resolution, send, schedule, fuzzy matching
- tools/research.py — weather (Open-Meteo), web search, cache
- config/config.py — all tunable constants

### ElevenLabs
- Quota exhausted — top up at elevenlabs.io
- Falling back to Mac TTS (Daniel voice, 185 WPM)
- Once topped up, ElevenLabs resumes automatically on next restart
