# Self-Coder Agent — Safety & Capability Audit

**Date:** 2026-06-29
**Scope:** `agents/self_coder.py` (class `SelfCoder`) + its live dispatch paths in
`voice/voice_assistant.py` and `web/server.py`. Read-only investigation; no agent
invoked to perform a real task during the audit.

**Why this matters:** Leon's long-term plan is for this agent to build out and test
future phases (Gmail/Calendar/etc.) with less hand-driving. Findings are weighted
not just on "is it broken" but on "how much should be trusted to act with less
supervision" — safety/verification rigor matters as much as raw capability.

---

## Remediation status (top of file — read this first)

| # | Gap | Severity | Status |
|---|-----|----------|--------|
| A1 | Default `execute_task` commits + restarts the live server with no enforced test gate | 🔴 Highest | ✅ **CLOSED** (d4402a1) for all live dispatch paths |
| A2 | Agent can edit its own guardrails / other modules' safety code | 🔴 High | ✅ **CLOSED** (d4402a1) via protected-path denylist |
| A5 | Autonomous self-healer (`fix_routing`) live-patches + restarts on `stop_reason` alone | 🟠 High | ✅ **CLOSED** (d4402a1) — `_run_local_tests()` gate before `FIXED` |
| A3 | `run_bash` blocklist is substring-only, trivially bypassed | 🟠 High | ✅ **CLOSED** — replaced with a deny-by-default allowlist (metachar ban + command-shape allowlist) |
| A4 | `git_commit` uses `git add -A` (blast radius) | 🟠 Med | ✅ **CLOSED** (dd284bf) — `git_commit` now stages only the files the agent touched (`git add -- <files>`); `-A` remains only on the explicit human "save your changes" path |
| A6 | "passed"/"FIXED" derive from `stop_reason`/model text, not verification | 🟡 Med | 🟡 Partially mitigated — routed paths + `fix_routing` now gated by real tests |
| B1 | `web_search` tool defined but never wired → research runs on stale knowledge | 🟡 Cap | ✅ **CLOSED** (7143701) — `WEB_SEARCH_TOOL` added to the active tool list; research/build-out now grounds on live results, and `curl` was removed from the `run_bash` allowlist as the last external-reach path |
| B2 | Test suite is two static checks (py_compile + one import), no behavioral check | 🟡 Cap | ✅ **CLOSED** (30f56ae) — added `tests/test_pending_gate.py` (9 real behavioral tests of the confirm/cancel/TTL gate, executor side-effect mocked only); `_run_local_tests()` now runs it as a third gate |
| B3 | No rollback after restart if a committed change breaks the server | 🟡 Cap | ✅ **CLOSED** (30f56ae) — `/health` liveness endpoint + `_deploy_and_verify()` post-merge helper: polls health, auto-`git revert`s + pushes + restarts if the deploy is broken |
| B4 | The hardened `autonomous_change()` harness was unreachable | 🔴 → ✅ | ✅ **CLOSED** (d4402a1) — now wired to the live build paths |
| C1 | Every task runs on Opus through the full build flow regardless of complexity — a read-only query cost $0.94 (full-file reads + branch/test/PR) | 🟡 Cost | ✅ **CLOSED** (2f94170) — cost-tiered routing: read-only/inspection tasks → cheap model + read-only + 6-iter cap + no build flow; code-writing → Opus + full safety flow unchanged |

**Closure commit:** `d4402a1` — *"Route self-coder live paths through safe
autonomous_change harness; add protected-path denylist."* Live-verified end to end
(branch→test→PR happy path produced PR #5, since closed; denylist blocks protected
files/symbols while allowing normal edits; `fix_routing` test gate runs).

**B2 + B3 closure commit:** `30f56ae` — *"B2: real behavioral gate test suite; B3:
post-deploy health check + auto-rollback."* Live-verified: the 9-test gate suite
passes in <1s and now runs inside `_run_local_tests()`; the rollback path was driven
end to end against a throwaway repo (dead health port → `git revert --no-edit` →
content restored → revert pushed → restart fired), and the new unauthenticated
`/health` endpoint returns `200 {"status":"ok"}` on the live restarted server.

