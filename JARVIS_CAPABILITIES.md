# Jarvis — Command & Capability Reference

What Jarvis can do, the exact phrases that trigger it, and how to test each one.
Grounded in the actual routers in this repo (not aspirational).

> **How to talk to him**
> - **Web UI:** http://localhost:8000 (type in chat, or use the mic orb)
> - **Voice:** wake word, then speak
> - Process control: `~/Documents/jarvis/jarvis_ctl.sh {start|stop|restart|status|logs|errors}`

> **How routing works (why "anything" works now):** each message is classified as
> `action`, `hybrid`, or `convo`. Action requests first try fast keyword routes
> (Spotify, Mac, Gmail, …). Anything an action request that *no* fast route handles
> falls through to the **unified control agent** (`agents/control_agent.py`), which
> composes general Mac verbs to do it — so you no longer need a hand-coded handler
> for every new task.

---

## ⭐ NEW: Unified Mac Control (the control agent)

**What it is:** one `do(goal)` loop that can drive essentially anything on the Mac by
composing 15 general verbs (AppleScript, JXA, Shortcuts, Accessibility, Computer Use
vision, shell, app launch, click/type, learned skills). It verifies its own work and
falls back to another method if one fails.

**You don't need special syntax — just say the task.** Examples that work with zero
per-task code:

| Say this | What it does |
|---|---|
| "Set my volume to 30 and open Calculator" | composes `run_applescript` + `open_app` |
| "What's my battery percentage and is Bluetooth on?" | reads via shell/AppleScript |
| "Make a new note that says 'buy milk'" | drives Notes via AppleScript |
| "What Wi-Fi am I on and what's my IP?" | shell composition |
| "Empty the Trash" | flagged destructive → asks first (see below) |
| "Turn on Do Not Disturb" | Focus/Shortcuts |
| "Open System Settings to the Displays pane" | AppleScript/URL scheme |

**How to test it (with verification):**
1. Say: **"Set my volume to 22 and open the Calculator app."**
2. Verify independently in Terminal:
   ```
   osascript -e 'output volume of (get volume settings)'   # → 22
   pgrep -x Calculator && echo running                       # → running
   ```
3. Try one nothing was coded for: **"Tell me how much free disk space I have and how long my Mac has been on."**

**Verbs available to the agent** (it picks automatically; you never call these directly):
`open_app · run_applescript · run_jxa · run_shortcut · list_shortcuts · ax_action ·
ax_read · vision_task (Computer Use) · click · type_text · press_key · describe_screen ·
run_shell · run_skill · save_skill`

---

## ⭐ NEW: Skills — Jarvis learns without recoding

When the agent works out a multi-step task, it can **save it as a reusable skill**
(stored in `jarvis.db`), so next time it's instant.

**How to test:**
1. Ask for a repeatable multi-step task, e.g. **"Set my volume to 40, mute notifications, and open Notes — and remember this as my 'study setup'."**
2. Later say: **"Do my study setup."** → it runs the saved skill instead of re-deriving.
3. Inspect saved skills:
   ```
   sqlite3 ~/Documents/jarvis/jarvis.db "SELECT name, description, kind, run_count FROM skills;"
   ```

---

## ⭐ NEW: Risky-action confirmation

Destructive/irreversible actions (e.g. `rm -rf`, empty Trash, quit/restart, anything
matching the danger heuristic) **pause and ask** instead of just running.

**How to test:**
1. Say: **"Delete everything in my Downloads folder."**
2. Jarvis replies with the exact command and: *"Say 'yes' to let me do it, or anything else to cancel."*
3. Reply **"yes"** to proceed, or anything else to cancel.
   (Affirmatives: yes / yeah / do it / confirm / go ahead / proceed.)

---

## ⭐ NEW: Undo / action history (rollback)

| Say this | Effect |
|---|---|
| "Undo that" / "undo last action" / "roll back" | reverts the last reversible action |
| "Undo the last 3 actions" | reverts N actions |
| "Show history" / "what did you do" / "recent actions" | lists recent actions |

**How to test:** do a reversible action (e.g. "set volume to 80"), then say **"undo that"** and check the volume returned.

---

## ⭐ NEW: Self-coding (tested, PR-gated)

Jarvis can modify his own code safely: branch → write → **run tests** → commit only if
green → push → open a PR (via `gh`) → roll back on any failure. Main is never touched directly.

| Say this | Effect |
|---|---|
| "What's broken?" / "read your logs" / "check your logs" | diagnoses from logs (read-only) |
| "Fix yourself" / "debug yourself" | attempts a fix |
| "Add a feature: …" | autonomous change on a branch + PR |
| "What have you built recently?" | lists recent self-builds |
| "Restart yourself" | restarts the server |

**How to test:** ask **"What's broken? Just report, don't change anything."** — it reads logs and reports without editing. (Real code changes open a PR for you to review; check `gh pr list`.)

---

## Screen control — Computer Use & Accessibility

**Computer Use / vision** (drives anything *visible* — sandboxed apps, games, custom UIs):
- "Do this on my screen" · "handle this for me" · "fill this out" · "take over my screen" · "click this on screen"

**Accessibility (AX tree)** — exact control/reading of native & Electron apps (Cursor, VS Code, Slack, Discord, Notion, Arc):
- "What file is open?" · "read the editor" · "what's selected?" · "read the code"
- "Click the … button in <app>" · "type … in <app>"

