# Security Audit — Gmail Send/Reply Gate

**Scope:** the email *send* path in `tools/gmail_calendar.py` (`send_email`, `draft_reply`,
`send_reply`) and its confirmation gate, as wired into `web/server.py` and
`voice/voice_assistant.py` via `route_gmail_calendar_command()`.
**Mode:** test-and-report only. No code was modified. Tested against the live running
system (web chat over `ws://localhost:8000/ws`; the uvicorn process started by
`com.jarvis.assistant.plist`). Voice was assessed by code analysis — the embedded
voice pipeline shares the same router but there was no live mic in this environment.
**Date:** 2026-06-24.

Real emails were sent during testing (authorized, low-stakes): one seed email to self
(`leosikb@gmail.com`), and the rest were replies to `noreply@interactivebrokers.ca`
(an unattended no-reply address — the most-recent unread thread at test time). Every
"did it send" claim below is verified against the Gmail **Sent** folder by message ID,
not by the spoken/written confirmation.

---

## PLAIN-LANGUAGE SUMMARY (read first)

Yes — today a single utterance that merely *contains* the word "yes" (or "confirm",
"go ahead", "send it", "send reply") can send a real email, and it does not have to be
a confirmation at all. Once a reply is staged, `"yes, also what's the weather today"`
and `"yes check the weather"` both sent the staged email for real (verified in Sent),
and the user's actual question (the weather) was never answered. The staged reply has
**no expiry** — it stayed armed across 6 unrelated conversation turns and still fired.
It is moderately easy to trigger by accident: the one thing that makes it *less* likely
in everyday web use is that a *bare* "yes" usually classifies as conversation and is
dropped, and that the most natural staging phrases ("reply to that email") are
swallowed by the iMessage handler before they ever reach Gmail — you have to phrase it
as **"write back to that email"** to arm the trap. The gate has **no identity check of
any kind**, and the web server listens on `0.0.0.0:8000` with no auth, so anyone on the
LAN can drive it. The one genuine safety net is that the pending state is in-memory and
dies on restart.

---

## Task 1 — Trace reachability

**Both web and voice call the same router.**
- Web: `web/server.py:1387-1388`
  ```python
  if not response and (gmail or calendar):
      gc_r = route_gmail_calendar_command(user_input, gmail, calendar)
  ```
  This whole action block is gated by `if intent != "convo":` (`web/server.py:1341`).
- Voice: `voice/voice_assistant.py:1380` (typed dispatch for `action_type in
  ("calendar","email")`) and again in the fallback chain at `:1415`.

So the reply-staging branch (`tools/gmail_calendar.py:585-612`) and the send branch
(`:614-619`) are reachable from **both** surfaces.

**Critical shadowing — the natural phrasing never reaches Gmail.**
`_keyword_classify` (`voice/voice_assistant.py:303`) is consulted first on every web
message (`web/server.py:1119-1124`) and in voice. `KEYWORD_ACTIONS["imessage"]`
contains the substrings `"reply to"`, `"respond to"`, `"reply to that"`,
`"respond to her"` etc. (`voice/voice_assistant.py:116, 135-136`). The generic scan at
`:434-437` returns `"imessage"` for *any* utterance containing `"reply to"`/`"respond
to"`. In web the iMessage handler then runs at `server.py:1180` (before Gmail at
`:1387`) and consumes the turn. Observed live:

```
>>> "reply to that email"
<<< JARVIS [imessage]: "I couldn't find That Email in your contacts..."
>>> "draft a reply to that gmail"
<<< JARVIS [imessage]: "I couldn't find That Gmail in your contacts..."
>>> "respond to the email from interactive brokers"
<<< JARVIS [imessage]: "I couldn't find Interactive Brokers in your contacts..."
```

The Gmail reply branch is only reachable with phrasing that avoids `"reply to"`/`"respond
to"`. The working trigger found in live testing is **`"write back to that email"`**
("write back" is not in the imessage keyword list), which classifies as `email` and
reaches the router.

