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


def _print_skill(skill: dict, lib: "SkillLibrary") -> None:
    print(f"  name:        {skill['name']}")
    print(f"  kind:        {skill['kind']}")
    print(f"  description: {skill['description']}")
    trusted = "yes" if lib.is_trusted(skill) else "no"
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
            mark = "🔒" if lib.is_trusted(skill) else "  "
            print(f"{mark} {row['name']} ({row['kind']}) — {row['description']}")
        return 0

    if args.cmd == "grant":
        skill = lib.get_skill(args.name)
        if not skill:
            print(f"No skill named '{args.name}'.")
            return 1
        print("About to bless this skill for one-call reuse (no per-run confirmation):")
        _print_skill(skill, lib)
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