**C1 closure commit:** `2f94170` — *"Add cost-tiered routing for self-coder: cheap
model + no build-flow for read-only tasks."* A `_classify_task()` word-boundary
keyword check routes via `route_task()`: read-only/inspection tasks run
`MODEL_SIMPLE` (sonnet) in `read_only=True` mode with a 6-iteration cap and no
branch/test/PR; code-writing tasks keep Opus + the full `autonomous_change()` flow.
Classification is biased to "build" (build verb or no signal → build), so a real
code change can never land on the cheap no-safety path. Live-verified: the original
read-only task dropped **$0.94 → $0.0331** (~28×); a build task was confirmed
(dispatch + model + live clean-tree gate) to still reach the Opus safety harness;
cost estimation is now model-aware so the daily cap stays accurate on both tiers.

---

## 1. What it can actually do today

All implemented and live (not stubbed): read any file under `~/Documents/jarvis/`;
`write_file`; `patch_file` (unique-match find/replace); `list_files`; `run_bash`
(arbitrary shell, 60s); scoped `git_commit` (stages only touched files, A4) + commit;
push + open PR (`autonomous_change`/`gh`); restart the live server (`restart_jarvis`
via launchctl); install deps (via `run_bash`); live `web_search` (B1); multi-hour
`deep_research`. Agentic loop: prompt-cached transcript, cost-tiered (C1) —
code-writing on Opus 4.8 up to 20 iterations, read-only/inspection on sonnet-4-6
(read-only, 6-iteration cap, no build flow).

**Previously-dead capability now live (B1 — closed, 7143701):** `WEB_SEARCH_TOOL` is
now in the active tool list, so `research_and_learn`'s "run 6 web searches" performs
real search and grounds on live results instead of stale built-in knowledge. `curl`
was removed from the `run_bash` allowlist now that `web_search` is the sanctioned
external-reach path.

## 2. How it's invoked

- **Keyword routing** → `action_type == "self_code"` → `_handle_self_code`. Direct
  dispatch, no confirmation gate.
- **Autonomous self-healer** → on `_GAP_PHRASES` detection (action/hybrid intent),
  a background thread fires `fix_routing` → patches `voice_assistant.py` → restarts.
  Fires from both voice (voice_assistant.py:~1190) and web chat (server.py:~1886).
- **Initiative-accept "build"** → `self_coder.test_fix` (the one path through the
  unified pending-action gate).
- **Pattern-gap "code it"** → `_handle_pending_pattern_gap`.

## 3. Safety boundaries

**Exists:** path jail (`_resolve_path` rejects outside `JARVIS_DIR`); `.env`
protection; bash blocklist (`["rm -rf /", "sudo", "--force"]`, substring); daily
spend cap ($5) + per-task budget; `read_only` mode; `autonomous_change()` harness
(clean-tree precondition → branch → test gate → commit-on-branch → push/PR →
hard-reset+delete on failure).

**Closed since audit (d4402a1):**
- The three live code-writing dispatch sites — `_handle_pending_pattern_gap` "code
  it"/"build it", `_handle_self_code` "add a feature", and the `_handle_self_code`
  fallthrough — now call `autonomous_change()` instead of the unguarded
  `execute_task(auto_commit=True)` default. (The audit originally counted two; the
  "add a feature" branch was a third in the same risk class and was also repointed.)
- **Protected-path denylist** in `write_file`/`patch_file`: file-level block on
  `agents/self_coder.py` and `tools/mac_control_safety.py`; symbol-level block on
  gate primitives in `voice/voice_assistant.py` (`_pending_action_dispatch`,
  `_pending_action_spec`, `_stage_pending_action`, `_pending_message`,
  `_STRICT_CONFIRM_PHRASES`, `_STRICT_CANCEL_PHRASES`), `tools/gmail.py`
  (`_pending_bulk`, `_pending_bulk_active`, `_CONFIRM_WORDS`), and
  `tools/gmail_calendar.py` (`_pending_reply`, `_CONFIRM_WORDS`). Reads are
  untouched. Rationale: `self_coder.py` is blocked at file level because the worst
  failure is the agent quietly removing its own brakes and that logic is spread
  across the file; mixed files (voice_assistant, gmail) use symbol-level so
  legitimate routing/feature work still passes while the confirmation gate is frozen.

