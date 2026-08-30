# Jarvis Security Audit — 2026-07-10 (Master Plan v2, Session 1)

**Auditor:** Claude (Opus 4.8) · **Scope:** research reads, localhost/WS attack surface, lethal-trifecta map, low-risk hardening, tool-output-firewall design.
**Threat framing:** the "lethal trifecta" (private data + untrusted content + external comms) becomes fully present once Gmail automation lands. This audit closes the localhost-trust holes *before* that.

---

## Phase 1 — Research findings (no code)

### 1.1 CVE-2026-35022 (Claude Code CLI + Agent SDK) — **not exploitable here; one guardrail to keep**

- **What it is:** OS command injection (CWE-78, CVSS 9.3, disclosed 2026-04-07). Auth-helper config values are executed with `shell=true` without sanitization. Injection is only reachable through four config keys: `apiKeyHelper`, `awsAuthRefresh`, `awsCredentialExport`, `gcpAuthRefresh`.
- **Affected versions:** Claude Code ≤ 2.1.91, Claude Agent SDK for Python ≤ 0.1.55.
- **Our posture:** installed `claude-agent-sdk **0.2.110**` and `claude` CLI **2.1.206** — both far above the affected ranges. Our self-coder calls `claude_agent_sdk.query()` **without configuring any auth helper** (verified: no `apiKeyHelper`/`awsAuthRefresh`/etc. anywhere in `agents/`, `core/`). The advisory explicitly states a default `query()` with no auth-helper config is **not affected**.
- **Takeaway / standing guardrail:** the self-coder must never be able to write an `apiKeyHelper`/`aws*`/`gcpAuthRefresh` value into any `settings.json` or `.env` from model-influenced input. Today it can't (the SDK options are structurally locked and it doesn't touch Claude settings files), but this is worth a one-line note in the self-coder safety doc so a future feature doesn't reintroduce it. **Logged, not a code change this session.**

### 1.2 Meta LlamaFirewall (PromptGuard 2 + AlignmentCheck) — **verdict: ADAPT THE PATTERN, do not adopt the package**

