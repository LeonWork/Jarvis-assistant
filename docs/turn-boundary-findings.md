# Turn boundary on the conversational surfaces — findings

**Findings only. No code changed.** Investigated 2026-08-25.

Context: `macro_replay` is in FIDES `GATED_KINDS` and the macro path calls
`fides_check`, but `VoiceAssistant.current_turn` is always `None`, so the gate
has nothing to evaluate. The question is what it would take to give the `/ws`
and voice surfaces a real turn.

## 1. How the three working call sites establish taint

### The taint mechanism itself

`TurnTaint` ([core/turn_taint.py:84-104](../core/turn_taint.py#L84)) is a plain
dataclass — `tainted: bool`, `sources: list[str]`, `flags: list[dict]` — with one
mutator, `mark_untrusted(source, flags)`. It needs **no** fields populated to be
meaningful. A bare `TurnTaint()` is a valid, clean turn; `fides_check` only cares
about `.tainted`, and `.sources` is used for the message text.

**There is exactly one caller of `mark_untrusted` in the entire codebase:**
[core/output_firewall.py:154](../core/output_firewall.py#L154).

```python
tainted = bool(flags)          # flags from _detect(text)
...
if tainted:
    ...
    if turn is not None:
        turn.mark_untrusted(source, flags)
```

**This corrects a premise in the session prompt.** The prompt describes the taint
source as "content read from an email body, a web page, a file". It is narrower
than that: reading untrusted content does **not** taint a turn. Only content that
the firewall's `_detect` **flags** does. `_detect`
([output_firewall.py:90-108](../core/output_firewall.py#L90)) is regex/heuristic
and fires on five things: imperative-override phrasing ("ignore previous
instructions", "you are now…", "system prompt"), fabricated tool markers, fake
`Human:`/`Assistant:`/`System:` role markers, hidden/bidi/zero-width characters,
and base64-ish exfil URLs.

So a turn that reads fifty perfectly ordinary emails stays clean. Taint means
"injection-shaped text entered this turn", not "untrusted data entered this
turn". Every downstream conclusion depends on this distinction.

### gmail_calendar.py

- **Created:** [line 919](../tools/gmail_calendar.py#L919), unconditionally, at
  the top of `route_gmail_calendar_command`, before any branch.
  `turn = TurnTaint() if TurnTaint is not None else None`.
- **Import is defensive** ([lines 35-53](../tools/gmail_calendar.py#L35)): if
  `core.turn_taint` fails to import, `TurnTaint` becomes `None` and a local
  `fides_check` stub returns allowed. Fail-open by construction.
- **Marked:** via `_firewall_inbound(text, source, turn)`
  ([line 66](../tools/gmail_calendar.py#L66)), threaded into ~14 read sites
  (lines 218, 268, 279, 299, 384, 388, 1066, 1091-1092, 1120, 1134, 1167, 1181,
  1216, 1246).
- **Checked:** at staging, before the approval row is written — `gmail_send`
  ([946](../tools/gmail_calendar.py#L946)), `gmail_draft`
  ([1144](../tools/gmail_calendar.py#L1144)), `gmail_reply`
  ([1194](../tools/gmail_calendar.py#L1194)).
- **Lifecycle:** the turn is a local variable. It is born and dies inside one
  router call. Nothing outside the function ever sees it.

> **Found, not fixed:** [line 1104](../tools/gmail_calendar.py#L1104) calls
> `_firewall_inbound(email['subject'])` **without** `turn=turn` — the only read
> site in the file that doesn't thread it. An injection in a subject line
> displayed through that branch is neutralized but does not taint the turn.

### workflows.py

- **Created:** [line 164](../tools/workflows.py#L164) on a fresh run; on resume,
  **rebuilt from persisted state** via `_reconstruct_taint`
  ([line 43](../tools/workflows.py#L43)) — "a run that was tainted stays tainted".
  This is the only site with **durable** taint.
- **Marked:** one site — [line 296](../tools/workflows.py#L296), research/web
  output.
- **Checked:** `_run_step` gates `imessage_send`
  ([257](../tools/workflows.py#L257)) and `gmail_send`
  ([271](../tools/workflows.py#L271)).
- **Lifecycle:** one workflow run = one turn, explicitly threaded as a parameter
  through `_run_step`, and persisted across process death.

### control_agent.py

- **Created:** [line 874](../agents/control_agent.py#L874), at the top of
  `_do_locked` — "one `do()` run is one turn".
- **Marked:** [line 972](../agents/control_agent.py#L972) —
  `firewall_tool_output(out, source=tu.name, turn=turn)` on **every** tool result
  in the loop. This is the only site where taint accumulates across many
  heterogeneous sources.
- **Checked:** [line 949](../agents/control_agent.py#L949), before dispatch, for
  every tool call, with `args_text` so the destructive-args fallback also applies.
- **Lifecycle:** local to one `do()` call, under `self._run_lock` — one goal at a
  time, so no concurrent turns within the agent.

**Common shape:** turn created at the router/run entry → threaded explicitly as a
parameter (never a contextvar; the module docstring explains why — the
`run_in_executor` thread hop would lose it) → checked immediately before the
gated action fires. All three are **self-contained islands**: the turn never
crosses a module boundary.

## 2. What "a turn" currently is on the two ungated surfaces

### server.py — `/ws`

`websocket_endpoint` ([web/server.py:1530](../web/server.py#L1530)) runs to the
end of the file at line 2544 — **~1,015 lines, one function**. The message loop
is `while True: data = await websocket.receive_text()` at
[1557-1558](../web/server.py#L1557).

- **A natural turn boundary exists and is obvious**: one loop iteration = one
  received message. It matches the `TurnTaint` docstring's own definition
  ("one per received /ws message").
- **There is no per-request state object.** The only per-connection state is
  `pending_control_goal` ([line 1553](../web/server.py#L1553)), a local in the
  enclosing function, plus module-global `connected_clients`
  ([line 714](../web/server.py#L714)).
- **`session_id` does not exist in server.py at all** — grep returns nothing.
  (It exists on the voice side, from `core.conversation_logger`.)
- So a turn object would have to be created from scratch per loop iteration.
  That part is genuinely easy.

### voice_assistant.py — the voice loop

The entry is `on_command(command, t0)`
([voice_assistant.py:900](../voice/voice_assistant.py#L900)), registered as the
listener callback at [line 849](../voice/voice_assistant.py#L849)
(`self.listener.start(self.on_command, ...)`). It wraps
`_on_command_inner` ([914-1457](../voice/voice_assistant.py#L914), ~543 lines) in
a `try/finally` that already sets `self.processing` and emits UI state.

- **A turn boundary exists and is cleaner than the /ws one**: `on_command`'s
  existing `try/finally` is a ready-made create/clear bracket.
- **Contradicting the prompt's hypothesis about multi-utterance turns:** the code
  treats one utterance as one turn. There *are* multi-utterance state machines —
  `_commitment_review` ([925](../voice/voice_assistant.py#L925)),
  `_awaiting_followup` ([930](../voice/voice_assistant.py#L930)), the pending
  action gate ([1035](../voice/voice_assistant.py#L1035)),
  `_pending_proactive` ([1062](../voice/voice_assistant.py#L1062)) — but each is
  its own attribute with its own TTL, and each is *entered and exited across*
  `on_command` calls. Nothing in the code models "an exchange" as a unit.
- The approval store's turn counter is the closest existing analogue:
  `approval_store.bump_turns()` ([lines 1966, 2019](../voice/voice_assistant.py#L1966))
  ages pending actions by one "unrelated conversational turn" — but it is only
  called when something is already staged, so it is not a general boundary hook.

## 3. Where taint would actually originate — the blocking finding

**`firewall_tool_output` is called from exactly three files.** Measured:

| module | content it returns to model context | firewalled? |
|---|---|---|
| `tools/gmail_calendar.py` | email bodies/subjects | ✅ yes |
| `tools/workflows.py` | research output | ✅ yes |
| `agents/control_agent.py` | every tool result | ✅ yes |
| `tools/research.py` | **web search results** | ❌ **no** |
| `tools/browser_agent.py` | **page text** | ❌ **no** |
| `tools/imessage.py` | **message bodies** | ❌ **no** |
| `tools/gmail.py` | thread bodies, priority inbox | ❌ **no** |
| `tools/vision_control.py`, `computer_use_control.py` | **screen OCR** | ❌ **no** |
| `tools/screen_watcher.py` | ambient screen text | ❌ **no** |
| `agents/self_coder.py` | file reads (has `guard_scan`, not the firewall) | ❌ **no** |

So on the conversational surfaces, the plausible taint sources are:

1. **Gmail — already works, but the turn is thrown away.** Both surfaces call
   `route_gmail_calendar_command` ([server.py:2110](../web/server.py#L2110),
   [voice_assistant.py:1571 and 1606](../voice/voice_assistant.py#L1571)), which
   creates its own turn internally and discards it on return. **Taint is already
   being computed on both surfaces today and then dropped on the floor.** An
   outer turn would not be inventing a source — it would be extending the
   lifetime of one that already exists. That is a materially smaller job than the
   prompt assumes, but it does require `route_gmail_calendar_command` to accept
   an outer turn instead of unconditionally creating its own at line 919.
2. **Research / browser / iMessage / screen OCR — nothing to extend.** These are
   the genuinely untrusted, attacker-reachable surfaces, and none of them can
   taint anything because none is firewalled. Wiring a turn boundary without
   wiring these intake sites gives a turn that is *structurally incapable* of
   becoming tainted outside the Gmail path.
3. **The user's own message text is not a taint source** under the current model,
   and shouldn't be — pasted content in a WS message is user-authored input, not
   tool output. The firewall's contract is "tool result re-entering model
   context". Treating user input as tool output would be a new concept, not an
   extension.

This matches a known open item: the output-firewall work recorded "remaining
intake sites (gmail/research/browser/VA gate) owed".

## 4. Blast radius

### What flows through these entry points

`websocket_endpoint`'s loop has **22 dispatch branches**, including: mute/control
messages (1561), mode exit (1578), pending-action gate (1689), control-agent
confirm gate (1725), instant answers (1794), intent classification (1834),
mission/business (1868), iMessage (1890), workspaces (1930), mac automation
(1938), browser/vision/**macro**/accessibility (1951), Instagram (1991),
self-coder (2004), workflows (2040), focus timer (2051), the general action
handlers (2062), phrase learner (2213), memory commands (2220), and the
conversational brain (2227).

`_on_command_inner` has **21 branches**: commitment review (925), follow-up
confirm (930), cough resume (939), quiet mode (951/969), DND (979), mode exit
(996), wit calibration (1006), pending queries (1015/1026), the pending-action
gate (1035), proactive follow-up (1062), pending vision task (1078), STOP (1095),
instant answers (1133), keyword pre-classifier (1208), keyword action dispatch
(1235), classify+stream (1262), phrase self-healer (1342), iMessage card (1388).

### Does anything rely on `current_turn` being `None`?

**No production code reads `current_turn` except `_handle_macro`**
([voice_assistant.py:3836](../voice/voice_assistant.py#L3836)). It is set once to
`None` at [line 777](../voice/voice_assistant.py#L777). Only tests touch it
otherwise.

But two things *do* rely on `turn is None` semantics more broadly:

- **`fides_check` fails open on `None`** ([turn_taint.py:123](../core/turn_taint.py#L123)).
  Every call site that doesn't thread a turn depends on this. Making turns real
  flips those paths from "always allowed" to "conditionally gated" — that is the
  point, but it is also the regression surface.
- **`_firewall_inbound(turn=None)` is a documented, deliberate mode**
  ([gmail_calendar.py:74-78](../tools/gmail_calendar.py#L74)) for "callers with no
  send in the same turn". Real users of it: the `/status` briefing
  ([server.py:358](../web/server.py#L358)), proactive alerts
  ([proactive_alerts.py:443](../core/proactive_alerts.py#L443)), and the inbox
  monitor ([monitors.py:113](../tools/monitors.py#L113)).

### The concurrency problem — the largest single risk

`current_turn` is **instance state on a shared singleton**. `_va_instance` is a
module global ([server.py:513/535](../web/server.py#L513)) used by the `/ws`
handler, the voice listener thread, the screen watcher
([server.py:593-607](../web/server.py#L593)), the monitor loop
([server.py:636](../web/server.py#L636)), and proactive alerts.

Concurrently:
- `connected_clients` is a **set** — multiple simultaneous `/ws` connections, each
  with its own message loop.
- `/ws` handlers dispatch through `run_in_executor(None, …)` — the default thread
  pool, so two clients' turns can overlap in real time.
- The voice listener runs `on_command` on its own thread, concurrently with any
  `/ws` traffic.
- Background threads (proactive alerts, monitors) call into the same `va` with no
  user turn at all.

A single `va.current_turn` attribute is therefore **not safe**: two overlapping
turns would share one slot, and a background thread could read a turn belonging
to someone else's request — or, worse, a request's taint could leak into a
background send. The three working sites avoid this entirely by keeping the turn
as a **local variable threaded by parameter**, which is exactly what the
`turn_taint` docstring prescribes. `current_turn` as an instance attribute (which
I added last session as a seam) is convenient for the macro path but is the wrong
shape to generalize from.

## 5. Scope assessment

**This is a multi-session sequence, not one session.** Honestly, and not as a
default hedge — the reasoning is specific:

The turn-boundary construction itself is small. Two `try/finally` brackets in two
known places, and one signature change in `route_gmail_calendar_command`. If that
were the whole job it would be an afternoon.

It isn't, for three independent reasons:

1. **The plumbing shape is wrong and has to change first.** A per-turn object on a
   shared singleton is unsafe under the real concurrency (multiple `/ws` clients +
   voice thread + background threads). Doing it correctly means threading the turn
   by parameter through a 1,015-line function with 22 branches and a 543-line
   function with 21 branches — or introducing a per-turn context object that all
   the handlers accept. That is a mechanical but wide refactor across the two
   largest files in the repo, and both are the hot path for everything Jarvis
   does.
2. **Without the missing intake sites, the work is inert on delivery.** Wiring
   turns while research, browser, iMessage and screen OCR remain unfirewalled
   produces a turn that can only ever be tainted by Gmail. That is the same
   category of "correct but inert" outcome that the macro `GATED_KINDS` fix had —
   and repeating it knowingly would be worse than the first time. The intake
   sites are a substantial piece of work in their own right, on modules with
   their own failure modes.
3. **The regression surface is everything.** These two entry points carry every
   feature Jarvis has. Flipping gated actions from unconditionally-allowed to
   conditionally-held changes behaviour for iMessage sends, Gmail sends, calendar
   writes, self-coder commits, shell/AppleScript execution, Instagram posts, and
   macro replay simultaneously. WARN-mode-first (record the decision, don't
   enforce) is the obvious de-risking move, and that is itself a phase.

A defensible split, offered as sizing rather than a plan: (a) intake sites —
firewall research/browser/iMessage/gmail.py; (b) turn plumbing — decide the
carrier and thread it, with the gate in record-only mode; (c) enforcement — turn
it on, with the kill-switch and a live-verified block. Each has a real
verification story; none is comfortable as a third of one session.

One thing that makes it cheaper than it looks: **the taint bar is high**. Because
only injection-shaped content taints, a correctly-wired turn is clean in almost
all ordinary use, so enforcement should be close to a no-op for real traffic. The
risk is concentrated in the plumbing being wrong, not in the gate firing too
often.
