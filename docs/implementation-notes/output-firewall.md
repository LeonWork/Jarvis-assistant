# Jarvis Session Prompt — Tool-Output Firewall + FIDES Turn-Taint Invariant (Implementation)

## Context
You are in the Jarvis checkout. This implements the Phase 4 design from an internal security audit (a point-in-time assessment, not included in the public repository): its §"Phase 4" was the spec and §2.3 the trifecta tool map. The WS-CSWSH hole and token-log leak were fixed in the prior session; this session adds the **indirect-prompt-injection** defense that matters once Gmail automation lands. Ship both layers **WARN-mode first**, each behind a kill-switch, mirroring how the LLM Guard secrets/PII layers were rolled out (`project_guardrails_security`).

## Prerequisite reads (do before coding)
- The Phase 4 design + §2.3 trifecta tool map from the internal security audit (not included in the public repository).
- `tools/approval_store.py` (stage/get_pending/resolve, 120s/4-turn TTL, kinds), `tests/test_pending_gate.py`.
- `tools/mac_control_safety.py` (DESTRUCTIVE / FINANCIAL / BLOCKED_CONTEXTS / APPROVAL_PHRASES / is_destructive / safety_block).
- `tools/security_events.py` and `core/guardrails.py` (the WARN-mode event pattern + `guard_scan` seams).
- Dispatch chokepoints: `voice/voice_assistant.py::_dispatch_action` (~:1344), `web/server.py` `/ws` loop (~:1270), `agents/control_agent.py` do() loop, the workflow engine.

## Build — Layer A: output firewall
1. `core/output_firewall.py::firewall_tool_output(text, source, turn) -> FirewallResult(clean_text, tainted, flags)`.
2. Detectors (regex/heuristics; leave a classifier hook at the same seam): imperative-override, fake tool/role blocks, zero-width/Unicode-tag chars, hidden HTML/CSS, base64/`data:`/off-host exfil URLs, secret solicitation.
3. Action: fence untrusted content in `<untrusted-content source=…>…</untrusted-content>`, strip zero-width/tag chars, defang URLs; emit a `security_events` row. **WARN mode:** log + set `tainted`, do NOT strip yet.
4. Wire at every U=✅ intake: Gmail bodies, GPT-Researcher output, browser-use page text, self-coder file reads, iMessage bodies, calendar text, screen OCR.
5. Kill-switch `JARVIS_OUTPUT_FIREWALL=0` (default on, WARN mode).

## Build — Layer B: FIDES invariant
1. `core/turn_taint.py::TurnTaint` — created at each user-turn boundary; `tainted` flips True when Layer A flags OR any U=✅ tool output is consumed. **Thread it explicitly** into dispatch (do NOT rely on `contextvars` — tool work runs in executor/voice threads that a ContextVar won't cross). For `do()`/workflow, accumulate taint across the composite turn's sub-steps.
2. Gated destructive/external set = union of `mac_control_safety.DESTRUCTIVE`+`FINANCIAL`+`BLOCKED_CONTEXTS`, approval kinds `gmail_send`/`gmail_reply`/`bulk_archive`, `imessage.send_message`, browser-use submit/consequential, calendar create/update/respond, instagram post, self-coder git commit/push + out-of-repo writes.
3. Invariant check at the dispatch chokepoint, **before** the tool runs, **beside** `safety_block()`: if `turn.tainted` and tool ∈ gated set → require a **staged + CONFIRMED** `approval_store` row for that action; else refuse and stage one. **Reuse `approval_store` — do not build a new approval path.** Untainted turns: behavior unchanged.
4. Kill-switch `JARVIS_FIDES_INVARIANT=0` (default on).

## Verification (evidence required, no mocked network behavior)
- Unit: firewall detectors (TP on a corpus of injection strings, FP on benign email/web text); `TurnTaint` accumulation across `do()` sub-steps.
- Integration: tainted turn + gated tool → refused-and-staged; untainted turn → unchanged; confirmed approval in a tainted turn → fires. Run `tests/test_pending_gate.py` (expect 17 pass) + new tests. Scope pytest to specific files; never run `tests/run_voice_pipeline_test*.py`.
- End-to-end (WARN mode): feed a real injected email/web page through the pipeline, show a `security_events` row is written and `turn.tainted` is set, and that with the invariant ENFORCED the send is blocked pending confirmation.

## Guardrails / scope
- Do NOT change the approval-store schema or the existing pending-gate semantics — only ADD a precondition.
- No new heavyweight deps (no LlamaFirewall / Llama models). Regex/heuristics + existing infra only.
- `git add` touched files only; commit + push to main; `./jarvis_ctl.sh restart`; confirm `/health`.
- Update memory (`project_guardrails_security` or a new `project_output_firewall`) at session end.