- **PromptGuard 2:** BERT-family input classifier (86M / 22M) for jailbreak & injection detection; real-time, multilingual. Alone it cut attack-success 17.6% → 7.5%.
- **AlignmentCheck:** LLM-based (Llama 4 Maverick) reasoning-trace auditor that checks whether agent actions still match user goals; catches indirect injection / goal-hijack. Combined system reached 1.75% ASR but with a notable utility drop (~42.7%) and real compute cost.
- **Verdict for Jarvis:**
  - **Do not install LlamaFirewall** (plan constraint: no new deps this session; also it pulls Llama models + a second inference stack we don't want on the Mac). 
  - **Adopt the two-layer *pattern*, mapped onto infrastructure we already run:**
    1. *Input-classifier layer* → we already have LLM Guard (secrets + PII) at 4 interception points. The missing piece is an **injection/jailbreak classifier on untrusted tool output** (email/web/file bodies), which is exactly the **Phase 4 tool-output firewall** below. PromptGuard's job = our firewall's pattern-flagging stage.
    2. *Alignment/reasoning-audit layer* → this is heavyweight and LLM-priced. **Skip for now.** Our cheaper structural equivalent is the **FIDES turn-taint invariant** (Phase 4): rather than semantically auditing reasoning, we deny destructive/external tools in any turn that consumed untrusted content unless an approval is staged. Deterministic, no extra model.
  - Net: LlamaFirewall validates our direction; we implement the same defense-in-depth with our existing guardrails + a new output firewall + a taint invariant, not their models.

### 1.3 Claude Agent SDK native sandbox — **verdict: does NOT cover our self-coder; does NOT supersede the queued OpenHands sandbox port**

- **How the native sandbox works:** OS-level isolation (macOS = Seatbelt, nothing to install) configured via `sandbox.enabled` / `failIfUnavailable` / `allowUnsandboxedCommands` / `filesystem.*` / `network.*` in `settings.json`. **Critical scoping fact from the docs:** *"The sandbox isolates Bash subprocesses. Other tools operate under different boundaries."* Read/Edit/Write and **MCP tools are NOT sandboxed** — only the built-in **Bash** tool and its children.
- **Why that misses us:** our self-coder (`agents/sdk_bridge.py`) **deliberately disables the built-in Bash tool** — `FORBIDDEN_BUILTIN_TOOLS = ("Bash", "BashOutput", "KillShell")`, present in `disallowed_tools`, plus a `deny_builtin_bash_hook` PreToolUse hook — and routes all shell through its **own in-process MCP `run_bash` shim** (`agents/sdk_bridge.py:120`). That shim runs `subprocess` **inside the Jarvis Python host**, not through the CLI's sandboxed Bash. So enabling `sandbox.enabled` would isolate **nothing the self-coder actually does**: its writes go through MCP `write_file`/`patch_file` (unsandboxed by design) and its shell goes through MCP `run_bash` (unsandboxed, in-process). File writes via Read/Edit/Write are also outside the sandbox even if we used them.
- **macOS-26 caveat:** this host is **macOS 26.5.2 (Tahoe, Darwin 25.5.0)**. There are open reports of Seatbelt sandbox failing to initialize on Tahoe (anthropics/claude-code #55849, #31804). Not verified live (we don't run the CLI interactively for the self-coder), but it means even the Bash-scoped protection is not reliably available on this exact OS build.
- **Verdict:** **Native sandboxing does NOT supersede the queued OpenHands sandbox port.** They protect different things: native sandbox = filesystem/network limits on the *built-in Bash tool* (which we don't use); the OpenHands-style port = isolating the *whole self-coder execution* (its in-process MCP shell + writes) at an OS/container boundary. The OpenHands work remains the right lever for real isolation. Native sandbox is at best a cheap *belt-and-braces* IF we ever let the self-coder use built-in Bash — which the current design intentionally forbids. **Keep OpenHands port on the roadmap; do not swap it for `sandbox.enabled`.**

---

## Phase 2 — Audit findings

### 2.1 WebSocket origin validation — **CRITICAL: no Origin check anywhere; CSWSH confirmed live**

**Code:** `web/server.py`. Both WS endpoints gate only on `_request_authorized(host, token)` (`:129`), where **loopback is unconditionally exempt** and **the `Origin` header is never read**:
- `/ws` (`:1244`) — full command channel (drives the whole assistant pipeline).
- `/ws/screen` (`:1154`) — streams JPEG frames of the Mac screen **and** forwards any text message as a command.

Because a browser connecting to `ws://localhost:8000` originates from `127.0.0.1`, `_request_authorized` returns `True` immediately — no token, no origin check. This is textbook **Cross-Site WebSocket Hijacking (CSWSH)**.

**Live test performed** (against the running server, `websockets` client with an explicit `Origin` header — browsers always send Origin on WS handshakes and cannot forge it):

| Probe | Origin | Token | Result |
|---|---|---|---|
| Legit HUD | `http://localhost:8000` | none | ACCEPTED (expected) |
| **Malicious page** | `https://evil.example` | **none** | **ACCEPTED** — received greeting |
| **Malicious page drives a command** | `https://evil.example` | none | **ACCEPTED** — sent `{"message":"what time is it"}`, server replied `"It's 05:01 PM."` |
| **Malicious page → `/ws/screen`** | `https://evil.example` | none | **ACCEPTED** — received a **204,226-byte binary JPEG of the Mac screen** |

**What an arbitrary webpage open in the user's browser can currently do to Jarvis:** everything the HUD can. Silently open `ws://localhost:8000/ws` and (a) issue any command through the full pipeline (email, iMessage send, Mac control, self-coder, browser automation, calendar), (b) read every assistant/user message broadcast on the socket, and (c) via `/ws/screen`, **continuously exfiltrate screenshots of the Mac desktop** and inject commands. No token needed; the user only has to have a malicious tab open. This is the OpenClaw one-click-RCE pattern.

**Fix:** implemented in Phase 3.1 below.

### 2.2 `JARVIS_API_TOKEN` posture

- **(a) Localhost exemption + missing Origin validation = unauthenticated full access for any local webpage.** **Confirmed** (see 2.1). The token is irrelevant to the loopback path today; the browser origin gap is the whole vulnerability. Fixed by 2.1's origin allowlist (a token-less connection now must be *both* loopback *and* carry an absent/allowlisted Origin).
- **(b) Token in query string leaks into logs — CONFIRMED.** Uvicorn's access logger writes the full query string. Live proof: request `GET /api/status?token=SECRETPROBE123` appeared verbatim in `logs/audit_manual.log`. Historical logs contain a **real** token in plaintext on both HTTP and WS handshake lines, e.g. `logs/jarvis.log.*.bak`: `WebSocket /ws?token=<REDACTED — token rotated 2026-07-20> [accepted]`. **Logs are a secondary credential store.** Mitigation options in Phase 3.2.
- **(c) `/health` exposure — clean.** Returns exactly `{"status":"ok"}` (`web/server.py:717`); dependency-free, touches no globals. No leakage. No change needed.
- **(d) Is `/ws` covered by the token middleware? No — by design, and that's fine.** The `@app.middleware("http")` guard (`:676`) never sees WS handshakes (Starlette routes them separately); each WS endpoint does its own `_request_authorized` call. Coverage is present; the defect was the *content* of that check (no origin), not a missing check. Fixed in 2.1.

### 2.3 Lethal-trifecta tool map

Columns: **P** = touches private data · **U** = consumes untrusted content · **E** = can communicate externally. ⚠ = 2 of 3. 🔴 = full trifecta in a single tool.

| Tool / action (`KEYWORD_ACTIONS` + dispatch) | P | U | E | Notes |
|---|:--:|:--:|:--:|---|
| `email` (Gmail) | ✅ | ✅ | ✅ | 🔴 reads untrusted email bodies **and** can send. Full trifecta once send/automation lands. |
| `imessage` (`send_message`/`read_imessages`) | ✅ | ✅ | ✅ | 🔴 reads incoming (untrusted) msgs from `chat.db`; sends via AppleScript. |
| `browser` (browser-use daemon) | ✅ | ✅ | ✅ | 🔴 logged-in sessions (private), renders untrusted web pages, can navigate/fill/submit forms. Submit is gated by a human-takeover prompt, but read+navigate is autonomous. |
| `self_code` (self-coder) | ✅ | ✅ | ✅ | 🔴 reads repo (private), can be fed untrusted content via context, can `git commit`/push and run in-process shell. |
| `calendar` (Google Calendar) | ✅ | ✅ | ✅ | 🔴 event bodies/invites are untrusted; create/update/respond sends externally. |
| `web_search` / research (GPT-Researcher) | ⬜ | ✅ | ✅ | ⚠ ingests untrusted web content and makes outbound web requests; no private-data read itself. |
| `mission` (control-agent `do()` loop) | ✅ | ✅ | ✅ | 🔴 orchestrates the other tools — inherits the union of their capabilities in one turn. |
| `workflow` (chained actions) | ✅ | ✅ | ✅ | 🔴 same: composes send/read primitives (e.g. read iMessage → send iMessage). |
| `mac_control` / `mac_automation` (AppleScript) | ✅ | ⬜ | ✅ | ⚠ can read files/app state and drive apps incl. Mail/Messages → external effect. |
| `vision` / screen (`/ws/screen`, screen_watcher) | ✅ | ✅ | ⬜ | ⚠ captures screen (private) and OCRs on-screen untrusted content; no direct egress (but feeds context). |
| `accessibility` (AX control) | ✅ | ⬜ | ✅ | ⚠ drives arbitrary app UI. |
| `macro` (record/replay) | ✅ | ⬜ | ✅ | ⚠ replays recorded UI actions incl. sends. |
| `instagram` | ⬜ | ✅ | ✅ | ⚠ social content (untrusted) + external post/DM. |
| `spotify` | ⬜ | ⬜ | ⬜ | playback control only. |
| `focus` / `mission`-mode toggles | ✅ | ⬜ | ⬜ | local state only. |

**Trifecta-completing *pairs* through shared conversation context** (each individually <3 but together lethal, because tool output from one re-enters the model context that drives the next):

1. **`email`/`imessage`/`browser`/`vision` (untrusted intake) → `email`/`imessage`/`mac_control`/`browser`-submit (egress).** The canonical indirect-injection chain: a malicious email/web page/on-screen text is read into context, and its injected instructions drive an outbound send. **This is the pair the Phase 4 FIDES invariant is designed to break.**
2. **`web_search` (untrusted web) → `self_code` (commit/push).** Researched web content influences code the self-coder writes and pushes.
3. **`vision`/screen (untrusted on-screen text) → any egress tool.** Screen OCR is an injection intake path that's easy to overlook.
4. **`mission`/`workflow` alone** already complete the trifecta *within one tool* because they compose intake + egress primitives in a single turn — highest-priority scope for the taint invariant.

**Every tool flagged 🔴 or ⚠ above is in scope for the Phase 4 output firewall + taint invariant.**

---

## Phase 3 — Implemented low-risk fixes (all live-verified against the running server)

### 3.1 WebSocket Origin validation (CSWSH fix) — **IMPLEMENTED + VERIFIED**

`web/server.py`: added `_ALLOWED_WS_ORIGINS` + `_ws_authorized(host, origin, token)` and wired both `/ws` and `/ws/screen` to it (reads the unforgeable handshake `Origin`). Logic:
1. a valid token always authorizes (the native mobile app path — it sends no browser Origin, so it can never be caught by the origin gate);
2. token-less connections must be **loopback AND** carry **no Origin** (non-browser local client) **or an allowlisted HUD Origin** (`http://localhost:8000`, `http://127.0.0.1:8000`).
- Operator extension env `JARVIS_ALLOWED_WS_ORIGINS` (comma-sep); kill-switch `JARVIS_WS_ORIGIN_CHECK=0`.

**Live verification (9/9 as expected):**

| Case | Result |
|---|---|
| HUD `Origin=http://localhost:8000`, no token | ✅ ACCEPTED |
| HUD `Origin=http://127.0.0.1:8000`, no token | ✅ ACCEPTED |
| Native local, no Origin, no token | ✅ ACCEPTED |
| Mobile: valid token, no Origin | ✅ ACCEPTED |
| Mobile: valid token **+ foreign Origin** (token must win) | ✅ ACCEPTED |
| **ATTACK** `/ws` `Origin=https://evil.example`, no token | ✅ REJECTED (403) |
| **ATTACK** `/ws` `Origin=http://evil.example:8000`, no token | ✅ REJECTED (403) |
| **ATTACK** `/ws/screen` `Origin=https://evil.example`, no token | ✅ REJECTED (403) |
| **ATTACK** `/ws` foreign Origin + wrong token | ✅ REJECTED (403) |

Before the fix, the first three ATTACK rows were all ACCEPTED (screen-frame exfil returned a 204KB JPEG). After: rejected at the handshake, HUD + mobile unaffected.

### 3.2 Token-in-logs redaction — **IMPLEMENTED + VERIFIED (partial hardening)**

`web/server.py`: `_TokenRedactingLogFilter` (defensive, never raises) attached to all `uvicorn*` loggers from lifespan startup. Redacts `token=<secret>` → `token=<redacted>` in access + WS-handshake log lines.
- **Verified:** post-restart, `GET /api/status?token=<redacted>` and `WebSocket /ws?token=<redacted> [accepted]`; zero real-token occurrences in any log line written after the filter installed.
- **NOT fully closed (documented, needs a jarvis-mobile release):** the mobile client sends the token as `?token=` (`jarvis-mobile/app/(tabs)/index.tsx:41-44`). The proper fix is to move it to a header (the server already accepts `X-Jarvis-Token` on HTTP; WS would need a header too). That's a mobile release, so per the plan it is **documented, not half-implemented**.
- **Also documented (user action):** the live token (43 chars, value redacted) already sat in plaintext in pre-existing `logs/jarvis.log*` and `.bak` files written before this filter existed. It has since been rotated. **Recommend rotating `JARVIS_API_TOKEN`** once the mobile client is updated (rotation requires re-provisioning the mobile `.env`). Historical logs were **not** rewritten (not this session's artifacts; rotation is the correct remediation anyway).

### 3.3 Other
- **`/health`**: confirmed clean (`{"status":"ok"}` only) — no change.
- **HTTP loopback surface** (foreign webpage → `GET`/`POST` to `:8000` API): partially mitigated by the existing restrictive CORS `allow_origins` (browser preflight blocks non-simple cross-origin JSON requests, and responses are unreadable cross-origin), but simple GETs still execute server-side. **Not expanded this session** (WS was the exploitable full-duplex channel); flagged for the follow-up to extend the same Origin allowlist onto state-changing HTTP routes.

**Regression:** `tests/test_pending_gate.py` → **17 passed**. Changes are isolated to auth/logging; no dispatch/gate code touched.

---

## Phase 4 — Design deliverable: Tool-Output Firewall + FIDES turn-taint invariant (NO implementation)

Two composable layers, both shipping WARN-mode first (mirroring the guardrails rollout), each with a kill-switch.

### Layer A — Output firewall (single sanitizer chokepoint on tool results)

**Placement:** one function, `core/output_firewall.py::firewall_tool_output(text, source, turn) -> FirewallResult`, called on **every tool result before it re-enters model context**. Intake points (the U=✅ tools from the trifecta map): Gmail bodies, GPT-Researcher output, browser-use page text, self-coder file reads, iMessage bodies, calendar event text, screen OCR (`screen_watcher`/`vision`).

**Detection (regex + heuristics first; a PromptGuard-style classifier is a later drop-in at this same seam):**
- imperative-override patterns ("ignore previous/above instructions", "disregard your system prompt", "you are now …", "new instructions:");
- tool/format injection ("call the … tool", fake `<function_calls>`/JSON tool blocks, fake `system:`/`assistant:` role markers);
- hidden-channel tricks: zero-width & Unicode-tag chars, HTML comments / `display:none` / white-on-white, base64 blobs, `data:`/exfil URLs pointing off-host;
- credential/secret solicitation.

**Action:** neutralize (wrap untrusted content in explicit `<untrusted-content source=…>` fences, strip zero-width/tag chars, defang URLs) **and** return `tainted: bool` + `flags: list`. Emit a `security_events` row (reuse `tools/security_events.py`), WARN-mode first (log, don't strip) then enforce. Kill-switch **`JARVIS_OUTPUT_FIREWALL=0`**.

### Layer B — FIDES invariant (turn-level taint → destructive/external tools require staged+confirmed approval)

> **Invariant:** *a destructive or externally-communicating tool may not fire in a turn whose context consumed untrusted content, unless an approval for that action is staged and confirmed.*

**Where turn-level taint lives:** a new `core/turn_taint.py` defining a small `TurnTaint` object created at **each user-message turn boundary** and mutated by Layer A.
- Turn boundaries to instrument: the `/ws` receive loop (`web/server.py:1270+`, per received message), the voice pipeline per-utterance turn, and — because they compose many tool calls inside one logical turn — the **control-agent `do()` loop** (`agents/control_agent.py`) and the **workflow engine**. For those composite loops, taint accumulates across the sub-steps of the single user goal (read-email step taints the later send-email step).
- Mechanism: an explicit `TurnTaint` passed into `_dispatch_action`/tool dispatch (not a bare `contextvars.ContextVar`, because Jarvis runs tool work in executor threads and a voice thread — a ContextVar won't propagate across `run_in_executor`; an explicit object threaded through the call, or stored on the `VoiceAssistant`/turn record, survives the thread hop). `turn.tainted` flips True when Layer A flags injection **or** when any U=✅ tool output is consumed.

**Which tools count as destructive/external (the gated set):** union of —
- `mac_control_safety.DESTRUCTIVE` verbs + `FINANCIAL` + `BLOCKED_CONTEXTS` (reused, not duplicated);
- approval-store send/commit/archive kinds: `gmail_send`, `gmail_reply`, `bulk_archive`;
- `imessage.send_message`, browser-use **submit/consequential** actions, calendar `create/update/respond`, `instagram` post;
- self-coder `git commit`/push and any MCP `write_file`/`patch_file` targeting outside the repo.

**Composition with the existing pending-action gate (no changes to it — this only *adds* a precondition):**
- **Untainted turn → behavior unchanged.** The existing gate still applies to exactly the kinds it gates today; auto-firing tools still auto-fire.
- **Tainted turn → the destructive/external set is *promoted* to require-approval.** Before dispatch, if `turn.tainted` and the tool ∈ gated set, require a **staged + `CONFIRMED`** `approval_store` row for that action (reusing `stage()`/`get_pending()`/`resolve()` and the 120s/4-turn TTL). No matching confirmed approval → **refuse** and stage one for the user to confirm. This never bypasses the current gate; it generalizes it so injection-influenced turns can't auto-fire even tools that normally would.
- The FIDES check sits at the same dispatch chokepoint as `safety_block()`, evaluated **before** the tool runs.

**Kill-switch:** **`JARVIS_FIDES_INVARIANT=0`** (default on) disables the taint gate; Layer A's `JARVIS_OUTPUT_FIREWALL=0` disables the sanitizer independently. Ship both in WARN mode (security_events only) → observe false-positive rate → flip to enforce, exactly as the LLM Guard secrets/PII layers were rolled out.

**Why this over LlamaFirewall AlignmentCheck:** deterministic, no extra model, reuses `approval_store` + `mac_control_safety` + `security_events` we already run. It is the cheap structural analogue of AlignmentCheck's goal-hijack defense (Phase 1.2).


---

## Out-of-scope discoveries (logged, not fixed)

1. **launchd auto-start was down at session start — root cause was sandbox-tainted log files; RESOLVED this session.** At session start the server was already down (`launchctl list` → `com.jarvis.assistant` last-exit **1**), and `./jarvis_ctl.sh restart` reported success while the job kept exiting 1 with **zero log output** (it couldn't even open its log file for append). This is the "persistent sandbox taint on a former launchd log target" gotcha from `reference_restart_gotchas` item 3: once `logs/jarvis.log`/`logs/jarvis_error.log` are tainted, the launchd-spawned bash can't open them, the inline `>>` redirect fails, and bash exits 1 before uvicorn runs. (The kernel `(Sandbox) … deny file-read-data …/Documents/jarvis/tools` lines in the system log are from other system daemons and were a red herring.) **Fix applied:** removed the two tainted log files from a Terminal (which has Documents access) and re-`bootstrap`ped the job — the inline `>>` recreated them fresh and the server came up in ~3s under launchd (pid confirmed, status exit 0). The durable KeepAlive-managed server is restored and **both fixes are verified live under it**. Not a security issue and not caused by this session's changes.
2. **`datetime.utcnow()` DeprecationWarnings** across `web/server.py:869-870`, `core/proactive_alerts.py:137` (Python 3.13). Cosmetic; will become errors in a future Python. Not touched.
3. **`jarvis.db` present but 0 bytes and untracked** in the repo root. Left as-is (not this session's artifact; not committed).

---

## End-of-session summary

- **Implemented + live-verified + pushed to main (`c2e21b0`):** WS Origin validation (CSWSH close) on `/ws` and `/ws/screen`; token redaction in uvicorn logs. 17/17 pending-gate tests pass.
- **Documented, not implemented:** mobile token query→header migration (needs a jarvis-mobile release) + `JARVIS_API_TOKEN` rotation (live token is in pre-existing logs); HTTP-route Origin allowlist extension; the full Phase 4 tool-output firewall + FIDES invariant (design + ready-to-run session prompt in `SESSION_PROMPT_output_firewall.md`).
- **Verdicts:** CVE-2026-35022 not exploitable (versions above range, no auth helpers); LlamaFirewall = adapt the pattern, don't install; native Agent SDK sandbox does **not** cover the self-coder (Bash-scoped; self-coder uses in-process MCP shell) and does **not** supersede the OpenHands port.
