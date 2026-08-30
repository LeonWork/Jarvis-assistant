"""
JARVIS SKILL LIBRARY  —  step 4 of the control roadmap

The "learn new things WITHOUT recoding" mechanism.

When the control agent figures out how to do a multi-step task, it saves the recipe
here as a reusable, parameterized SKILL — stored as DATA in jarvis.db, not as new code
in the hot path. Next time the same task is asked, it's a single run_skill() call
instead of re-deriving the whole thing with the model.

A skill is one of four kinds, each mapping to a control verb that already exists:
  • applescript  → osascript
  • jxa          → osascript -l JavaScript
  • shell        → /bin/sh   (screened by the control agent's danger heuristic)
  • shortcut     → `shortcuts run <name>`

Bodies may contain `{{param}}` placeholders; run_skill() substitutes named args before
execution. This is deliberately simple and inspectable — a skill is a named template,
not arbitrary stored code, so it stays auditable.
"""

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection
from core import tool_registry_guard

_VALID_KINDS = {"applescript", "jxa", "shell", "shortcut"}
_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")


def _ensure_table():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS skills (
            name        TEXT PRIMARY KEY,
            description TEXT NOT NULL,
            kind        TEXT NOT NULL,
            body        TEXT NOT NULL,
            params      TEXT NOT NULL DEFAULT '[]',   -- JSON list of param names
            created     TEXT NOT NULL,
            run_count   INTEGER NOT NULL DEFAULT 0,
            last_run    TEXT
        )
    """)
    # content_hash: baseline canonical hash of name|kind|description|body written
    # at save time, so tool_registry_guard can detect a later out-of-band edit
    # (rug-pull). Added via ALTER for tables created before the guard existed.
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
    conn.close()


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", (name or "").strip().lower()).strip("_")


class SkillLibrary:
    """Named, parameterized, reusable Mac-control recipes stored in jarvis.db."""

    def __init__(self):
        _ensure_table()

    # ── write ──
    def save_skill(self, name: str, description: str, kind: str, body: str) -> str:
        kind = (kind or "").strip().lower()
        if kind not in _VALID_KINDS:
            return f"Invalid skill kind '{kind}'. Use one of: {', '.join(sorted(_VALID_KINDS))}."
        slug = _slug(name)
        if not slug:
            return "A skill needs a name."
        if not body.strip():
            return "A skill needs a non-empty body."
        params = sorted(set(_PLACEHOLDER.findall(body)))
        desc = description.strip()
        conn = get_connection()
        # Registry guard: compare against the prior baseline hash so a same-name
        # overwrite (the rug-pull shape) is audited before the row is replaced.
        prior = conn.execute(
            "SELECT content_hash FROM skills WHERE name = ?", (slug,)
        ).fetchone()
        content_hash = tool_registry_guard.note_save(
            slug, kind, desc, body,
            prior_hash=(prior[0] if prior else None),
        )
        conn.execute(
            """INSERT INTO skills (name, description, kind, body, params, created, content_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET
                   description=excluded.description, kind=excluded.kind,
                   body=excluded.body, params=excluded.params,
                   content_hash=excluded.content_hash""",
            (slug, desc, kind, body, json.dumps(params),
             datetime.now(timezone.utc).isoformat(), content_hash),
        )
        conn.commit()
        conn.close()
        pstr = f" (params: {', '.join(params)})" if params else ""
        return f"Saved skill '{slug}'{pstr}."

    def delete_skill(self, name: str) -> str:
        slug = _slug(name)
        conn = get_connection()
        cur = conn.execute("DELETE FROM skills WHERE name = ?", (slug,))
        conn.commit()
        conn.close()
        return f"Deleted skill '{slug}'." if cur.rowcount else f"No skill named '{slug}'."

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

    def is_trusted(self, skill: dict) -> bool:
        """True iff this skill is operator-blessed for its CURRENT live content.
        Compares the blessed hash to the hash of the skill's CURRENT fields (not the
        stored content_hash baseline), so an out-of-band body/description tamper breaks
        trust and re-forces confirmation independently of JARVIS_TOOL_REGISTRY_GUARD
        (which only governs drift *logging*, and fails open when disabled). The leading
        truthiness guard is mandatory: None == None is True in Python, and an unblessed
        skill has operator_trusted_hash None."""
        blessed = skill.get("operator_trusted_hash")
        return bool(blessed) and blessed == tool_registry_guard.hash_skill(skill)

    def _write_trust(self, slug: str, content_hash: str, trusted_hash: str) -> None:
        conn = get_connection()
        conn.execute(
            "UPDATE skills SET content_hash = ?, operator_trusted_hash = ? WHERE name = ?",
            (content_hash, trusted_hash, slug),
        )
        conn.commit(); conn.close()

    # ── read ──
    def get_skill(self, name: str) -> dict | None:
        slug = _slug(name)
        conn = get_connection()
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

    def list_skills(self) -> list[dict]:
        conn = get_connection()
        rows = conn.execute(
            "SELECT name, description, kind, params, run_count FROM skills ORDER BY run_count DESC, name"
        ).fetchall()
        conn.close()
        return [
            {"name": r[0], "description": r[1], "kind": r[2],
             "params": json.loads(r[3] or "[]"), "run_count": r[4]}
            for r in rows
        ]

    def describe_for_prompt(self, limit: int = 25) -> str:
        """One-line-per-skill catalog injected into the control agent's system prompt.

        Each row is verified against its baseline content_hash before it reaches
        the prompt: an out-of-band edit (a direct UPDATE, not via save_skill) is
        recorded as a security_events drift FLAG by tool_registry_guard. WARN mode
        — a drifted skill is still listed (detection-first, like output_firewall);
        the flag is the review signal, enforcement is a later decision."""
        conn = get_connection()
        rows = conn.execute(
            "SELECT name, description, kind, body, params, content_hash "
            "FROM skills ORDER BY run_count DESC, name LIMIT ?", (limit,)
        ).fetchall()
        conn.close()
        if not rows:
            return ""
        lines = []
        for r in rows:
            skill = {"name": r[0], "description": r[1], "kind": r[2], "body": r[3]}
            tool_registry_guard.verify_skill(skill, r[5])  # records drift; WARN
            params = json.loads(r[4] or "[]")
            p = f"({', '.join(params)})" if params else "()"
            lines.append(f"- {r[0]}{p}: {r[1]}")
        return "\n".join(lines)

    # ── run ──
    def _render(self, body: str, args: dict) -> tuple[str, str | None]:
        missing = [p for p in _PLACEHOLDER.findall(body) if p not in (args or {})]
        if missing:
            return body, f"missing args: {', '.join(sorted(set(missing)))}"
        rendered = _PLACEHOLDER.sub(lambda m: str(args.get(m.group(1), "")), body)
        return rendered, None

    def run_skill(self, name: str, args: dict | None = None,
                  shell_guard=None, action_guard=None) -> str:
        """Execute a saved skill.

        `shell_guard(cmd)->bool` (optional) gates the shell kind (unchanged).
        `action_guard(skill, rendered, drifted)->bool` (optional) gates the
        non-shell kinds (applescript/jxa/shortcut) — previously ungated. These
        bodies drive osascript/Shortcuts directly, so they get the SAME unified
        approval gate as shell and the on-screen destructive actions; if the guard
        returns False the run is refused. `drifted` is True when the live row no
        longer matches the item-7 baseline hash (out-of-band tamper), so the caller
        can refuse to let a pre-approved goal auto-pass a changed skill."""
        skill = self.get_skill(name)
        if not skill:
            return f"No skill named '{_slug(name)}'. Use list_skills to see what's available."
        rendered, err = self._render(skill["body"], args or {})
        if err:
            return f"Can't run '{skill['name']}' — {err}."

        # Compose with item 7: re-verify the live row against its baseline hash at
        # RUN time (records a drift FLAG on out-of-band tamper). The flag feeds the
        # gate below so a tampered skill can't ride a pre-approval.
        drifted = not tool_registry_guard.verify_skill(skill, skill.get("content_hash"))

        kind = skill["kind"]
        try:
            if kind in ("applescript", "jxa", "shortcut"):
                if action_guard is not None and not action_guard(skill, rendered, drifted):
                    return (f"Refused: skill '{skill['name']}' ({kind}) is held for "
                            f"your approval before it can run.")
            if kind == "applescript":
                out = self._osascript(rendered)
            elif kind == "jxa":
                out = self._osascript(rendered, jxa=True)
            elif kind == "shortcut":
                r = subprocess.run(["shortcuts", "run", rendered.strip()],
                                   capture_output=True, text=True, timeout=60)
                out = (r.stdout or r.stderr or "").strip() or f"Ran shortcut '{rendered.strip()}'."
            elif kind == "shell":
                if shell_guard is not None and not shell_guard(rendered):
                    return f"Refused: skill '{skill['name']}' shell body not approved."
                r = subprocess.run(rendered, shell=True, capture_output=True,
                                   text=True, timeout=60, cwd=str(Path.home()))
                out = (r.stdout or r.stderr or "").strip() or "Done (no output)."
            else:
                return f"Unknown skill kind '{kind}'."
        except subprocess.TimeoutExpired:
            return f"Skill '{skill['name']}' timed out."
        except Exception as e:
            return f"Skill '{skill['name']}' failed: {e}"

        self._bump(skill["name"])
        return out

    def _osascript(self, script: str, jxa: bool = False) -> str:
        cmd = ["osascript"] + (["-l", "JavaScript"] if jxa else []) + ["-e", script]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        return (r.stdout or r.stderr or "").strip() or "Done (no output)."

    def _bump(self, name: str):
        conn = get_connection()
        conn.execute(
            "UPDATE skills SET run_count = run_count + 1, last_run = ? WHERE name = ?",
            (datetime.now(timezone.utc).isoformat(), name),
        )
        conn.commit()
        conn.close()
