# Benign-Skill Allowlist — Design

**Date:** 2026-07-31
**Follow-up to:** skill-execution gate + FIDES `save_skill` coverage (commit `8efdc8f`, item 7 follow-up)
**Status:** approved design → implementation

## Problem

The July 31 fix routed every non-shell `run_skill` (applescript/jxa/shortcut) through
the unified `_approve`/pending gate via an injected `action_guard(skill, rendered,
drifted)`, and added `save_skill` to FIDES `GATED_KINDS`. Correct and tested — but a
side effect: **every non-shell `run_skill` now requires confirmation unless the goal is
pre-approved (`approve_risky`).** This kills the "learn a skill once → one-call reuse"
value for skills that are genuinely benign and run frequently (a saved window-layout
apply, a notification toggle).

## Goal

Let the operator (Leon) explicitly bless specific skills so they skip the execution-time
`action_guard` confirmation — **without** reintroducing the hole the July 31 fix closed.

## Hard constraints (carried forward, non-negotiable)

1. **No `is_destructive`-style static classifier** on skill bodies. `do shell script`
   (and JXA/Shortcuts escape hatches) defeat static analysis — a classifier here is false
   security. Not built, not resurrected as a keyword denylist.
2. **Allowlist is explicit operator opt-in**, per-skill. Never inferred from usage
   frequency, never auto-granted, never a wildcard.
3. **Allowlisting never bypasses drift detection.** A drifted skill (live body hash ≠
   baseline) still forces confirmation regardless of allowlist state. Allowlisting only
   exempts a skill from the *baseline* confirmation requirement when it is verified
   un-drifted **and** the blessed content still matches.
4. **`save_skill` in a tainted turn stays FIDES-gated** regardless of allowlist status.
   The allowlist affects only execution-time confirmation for already-saved skills in
   clean turns.

## Key decision: trust is pinned to the content hash, not the name

Storage is a new column **`skills.operator_trusted_hash TEXT NULL`**, set to the skill's
`content_hash` value at blessing time (`canonical_hash(name|kind|description|body)`).

**Why hash-pinned, not a name-keyed boolean.** A name-pinned boolean would let a
`save_skill` overwrite — the normal `ON CONFLICT DO UPDATE` self-improvement path —
silently inherit trust: the overwrite rewrites `content_hash` in lockstep, so the live
body would still equal the freshly-written `content_hash` (not "drifted"), and the boolean
would wave the *new, unblessed* body through. Pinning trust to the blessed hash means any
edit to the body breaks `operator_trusted_hash == content_hash` and forces re-blessing.
Trust is bound to exact content.

**Why a column, not a side `skill_allowlist` table.** The pin is 1:1 with a skill row,
keyed by the same PK (`name`), and is read in the *same* `get_skill` query that already
fetches `content_hash` (no join). It is deleted automatically when the skill is deleted; a
side table would orphan. Same `ALTER TABLE … ADD COLUMN` pattern used for `content_hash`.

**`operator_trusted_hash` is excluded from `canonical_hash`.** Blessing must not change a
skill's content hash — otherwise granting trust would itself trip drift detection and a
freshly-blessed skill would instantly look "drifted." Trust and drift stay orthogonal.

## Gate wiring (decision stays in the `action_guard` closure)

`tools/skill_library.py` stays mechanism-only: `get_skill` surfaces `operator_trusted_hash`
alongside `content_hash`; `run_skill` still computes `drifted` at run time and passes the
skill dict to `action_guard`. The decision lives in the closure in
`agents/control_agent.py`:

```python
def action_guard(skill, rendered, drifted):
    desc = f"Run skill '{skill['name']}' ({skill['kind']}):  {rendered[:200]}"
    if drifted:                                    # unchanged — drift always confirms
        return self._approve(f"⚠ Skill … CHANGED … {desc}", approve_risky=False)
    if skill["operator_trusted_hash"] and \
       skill["operator_trusted_hash"] == skill["content_hash"]:
        return True                                # blessed *this exact content* → skip
    return self._approve(desc, approve_risky)      # unchanged default
```

