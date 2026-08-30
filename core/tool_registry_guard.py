"""Tool-description / registry guard (Layer B of the injection defense).

`output_firewall.py` sanitizes tool *results* before they re-enter model context.
This module covers the adjacent surface: the tool/skill *descriptions* the model
reads to decide WHAT to call — the "tool poisoning" / "rug-pull" class, where a
description that looked fine when it was registered is silently changed later and
re-enters a future prompt unverified.

Attack-surface reality (audited 2026-07-29): Jarvis has **no externally-sourced
(MCP / network / plugin) tool descriptions** — the API `tools=` payloads are all
static in-repo Python, and the self-coder SDK sets `strict_mcp_config=True` +
`setting_sources=[]`, which walls off every config/plugin MCP server. The ONE
runtime-mutable description surface that reaches the model is the learned-skills
catalog (`tools/skill_library.py` → injected into the control-agent system prompt
at `agents/control_agent.py`). Skill names/descriptions/bodies are authored by
the model at runtime via the `save_skill` tool and stored as DB rows with an
`ON CONFLICT DO UPDATE` that silently overwrites — the exact rug-pull shape.

This guard hashes each skill's canonical content and detects two drifts:

  1. **overwrite drift** — `save_skill` re-writes an existing skill's
     description/body under the same name (possibly injection-steered). Recorded
     at save time; the write still proceeds (the model's self-improvement loop is
     not blocked) but the change is now audited.
  2. **out-of-band tamper** — the live DB row's content no longer matches the
     hash written at save time (a direct `UPDATE skills …`, not via save_skill).
     Detected when the catalog is built for the prompt.

WARN mode, mirroring `output_firewall.py`: it never blocks and never drops a
skill — it records a metadata-only `security_events` FLAG row so the drift can be
reviewed on real traffic before any enforcement is switched on. Kill-switch
``JARVIS_TOOL_REGISTRY_GUARD=0`` makes every entry point a no-op.

Storage: the baseline hash lives in a new `skills.content_hash` column (a registry
needs keyed lookup, which the append-only `security_events` log can't give); the
drift *audit* reuses `security_events`, matching the guardrails/firewall pattern.
No new dependency — the hashing/re-verification idea follows Invariant Labs'
`mcp-scan`, but is a small bespoke primitive, not a vendored one.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))


def _enabled() -> bool:
    return os.getenv("JARVIS_TOOL_REGISTRY_GUARD", "1").strip() != "0"


def canonical_hash(name: str, kind: str, description: str, body: str) -> str:
    """SHA-256 over a byte-identical canonical serialization of the fields that
    reach the model (name/kind/description) plus the executable body. Any change
    to any field yields a different hash. Stable across processes/runs."""
    canon = json.dumps(
        {"name": name or "", "kind": kind or "",
         "description": description or "", "body": body or ""},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(canon.encode("utf-8", "replace")).hexdigest()


def hash_skill(skill: dict) -> str:
    """Canonical hash of a skill dict/row (keys: name, kind, description, body)."""
    return canonical_hash(
        skill.get("name", ""), skill.get("kind", ""),
        skill.get("description", ""), skill.get("body", ""),
    )


def _record(kind: str, name: str, old_hash: str, new_hash: str,
            session_id: str = "") -> None:
    """Append one drift FLAG to security_events (metadata only — never the raw
    description/body). Fully guarded: an audit-write failure never breaks flow."""
    try:
        from tools import security_events
        security_events.record(
            direction="input",
            source="skill_registry",
            scanner="tool_registry_guard",
            verdict=security_events.FLAG,
            mode="warn",
            finding_count=1,
            findings=[{
                "type": kind,               # 'skill_overwrite' | 'skill_hash_mismatch'
                "skill": name,
                "old_hash": (old_hash or "")[:16],
                "new_hash": (new_hash or "")[:16],
            }],
            content_len=0,
            content_sha256=new_hash or "",
            session_id=session_id,
        )
    except Exception:
        pass


def note_save(name: str, kind: str, description: str, body: str,
              prior_hash: str | None, session_id: str = "") -> str:
    """Called by save_skill BEFORE the row is written. Returns the new content
    hash to persist alongside the row. If a skill of this name already existed
    with a DIFFERENT hash, records an overwrite-drift FLAG (WARN — the write is
    NOT blocked; the model's self-improvement loop keeps working)."""
    new_hash = canonical_hash(name, kind, description, body)
    if not _enabled():
        return new_hash
    if prior_hash and prior_hash != new_hash:
        _record("skill_overwrite", name, prior_hash, new_hash, session_id)
    return new_hash


def verify_skill(skill: dict, stored_hash: str | None,
                 session_id: str = "") -> bool:
    """Called when the catalog is built / a skill is about to run. Recomputes the
    live row's hash and compares to the baseline written at save time. Returns
    True if consistent (or unknown-baseline / guard disabled — fail-open WARN),
    False on mismatch, recording a tamper FLAG. Never raises."""
    if not _enabled():
        return True
    if not stored_hash:
        return True  # legacy row saved before hashing existed — nothing to compare
    live = hash_skill(skill)
    if live == stored_hash:
        return True
    _record("skill_hash_mismatch", skill.get("name", ""), stored_hash, live,
            session_id)
    return False