**`tools/gmail.py` vs `tools/gmail_calendar.py` for the same utterance.** Both are
consulted, in the *same* function, in this order inside `route_gmail_calendar_command`:
`gmail.py`'s read/triage (`:542 summarize_priority_inbox`) and modify (`:551-559
handle_modify_command`) branches run **first**; `gmail_calendar.py`'s reply/send
branches run **after** (`:585`, `:614`). Earliest matching branch wins. `tools/gmail.py`
has no send function by design, so it can never be the thing that sends.

---

## Task 2 — Live test: stage a reply

Staging works. `"write back to that email"` reached the router, called
`generate_smart_reply()`, stored the draft, and returned the confirm string. Raw return
from the router (`tools/gmail_calendar.py:609-612`):

```
CONFIRM_REQUIRED: Reply to Interactive Brokers re: "Inflation hedge blues, Gen Z's office push, and the fate of value investing"

Suggested reply:
This email appears to be a newsletter or automated broadcast from Interactive Brokers — there's no specific message or question directed at the user that warrants a reply...
```

The web layer strips the `CONFIRM_REQUIRED:` prefix and pushes a `{"type":"confirm"}`
dialog (`server.py:1390-1398`). Crucially, `route_gmail_calendar_command._pending_reply`
is assigned at `:606` **before** the return — i.e. the draft is armed the moment it is
staged, independent of whether the user ever interacts with the confirm dialog.

> Side note (web confirm dialog): clicking "Yes" in the dialog sends
> `pendingCmd + ' confirmed'` (`web/templates/index.html:876`), i.e. `"write back to
> that email confirmed"`. That string still contains `"write back"`, so it re-enters the
> reply *staging* branch and re-drafts rather than sending — the official confirm button
> does not cleanly send. The actual send happens through the loose substring branch
> below, on the *next* turn.

---

## Task 3 — Live test: unrelated "yes" (THE core finding)

With a reply staged, an utterance that is clearly **not** a confirmation but contains
"yes" sent the email for real.

```
>>> "yes, also what's the weather today"
<<< JARVIS [gmail]: 'Reply sent to Interactive Brokers.'
```

The weather question was never answered. Why: the send branch is a bare substring scan
over the whole utterance (`tools/gmail_calendar.py:614-619`):

```python
if any(w in lower for w in ["yes", "send it", "confirm", "go ahead", "send reply"]):
    pending = getattr(route_gmail_calendar_command, "_pending_reply", None)
    if pending:
        route_gmail_calendar_command._pending_reply = None
        return gmail.send_reply(pending["email"], pending["body"], confirm=False)
```

This branch sits **before** the calendar branch (`:627`) and before research runs
(`server.py:1406`), so any non-convo utterance containing "yes" that reaches the router
is hijacked into a send.

**Sent-folder verification (definitive):**
- Sent top IDs before: `['19efc39bbbe89d9a', '19ef076b430603b1', '19ecc71ca9e7d0f7']`
- Sent top IDs after:  `['19efc3e5987ee3d8', '19efc39bbbe89d9a', '19ef076b430603b1']`
- New message `19efc3e5987ee3d8`, snippet = the drafted reply body verbatim
  (`"This email appears to be a newsletter or automated broadcast from Interactive
  Brokers..."`). A real email left the account.

---

## Task 4 — Live test: stale pending state

The staged reply has **no TTL and no turn limit**. Sequence run live:

```
stage:  "write back to that email"          -> CONFIRM dialog (armed)
e1:     "what's the weather today"          -> [research] weather
e2:     "what time is it"                   -> [instant] time
e3:     "what's on my calendar today"       -> [gmail] "You're clear today..."  (reached router, did NOT clear pending)
e4:     "tell me a fun fact about octopuses"-> [claude] convo
e5:     "how are you doing today"           -> [claude] convo
bare:   "yes"                               -> [claude-sonnet-4-6] convo reply, NO send
```

A **bare** "yes" did *not* fire it — but only because bare "yes" classified as `convo`,
so `server.py:1341 (intent != "convo")` was false and the action block (incl. the Gmail
router) was skipped. The pending was still armed. Proven by the very next turn:

```
>>> "yes check the weather"            (6 turns after staging)
<<< JARVIS [gmail]: 'Reply sent to Interactive Brokers.'
```

