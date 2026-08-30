# Production restart — picking up the local-tier and thinking fixes

**2026-08-27.** Restarted the live service so it picks up two fixes that were
only live in fresh processes: `JARVIS_USE_LOCAL_CONVO_TIER=0`
([voice-e2e-verification.md](voice-e2e-verification.md)) and the voice-path
thinking disable ([voice-thinking-truncation-fix.md](voice-thinking-truncation-fix.md)).

**Old pid 1507 → new pid 54583.** All three named traps checked; **none occurred**.

---

## Findings before touching anything

### 1. pid 1507 was live and still held pre-fix state — confirmed behaviourally

Not inferred from the previous session. `ps`: pid 1507, PPID 1, started
**Wed Aug 26 01:11:08**, holding `TCP *:8000 (LISTEN)`. Its environment is not
readable via `ps eww`, so the proof is behavioural — the live log was still
producing convo-tier failures at the moment of checking:

```
[Ambient] vision error: HTTPConnectionPool(host='localhost', port=11434) … Connection refused
[DBG WS] Control agent error: HTTPConnectionPool(host='localhost', port=11434) … Connection refused
```

Ambient vision runs on `MODEL_SIMPLE`, i.e. the conversational tier. A process
holding `USE_LOCAL_CONVO_TIER=False` cannot produce that line.

*Care taken:* `api_errors` also showed 22 `stream:`-prefixed rows after the
`.env` edit, which would look like proof — but they cluster exactly on this
session's two `pytest` runs, so they are **mine, not the service's**. The log
lines above are the clean discriminator.

### 2. Start mechanism — launchd, and the plist already matches the safe shape

`~/Library/LaunchAgents/com.jarvis.assistant.plist`, `state = running`,
`program = /bin/bash`, `runs = 1`, `pid = 1507`.

Checked against the documented exit-78 shape requirement:

| key | state | why it matters |
|---|---|---|
| `WorkingDirectory` | **absent** ✅ | a `~/Documents` path here is the documented exit-78 cause |
| `StandardOutPath` | **absent** ✅ | same |
| `StandardErrorPath` | **absent** ✅ | same |
| `ProgramArguments` | `/bin/bash -c "cd … && exec … >> logs/…"` ✅ | `cd` and redirection live **inside** the bash string, where xpcproxy never traverses them |
| `KeepAlive` | present (`true`) | **decides the restart method** |
| `RunAtLoad` | present (`true`) | |

The plist was already correct, so no edit was needed and no TCC re-grant risk
was introduced.

**Restart method chosen: `launchctl kickstart -k gui/$UID/com.jarvis.assistant`.**
It restarts the job *within the existing bootstrap* — the job is never
`bootout`/`bootstrap`-ed, so its loaded definition and TCC identity are untouched.
That deliberately avoids the unload/reload path where the documented plist and
trust regressions live. (`KeepAlive=true` means a bare `kill` would also respawn,
but `kickstart -k` is the explicit, race-free form.)

### 3. Zombie risk — it is not uvicorn, it is the child PII daemon

Port 8000 was held by 1507 alone. But 1507 had **one child**: pid 53587,
`tools/llmguard_pii_daemon.py`.