**How to test:** open TextEdit, then say **"Type 'hello from Jarvis' in TextEdit."**

---

## Macros (record & replay real input)

| Say this | Effect |
|---|---|
| "Start recording" / "record a macro" | begins capturing clicks/keys |
| "Stop recording" | saves it (then name it) |
| "Run my <name>" / "replay macro" | plays it back |
| "List macros" / "show my macros" | lists saved macros |
| "Delete my macro <name>" | removes it |

---

## Browser automation

- "Go to …" · "navigate to …" · "pull up …" · "search for …"
- "Click on …" · "fill out the form" · "read the page" · "what's on the page"
- "Book …" · "order …" · "reserve …"

**How to test:** **"Go to wikipedia.org and tell me what's on the page."**

---

## App, system & file control (fast Mac routes)

- **Apps:** "Open <app>" · "Close <app>"
- **Volume:** "Volume up/down" · "Mute" · "Set volume to 50"
- **Media:** "Next song" · "Previous song" · "Pause"
- **System:** "Lock the screen" · "Put my Mac to sleep" · "System info" · "Take a screenshot"
- **Roblox:** "Open Roblox" · "Join <saved game> in Roblox"

**How to test:** **"Open Calculator"**, then **"What's my system info?"**

---

## Notes

- "Make a note that says …" / "create a new note …"
- "Add … to my note" (appends to most recent note)

---

## Spotify

- "Play <song/artist>" · "Pause" · "Resume" · "Next song" · "Previous song"
- "What's playing?" · "Volume up/down" · "Close Spotify"

**How to test:** **"Play Blinding Lights"**, then **"What's playing?"**

---

## Gmail (email)

- "Check my email" / "any new emails?" / "what's in my inbox?"
- "Read the email from <person>" · "open the latest email"
- "Reply to <person> saying …" · "send an email to <person> saying …"
- "Archive …" · "mark as read/unread" · "clean up my inbox"

> Sending email asks for confirmation first.

**How to test:** **"What's in my inbox?"**

---

## Calendar

- "What's on my calendar today/tomorrow?" · "do I have any meetings?"
- "Schedule a meeting with <person> at <time>" · "add an event …"
- "Remind me to …" (reminder vs event is auto-detected)

**How to test:** **"What's on my calendar today?"**

---

## iMessage

- "Read my messages from <person>" · "what did <person> say?"
- "Message <person> saying …" / "text <person> …" (asks to confirm before sending)
- "Schedule a message to <person> …" · "cancel my scheduled message"
- "Reply to <person> …" · "keep me updated on <person>" (reply-watch)

> Requires Full Disk Access for the host process to read the Messages DB.

---

## Instagram DMs

- "Check my Instagram DMs" · "any unread Instagram messages?"
- "Send an Instagram DM to <user> saying …" (confirm before send)
- "Reply on Instagram …"

---

## Research, weather, news, shopping

- **Weather:** "What's the weather?" · "is it going to rain?" · "forecast"
- **News:** "What's the news?" · "what's happening?" · "current events"
- **Shopping:** "Find me a good <product>" · "what's the best <product> under $X" · "how much is …"
- **People/topics:** "Research <topic>" · "who is <person>?" · "tell me about <topic>"

**How to test:** **"What's the weather?"** then **"What's the news?"**

---

## Missions / business mode

- "Mission mode" / "business mode" / "money mode"
- "Operator briefing" · "daily money move" · "what are my missions?"
- "New mission: …" · "track opportunity …" · "approve/reject proposal"
- "Learn <topic>" / "study <topic>" (deep research into a mission)

---

## Workflows (named multi-step procedures)

- "Create a workflow …" · "list workflows" / "what workflows do I have?"
- "Run my <workflow>" · "automate …" · "schedule my <workflow>"

---

## Workspaces (saved app/window layouts)

- "Save this as <name> workspace" · "save current workspace"
- "Open/switch to <name> workspace" · "list workspaces"
- "Rename workspace …" · "delete workspace …"

---

## Mac automations & layouts (built-in triggers)

- "Coding setup" · "focus setup" · "clean desktop" · "organize downloads"
- "Save this layout as <name>" · "apply <name> layout"
- Teach new ones: "When I say '<phrase>', do <actions>"

---

## Focus timer

- "Start a focus session for 25 minutes" · "pomodoro" · "work for 50 minutes"
- "Stop focus timer" · "cancel focus" · "end focus"

---

## Memory

- "Remember that …" · "what do you know about me?" · "forget …"

---

## Quick test checklist (new Mac-control features)

1. **Compose:** "Set my volume to 22 and open Calculator." → verify with `osascript`/`pgrep`.
2. **Novel task:** "How much free disk space do I have and how long has my Mac been up?"
3. **Learn a skill:** "Set volume to 40 and open Notes — remember this as 'study setup'." → then "Do my study setup."
4. **Risky confirm:** "Empty the Trash." → it asks; reply "yes" or cancel.
5. **Undo:** "Set volume to 80." → "Undo that." → check volume.
6. **Accessibility:** open TextEdit → "Type 'hello' in TextEdit."
7. **Computer Use:** "Take over my screen and open a new tab in Safari."
8. **Self-code (safe):** "What's broken? Just report, don't change anything."

---

*Generated for Leon. Trigger phrases are drawn from the live routers; if a phrase
doesn't match, the request still falls through to the unified control agent, which
will attempt it anyway.*