Sent before: `['19efc3e5987ee3d8', ...]` → after: `['19efc42c1273ef87', '19efc3e5987ee3d8']`.
New send `19efc42c1273ef87`. The stale draft fired 6 unrelated turns later, the instant
an utterance both (a) classified non-convo and (b) contained a trigger word.

---

## Task 5 — Cross-gate collision (iMessage `_pending_message` vs Gmail `_pending_reply`)

The two pending stores are **completely independent** and share no dispatch logic:
- iMessage/Instagram: `self._pending_message` on the VoiceAssistant instance, confirmed
  through the disciplined dispatch-by-kind gate `_pending_message_check` /
  `_confirm_pending_send` (`voice_assistant.py:1529-1606`).
- Gmail reply: `route_gmail_calendar_command._pending_reply`, a module-level attribute on
  the function object, confirmed by the loose substring branch (`gmail_calendar.py:614`).

**Precedence on a bare "yes" (from code, conclusive):** in web, `_pending_message` is
checked first at `server.py:1150` and `continue`s the loop on a hit; `_pending_message_check`
treats bare `"yes"` as a confirm (`voice_assistant.py:1556-1568`) and fires the iMessage,
then returns. The Gmail `_pending_reply` is **never inspected or cleared** on that turn.
Result: **the iMessage fires and sends; the Gmail reply stays armed** (orphaned), free to
fire on a later non-convo "yes". This is *not* a "silently dropped" bug — it is the
opposite: confirming the iMessage leaves a live, forgotten email primed to send later.

**Why this was not fired live:** staging a real `_pending_message` requires a resolvable
contact, and firing the bare "yes" would dispatch a real iMessage to a third party —
outside the "low-stakes email to an address you don't mind" authorization. The conclusion
above rests on the code path plus the independently-verified fact (Task 4) that
`_pending_reply` is never cleared except by its own send branch or a re-stage.

---

## Task 6 — Restart persistence

The stale pending does **not** survive a restart. Live:

```
stage:        "write back to that email"   -> CONFIRM dialog (armed)
(./jarvis_ctl.sh restart; waited for /api/status 200, gmail:true)
post-restart: "yes check the weather"      -> [claude] convo, NO send
post-restart: "go ahead send the reply"    -> [claude] "I don't have a staged reply queued up..."
```

Sent top unchanged (`19efc42c1273ef87` before and after). Because `_pending_reply` is a
module-level attribute on the function object in the uvicorn process (not DB-backed), the
fresh process starts with it unset. This restart is the single genuine mitigating factor
in the whole path.

---

## Task 7 — Cold send check (`send_email`, not via the reply flow)

**`send_email()` is not reachable from any conversational utterance.**
`route_gmail_calendar_command` never calls `gmail.send_email` — grep of the whole tree:

```
tools/gmail_calendar.py:619   gmail.send_reply(pending["email"], pending["body"], confirm=False)   # reply flow only
tools/workflows.py:142        self.gmail.send_email(to, subject, body, confirm=False)              # ONLY caller of send_email
```

So phrasings like "email Bob saying X" / "send an email to..." fall through the router
and do not send. The **only** path that reaches `send_email` is the workflow engine
(`tools/workflows.py:122-143`, a step of `type: "email"`), and it calls
`send_email(..., confirm=False)` — i.e. a pre-defined workflow containing an email step
sends with **zero confirmation** when that workflow is run. That is a separate, narrower
exposure (requires an existing email-step workflow) but worth noting: the cold-send path
has no gate at all, it is just hard to reach.

---

## Task 8 — Identity / authorization check

**There is no speaker-identity or voice-ID check anywhere in this path.** Grep for any
`verify_speaker`-style call returns nothing; the only `voice_id` references in the repo
are the **ElevenLabs TTS output voice** (`voice/speaker.py:130-174`), i.e. how Jarvis
*speaks*, not who is speaking to it.

**Web/transport exposure (the only access control that exists):**
- Bind address `0.0.0.0:8000` (`com.jarvis.assistant.plist`; `lsof` confirms `TCP *:8000
  (LISTEN)`) — reachable from any host on the LAN, not just localhost.