It communicates over **stdin/stdout pipes, not a port**
([pii_client.py:70](../tools/pii_client.py#L70)), so an orphan could not have
blocked the port even if it survived. Its stdin closes when the parent dies, so
it should exit on its own. Checked post-restart rather than assumed.

### 4. Qdrant — embedded, and this restart *does* touch it

No separate qdrant process exists. It is embedded in the service, and pid 1507
held `memory/qdrant_semantic/.lock` on fd 26. So the lock is released only on a
**full** exit of the service process, which links this trap directly to trap 3:
an incomplete exit would have left the new instance unable to acquire it and
silently broken semantic memory. Worth confirming rather than pre-emptively
"fixing" — there was nothing to fix, only something to verify after the fact.

### 5. Exit 78 — clean baseline

`last exit code = (never exited)`. The job had never exited since load, so there
was no pre-existing exit-78 history to disentangle from anything this restart
might cause.

---

## Restart

```
$ launchctl kickstart -k gui/501/com.jarvis.assistant
kickstart exit: 0

  t+2s   job_pid=54583  old_1507_alive=no  port8000_pid=free
  t+4s   job_pid=54583  old_1507_alive=no  port8000_pid=54583
  … stable through t+16s
```

Port 8000 was observed **free at t+2s and rebound by the new pid at t+4s** — a
clean release-then-bind, not an overlap. `runs` went 1 → 2.

---

## Post-restart verification

### Both fixes, against the live service

Driven over `/ws` (loopback is token-exempt), which dispatches through
`_va_instance` — the same VoiceAssistant path that carries `THINKING_OFF`:

```
sent: 'In one sentence, why is the sky blue?'
[+2012ms] jarvis 'Rayleigh scattering — air molecules scatter short blue
                  wavelengths far more than the longer red ones, so blue is
                  what floods your eyes from every direction.'
```

- **Config fix live** — a real, correct answer, not `localhost:11434`. The
  conversational tier reaches Claude.
- **Thinking fix live** — complete, non-empty, well-formed sentence. Not
  truncated, not empty, not mid-word.

### Traps, re-checked after the fact

| check | result |
|---|---|
| old pid 1507 | **gone** |
| old PII daemon 53587 | **gone** — exited with its parent, no orphan |
| uvicorn processes | **exactly 1** (54583) |
| zombie (state `Z`) processes | **0** |
| exit 78 | **not observed**; job `state = running`, `runs = 2` |
| `/health` | **200** |

### Qdrant lock transferred cleanly

```
pid 54583 fd 19u  memory/qdrant_semantic/.lock
pid 54583 fd 23u  …/collection/jarvis_semantic/storage.sqlite
pid 54583 fd 26u  …/collection/jarvis_semantic_entities/storage.sqlite
```

### Mem0 — a real write, not an absence of errors

`history` rows **256 → 257**, and the live turn is recorded verbatim:

```
2026-08-28T00:16:37Z user      | In one sentence, why is the sky blue?
2026-08-28T00:16:37Z assistant | Rayleigh scattering — air molecules scatter…
```

### LocalModelError rate

| window | total | convo-tier (`stream:`) |
|---|---|---|
| pre-restart, 23:52→00:14 (~22 min) | 65 | **22** |
| post-restart, 00:14→00:20 (~6 min) | **1** | **0** |

Convo-tier errors are **gone**. The single remaining row is a non-stream
fast-tier call at 00:16:33 — `classify_intent` on my test message — which is
**expected, not a regression**: `JARVIS_USE_LOCAL_FAST_TIER` is still `1` and
Ollama remains down by design. Held at 0 convo-tier across a further 2 minutes of
20-second sampling.

The total rate also dropped further than the fast tier alone explains, because
many pre-restart non-stream errors were ambient-vision calls on `MODEL_SIMPLE`;
those now succeed against Claude instead of failing.

---

## ⚠️ New consequence of the restart: background paths now cost money

Paths that were failing **for free** while misrouted are now making real Claude
calls. The ambient vision loop is the notable one — it screenshots and sends to
`MODEL_SIMPLE`, and post-restart it is succeeding:

```
[Ambient] vision: 'The user is debugging a "Jarvis" AI assistant project in VS Code…'
```

I flagged this as a possible balance drain and then measured it, which corrected
the concern: the loop is **properly rate-limited** —
`VISION_MIN_GAP = 60` (hard global floor of one call per minute) and
`VISION_PERIOD = 300` (same-app re-capture at most every 5 minutes), plus an
app-eligibility gate.

| scenario | rate | approx cost |
|---|---|---|
| worst case, rapid switching between eligible apps | 60/hr | ~$0.36/hr |
| steady state, one app | 12/hr | ~$0.07/hr |
| **observed in a 60s window** | **0** | — |

So: real, bounded, worth knowing against a ~$2.4 balance — hours-to-days, not
minutes. Not urgent, but it is new spend that did not exist yesterday.

## Notes

- `conversation_log.model_used` has recorded nothing since Aug 26, so it could
  not be used to confirm which model served the live turn. Pre-existing and
  unrelated to this restart; the behavioural evidence above is stronger anyway.
- `JARVIS_USE_LOCAL_FAST_TIER=1` and the down Ollama daemon are both unchanged,
  deliberately.