Because `drifted` is tested **first**, an allowlisted-but-drifted skill still confirms
(constraint #3). The **truthiness guard is mandatory**: a legacy/never-blessed skill can
have `operator_trusted_hash = NULL` and `content_hash = NULL`, and `None == None` is
`True` in Python — the leading truthiness check prevents that from skipping confirmation.

## Admin path: `scripts/skill_trust.py` CLI

Blessing happens through an explicit, auditable CLI — **not** reachable via a spoken/typed
command that could be socially engineered. Subcommands: `grant <name> [--force]`,
`revoke <name>`, `list`. Thin wrapper over a new library method:

```
SkillLibrary.set_trusted(name, *, trusted: bool, actor: str, reason: str = "",
                         force: bool = False) -> str
```

**`grant` branches on drift state — it must NOT treat "hash missing" and "hash stale" the
same:**

1. **`content_hash IS NULL`** (true legacy row, no baseline ever existed) → compute
   `canonical_hash` from the current body and backfill it silently, setting both
   `content_hash` and `operator_trusted_hash` to that value. Expected, no gate.
2. **`content_hash IS NOT NULL` AND `verify_skill` currently reports drift** (live body ≠
   stored baseline) → **REFUSE to grant by default.** Print the drift (stored baseline
   hash vs the newly-computed live hash; body diff if the prior body is recoverable).
   Require explicit **`--force`** to proceed. A forced grant sets
   `operator_trusted_hash` (and re-baselines `content_hash`) to the current live hash and
   logs **distinctly**: `scanner="operator_grant_forced"`, so a forced grant over drifted
   content is auditable and distinguishable from a normal grant.
3. **`content_hash IS NOT NULL` AND undrifted** → normal path: `operator_trusted_hash =
   content_hash`. No gate.

**Rationale for the split:** without it, granting trust on an already-drifted skill would
in a single step (i) silently accept tampered content as the new trusted baseline **and**
(ii) exempt that content from future confirmation — worse than having no allowlist at all,
because the operator's "bless" action would launder a tamper into trusted state. The
default-refuse + `--force`-with-distinct-audit path keeps an operator who genuinely wants
to re-bless edited content able to do so, but never silently.

- `revoke`: sets `operator_trusted_hash = NULL`.
- **`grant` prints the skill's name / kind / description (and body if reasonably short)
  before writing** — blessing requires the operator to have actually looked at what they
  are trusting, not merely typed a name.
- Non-forced grant/revoke log `scanner="operator_grant"`; forced grant logs
  `scanner="operator_grant_forced"`. All rows: `source="skill_allowlist"`,
  `verdict=FLAG`, `mode="warn"`, findings carrying `{action, skill, actor, hash_prefix}`.
  No raw body persisted.

A voice/chat "trust this skill" command is a **separate, higher-risk follow-up** — not
built this session (bureaucratic friction on granting trust is a feature).

## Untouched (defense in depth on the other axis)

`save_skill` FIDES gating and `run_skill` membership in `GATED_KINDS` are unchanged. The
allowlist operates only at the clean-turn `_approve` confirmation layer; a tainted turn
still FIDES-blocks a trusted `run_skill` before `action_guard` is ever reached.

## Test matrix (real `SkillLibrary` / `_approve` / `fides_check`, not mocks)

- (a) allowlisted + un-drifted → skips confirm (runs one-call).
- (b) allowlisted + drifted (DB row tampered out-of-band after blessing) → still confirms.
- (c) not allowlisted → July 31 behavior unchanged (regression).
- (d) tainted-turn `save_skill` still FIDES-gated regardless of allowlist status.
- (e) NULL `operator_trusted_hash` == NULL `content_hash` does **not** skip confirm.
- (f) blessed → body edited via `save_skill` (content_hash moves) → trust no longer
      applies, confirm required (hash-pin, not name-pin, proven).
- (g) tainted-turn run of a trusted skill → still FIDES-blocked (untouched axis).
- (h) `set_trusted` writes a `security_events` grant row.
- (i) `grant` on a legacy NULL-`content_hash` skill → backfills silently, both hashes set.
- (j) `grant` on a drifted skill **without** `--force` → refused, drift diff shown, no
      write.
- (k) `grant` on a drifted skill **with** `--force` → succeeds, re-baselines, logs as
      `operator_grant_forced`.
- (l) `grant` on a normal undrifted skill → `operator_trusted_hash = content_hash`,
      logs as `operator_grant` (unchanged normal path).

## Verification standard

Full related suite (skill / control_agent / security / firewall / fides + pending-gate)
with pass counts; live server restart + `/health` check.

## Out of scope

Voice/chat trust-granting command; shell-kind consistency fix; `describe_for_prompt`
limit=25 re-verification gap; item 20 (skills-as-artifact) — design so item 20 can fold
this in later, but don't do item 20's work now.