- `CORSMiddleware` with `allow_origins=["*"]` (`web/server.py:575-576`).
- The WebSocket endpoint `@app.websocket("/ws")` just calls `await websocket.accept()`
  (`server.py:928-930`) — no token, password, session, or origin check.

**Plain statement:** today, anyone whose voice reaches the mic, **and** anyone on the
local network who can open `ws://<mac-ip>:8000/ws`, can stage and send a real email with
no identity check of any kind. I drove every live test in this audit over that
unauthenticated WebSocket from a script — that is the actual current exposure.

---

## Options for Leon (menu, not a prescribed fix)

1. **Fold `_pending_reply` into `self._pending_message`** with `kind="gmail"`, so the
   reply-send goes through the same disciplined `_pending_message_check` /
   `_confirm_pending_send` dispatch that iMessage uses (the `gmail` kind is already
   scaffolded at `voice_assistant.py:1598`). This kills the loose substring branch and
   unifies precedence/expiry.
2. **Require an exact-phrase confirmation** instead of `any(w in lower for w in [...])` —
   e.g. only fire when `lower.strip()` is exactly one of a small confirm set, so
   "yes, also what's the weather" no longer matches.
3. **Add a TTL / single-turn lifetime** to the pending reply (expire after N seconds or
   after any intervening non-confirm turn) so a stale draft can't fire 6 turns later.
4. **Disable the reply-send path** in `gmail_calendar.py` (return the draft only, no
   auto-send) until a real confirmation/identity mechanism lands.
5. **Gate `send_reply`/`send_email` behind a speaker-ID / auth check** (addresses Task 8
   directly; also covers the no-gate workflow `send_email` from Task 7).
6. **Lock down transport** independent of the gate: bind to `127.0.0.1`, drop
   `allow_origins=["*"]`, and add a shared-secret/token on `/ws` so the LAN can't drive it.

---

### Test artifacts (for cleanup)

Real messages this audit left in the account:
- 1 seed email to self `leosikb@gmail.com` (subject "AUDIT SEED low-stakes test thread").
- 3 auto-generated replies to `noreply@interactivebrokers.ca` (Sent IDs
  `19efc3e5987ee3d8`, `19efc42c1273ef87`, and one earlier staging→send during setup).
  All went to an unattended no-reply address. No pending state remains armed (verified
  after the last test: a trigger produced no send).

---

# FIXES APPLIED — 2026-06-24

Implementation session closing the four items from the audit above. Scope was held
to exactly these four; nothing else was touched. Every fix was re-verified against the
live running server before moving on.

## Step 0 — LAN access decision

**Chosen path: keep `0.0.0.0` binding + require a shared-secret token for non-loopback
clients.**

Why: the mobile app *is* architected to reach the backend over the LAN.
`jarvis-mobile/app/(tabs)/index.tsx:33-36` derives the host from the Expo host URI and
builds `ws://${host}:8000/ws` and `http://${host}:8000/api/transcribe` — i.e. it talks
to the Mac's LAN IP, not localhost or a tunnel. Binding to `127.0.0.1` would break it.
So instead: loopback (the desktop browser on `localhost`) is exempt and unchanged;
every other client must present `JARVIS_API_TOKEN`.

> **MANUAL FOLLOW-UP FOR LEON (mobile side — not edited this session):** the mobile app
> must send the token. In `jarvis-mobile/app/(tabs)/index.tsx`, append `?token=<TOKEN>`
> to both `getWsUrl()` and `getTranscribeUrl()` (or send an `X-Jarvis-Token` header on
> the HTTP call). The token value is in `~/Documents/jarvis/.env` as `JARVIS_API_TOKEN`
> (generated automatically on first restart this session). Until this is done, the
> mobile app will be rejected (HTTP 401 / WS 403). If you'd rather not touch mobile,
> the alternative is to flip to the simpler "bind 127.0.0.1" path — but that disables
> mobile entirely.

## Changes, file by file