**Closed since (allowlist session):** `run_bash` no longer has a full shell. The
substring blocklist is replaced by a deny-by-default allowlist (`_validate_bash_command`):
layer 1 rejects any chaining/substitution/redirection metacharacter (`; | & > < ` `` ` ``
` $ ( )`); layer 2 permits only specific command shapes — `python3 -m py_compile|pytest`,
`python3 <repo .py>`, `pip install <package>` (plain names only — no flags/URLs/`-r`/`-e`),
read-only git + `git checkout -- <file>`, and read-only inspection tools. `python -c`,
`rm`, `chmod`, `pkill`, `sudo`, `mv`, and `curl … | bash` are all rejected. `curl` was
since removed from the allowlist entirely (B1 closed → `web_search` is the sanctioned
external-reach path), so `run_bash` now has no network reach at all. **Residual:**
`pip install <name>` keeps a supply-chain trust assumption — noted as an accepted
trade-off.

## 4. Verification rigor

Default `execute_task` never ran the code it wrote (relied on the model voluntarily
running py_compile). **Closed for the routed paths**: they now go through
`autonomous_change`'s `_run_local_tests()` gate, and `fix_routing` requires the same
suite before signaling success. **The suite now has a behavioral tier (B2 — closed,
30f56ae):** py_compile of 5 named files + `import web.server` + `pytest
tests/test_pending_gate.py` (9 real confirm/cancel/TTL gate tests). A change that
compiles and imports but silently breaks the pending-action gate now fails the gate.

## 5. Failure history (confirmed)

- **Commit `9805532`** — cited as the proof-of-concept autonomous fix; `git show
  --stat` showed it actually swept **7 files / +149 lines** into one commit via
  `git add -A` while fixing one Deepgram bug (per the internal deep-test report,
  which is not included in the public repository). Now fully
  closed (A4, dd284bf): `git_commit` stages only the files the agent touched, so it
  can no longer sweep unrelated working-tree edits into a commit (the clean-tree
  precondition on the routed paths remains as a second layer).
- `deep_research`/`research_and_learn` have a documented write-skipping confabulation
  pattern (model answers in text without saving) caught only by post-hoc
  file-existence retries.

## 6. Confabulation risk

"passed"/"completed" was derived from `stop_reason`, not verification. Research docs
no longer run on stale training data — `web_search` is wired (B1 closed) so they
ground on live results. The routed build paths and `fix_routing` are now gated by real
tests (A6 partially mitigated, B2 closed via the behavioral gate suite).

## 7. Scope / blast radius

Worst case at audit time (now reduced): could edit its own safety code (✅ blocked),
commit+restart with no test gate (✅ gated on routed paths), run arbitrary shell
(⬜ still open). It cannot push to `main` autonomously — routed builds commit on a
branch and open a PR for human merge.

## 8. Code health

Now participates in the safe harness for its higher-risk build actions (previously
only `initiative_accept → test_fix` used the unified gate). Remaining: duplicated
autofix logic across `voice_assistant.py` (`_run_autofix`) and `server.py`
(`_auto_fix_chat`); hardcoded `$5` cap; minor — on the success path
`autonomous_change` leaves the caller checked out on the `jarvis/auto-*` branch
rather than returning to base (harmless for the detached server).

---

## Prioritized remaining gaps (next sessions)

**All lettered gaps (A1–A6, B1–B4, C1) are now closed or partially mitigated — see
the status table.** Recap of the ones tracked here:

**Safety:**
1. ✅ A3 — DONE: `run_bash` substring blocklist replaced by a deny-by-default
   allowlist (metachar ban + command-shape allowlist); `curl` since removed.
2. ✅ A4 — DONE (dd284bf): `git_commit` stages only touched files instead of `git add -A`.

**Capability (for self-build-out):**
1. ✅ B1 — DONE (7143701): `web_search` wired so research/build-out grounds on current docs.
2. ✅ B2 — DONE (30f56ae): `_run_local_tests` now includes a real behavioral check
   (`tests/test_pending_gate.py`).
3. ✅ B3 — DONE (30f56ae): post-deploy `/health` check + auto-rollback via
   `_deploy_and_verify()`.

**Genuinely still open (lower priority, from §8 Code health):** duplicated autofix
logic across `voice_assistant.py` (`_run_autofix`) and `server.py` (`_auto_fix_chat`);
hardcoded `$5` daily cap; `autonomous_change` leaves the caller on the `jarvis/auto-*`
branch on success rather than returning to base (harmless for the detached server).