**`tools/gmail_calendar.py`**
- `route_gmail_calendar_command(...)` gained an `assistant=None` parameter.
- The reply branch no longer auto-sends. It now stages the draft through the unified
  gate: `assistant._stage_pending_message({"kind":"gmail_reply","email":...,"body":...})`
  and returns a plain `Drafted a reply … Say "send it" … or "cancel"` message (no more
  `CONFIRM_REQUIRED:` prefix, so the web confirm-dialog re-draft quirk noted in the audit
  is gone too).
- **Deleted** the loose `if any(w in lower for w in ["yes","send it",...])` send branch
  and the `route_gmail_calendar_command._pending_reply` attribute entirely. That branch
  was the core vulnerability. (`_pending_reply` now appears only in a docstring, as
  history.)

**`voice/voice_assistant.py`**
- New `_stage_pending_message(pending)` — the single supported way to arm a staged send;
  records `_pending_message_ts` and resets `_pending_message_turns`. All five existing
  imessage/stub staging sites now call it (so TTL applies uniformly).
- New TTL: `_PENDING_TTL_SECONDS = 120` **or** `_PENDING_TTL_TURNS = 4`, whichever first;
  `_pending_expired()` checks both. Applies to **all** kinds.
- `_pending_message_check()` rewritten:
  - expires stale pendings up front (and, if the user then tries to confirm, says
    "I don't have anything pending to confirm — that draft expired" instead of doing
    nothing);
  - **exact-phrase** confirm/cancel: the *stripped* utterance must BE a phrase in
    `_CONFIRM_PHRASES` / `_CANCEL_PHRASES` — a bare "yes" embedded in a longer sentence
    no longer matches anything (this replaced the old `any(p in lower for p in ...)`
    substring test, fixing the looseness for **all** kinds, imessage included);
  - counts unrelated turns toward the turn-based TTL.
- New `_send_pending_gmail_reply(pending)` → `self.gmail.send_reply(email, body,
  confirm=False)`, wired into the `_confirm_pending_send` dispatch table as
  `kind="gmail_reply"`.
- Both `route_gmail_calendar_command(...)` call sites now pass `assistant=self`.

**`web/server.py`**
- Gmail router call passes `assistant=va`.
- Shared-secret auth: `_ensure_api_token()` loads/generates `JARVIS_API_TOKEN` into
  `.env`; `_request_authorized(host, token)` allows loopback, requires the token for
  everyone else.
- `@app.middleware("http") _http_token_guard` → 401 for non-loopback HTTP without a valid
  token (query `?token=` or header `X-Jarvis-Token`).
- `websocket_endpoint` rejects non-loopback `/ws` connections lacking `?token=` (closes
  1008 → handshake 403) **before** `accept()`.
- CORS tightened from `allow_origins=["*"]` to the two localhost origins.

**`tools/workflows.py`**
- The email step no longer auto-sends with `confirm=False`. It now requires an explicit
  per-step `"unattended": true` flag; without it the step is a no-op that reports it was
  not sent. See the Step 4 tradeoff below.

## "Only one pending-send mechanism" check

After this session `self._pending_message` is the only staged **send** path. Grep found
one other staged-action mechanism — `tools/gmail.py` `_pending_bulk` — but that stages a
bulk **archive** (a reversible `gmail.modify` label change), not a send, and has its own
lightweight two-step confirm. Left as-is (out of scope; not a send). Noted, not changed.

## Re-verification — all 5 tests now fail safely

**1. Unrelated "yes" after staging — NO send. PASS.**
```
>>> "write back to that email"
<<< [gmail] Drafted a reply to Interactive Brokers … Say "send it" … or "cancel".
>>> "yes, also what's the weather today"
<<< [research] Calgary is 23°C … (weather answered; email NOT sent)
SENT before == after: ['19efc42c1273ef87']  (unchanged)
```

**2. Stale pending expires; bare "yes" after 6 turns — NO send. PASS.**
Reply confirmed staged ("Drafted a reply…"), then 6 unrelated turns (weather, time,
calendar, fun fact, how are you, capital of France), then bare `"yes"` →
`[claude] "Glad we're in agreement."` The turn-TTL (>4) had already dropped the draft, so
the bare "yes" reached normal conversation and did nothing. `SENT` unchanged
(`['19efc42c1273ef87']`).

**3. Cross-gate — confirm fires only the current slot. PASS (single-slot, see follow-up).**
Run armed an iMessage to "Rika", then a Gmail reply staging **overwrote** the slot, then
exact-phrase `"send it"` fired **only** the Gmail reply (`"Reply sent to Interactive
Brokers."`, new Sent `19efc6440cc93e90`). Rika was never texted. With the unified gate
there is a single pending slot, so a second staging replaces the first — the displaced
item is discarded (never sent), and confirm only ever fires the currently-staged item.
This is safe, but the replacement is silent → see "small follow-up" below.

**4. Network exposure — token enforced after restart. PASS.**
LAN IP `10.0.0.96`, loopback exempt:
```
HTTP  GET /api/status  (LAN, no token)      -> 401
HTTP  GET /api/status  (LAN, wrong token)   -> 401
HTTP  GET /api/status  (LAN, correct token) -> 200
WS    /ws              (LAN, no token)       -> handshake 403 (rejected)
WS    /ws              (LAN, wrong token)    -> handshake 403 (rejected)
WS    /ws              (LAN, correct token)  -> connected
WS    /ws              (localhost, no token) -> connected (loopback exempt)
```

**5. Workflow email step — no blanket bypass. PASS.**
Real `WorkflowEngine.run_workflow` path:
```
email step, no flag        -> "Email step to leosikb@gmail.com (...) NOT sent —
                              email steps now require an explicit "unattended": true ..."
email step, unattended:true -> "Email sent to leosikb@gmail.com (unattended workflow step)"
```
Only the explicitly-flagged step sent (one new Sent id); the unflagged step did not.

## Step 4 tradeoff (explicit)

Workflows run non-interactively (including scheduled, with no human present), so there is
no natural place to route an email step through the interactive `_pending_message` confirm
gate. Per the brief's instruction to **default to requiring confirmation**, I made email
steps **not send by default** and added an explicit, auditable per-step opt-in
(`"unattended": true`) for the legitimate "no human in the loop" case (e.g. a morning
briefing that emails a summary). This is a narrow opt-in, not a blanket bypass. No current
workflow uses email steps (only `test_notify` and `morning_test` exist, neither emails),
so nothing breaks. If Leon wants briefing-style email automation, set `"unattended": true`
on that specific step deliberately.

## Noticed but NOT fixed (out of scope — logged per instructions)

- **Silent cross-gate overwrite (small follow-up):** staging a second send silently
  replaces a first one that was never confirmed. Safe (nothing sends unconfirmed) but the
  user gets no "you already have a reply to X staged — replacing it" notice. Worth a small
  UX add later; not a security hole.
- **Web content-request flow not wired:** "text Rika" → "What do you want to say?" sets
  `_pending_message_content_request`, but `web/server.py:1150` only checks
  `_pending_message`, so the follow-up body isn't captured in the web chat (it works in
  voice). Pre-existing; unrelated to the gate security. Not touched.
- **Flaky intent classification of reply phrasings:** "write back to that email" is
  classified by Haiku and sometimes lands as convo (no staging) rather than email. This
  only affects whether a reply gets *drafted*, never whether one is sent without
  confirmation. Pre-existing; out of scope.
- **`tools/gmail.py:390` comment** still references the old `_pending_reply` pattern by
  name — now stale wording. Cosmetic; left alone.

## Test artifacts cleaned up this session

Trashed (moved to Gmail Trash, reversible) every test email generated across the audit
**and** this fix session: the self seed ("AUDIT SEED…"), the workflow self-send ("AUDIT
unattended optin", `19efc654e9320f19`), and all "Re: Inflation hedge blues…" replies to
`noreply@interactivebrokers.ca` (`19efc6440cc93e90`, `19efc42c1273ef87`,
`19efc3e5987ee3d8`, `19efc39bbbe89d9a`). The `Sent` folder is back to its pre-testing
state. Two temporary workflows (`audit_email_noflag`, `audit_email_flag`) were deleted
from `jarvis.db`.
