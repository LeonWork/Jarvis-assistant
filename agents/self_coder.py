"""
JARVIS SELF-CODING AGENT
Jarvis reads his own codebase, writes patches, runs tests, commits to git,
and autonomously fixes bugs or adds features.
"""

import asyncio
import os
import re
import re as _re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

# The checkout root, derived from this file's own location — agents/self_coder.py
# is always one directory below it — so the repo works wherever it is cloned.
# JARVIS_DIR is also the jail every _resolve_path() write is checked against, so
# it must be the real root, not a guess at where the user keeps their code.
# JARVIS_DIR env var overrides it for unusual layouts (symlinked checkouts, etc).
JARVIS_DIR = Path(
    os.getenv("JARVIS_DIR") or Path(__file__).resolve().parent.parent
)

KNOWLEDGE_DIR = JARVIS_DIR / "memory" / "knowledge"
os.makedirs(KNOWLEDGE_DIR, exist_ok=True)

from core.api_client import call_claude
from core import langfuse_tracing  # observability-only trace store for routing
from core import task_budget  # item 9: in-context token-budget countdown
from config.config import MODEL_COMPLEX, MODEL_SIMPLE


def _guard_scan_output(content: str, *, source: str = "self_coder") -> None:
    """Additive: hand self-coder-generated content to the guardrails security
    layer before it is written to disk. WARN mode — detection/logging only, never
    blocks the write. Fully guarded so it can never break self-coding."""
    try:
        from core.guardrails import guard_scan
        guard_scan(content, direction="output", source=source)
    except Exception:
        pass

# ── Protected-path denylist ──────────────────────────────────
# The self-coder must never be able to disable its own brakes or another
# module's safety gate. Two tiers:
#
#   • _PROTECTED_FILES — pure safety machinery; NO write_file/patch_file at all.
#     Editing these stays a human-driven (Claude Code) task. self_coder.py is
#     here on purpose: the single worst failure mode is the agent quietly
#     removing its own guardrails, and the planned autonomy is about building
#     NEW capability modules — not rewriting the coder's own safety core.
#
#   • _PROTECTED_SYMBOLS — files that ARE legitimately self-editable (fix_routing
#     patches voice_assistant.py; a future Gmail/Calendar build-out extends the
#     gmail modules), but whose confirmation / pending-action gate primitives are
#     frozen. A write/patch is refused ONLY if its payload touches one of these
#     symbols, so ordinary feature/routing work passes while the gate that
#     protects destructive actions can't be weakened.
_PROTECTED_FILES = {
    "agents/self_coder.py",
    "tools/mac_control_safety.py",
    "tools/approval_store.py",   # persisted destructive-action confirmation gate
}

_PROTECTED_SYMBOLS = {
    "voice/voice_assistant.py": (
        "_pending_action_dispatch", "_pending_action_spec",
        "_stage_pending_action", "_pending_message",
        "_STRICT_CONFIRM_PHRASES", "_STRICT_CANCEL_PHRASES",
    ),
    "tools/gmail.py": (
        "_pending_bulk", "_pending_bulk_active", "_CONFIRM_WORDS",
    ),
    "tools/gmail_calendar.py": (
        "_pending_reply", "_CONFIRM_WORDS",
    ),
}


def _rel_to_jarvis(p: Path) -> str:
    """Repo-relative POSIX path for denylist comparison (canonical, post-resolve)."""
    try:
        return str(p.resolve().relative_to(JARVIS_DIR.resolve())).replace("\\", "/")
    except Exception:
        return str(p).replace("\\", "/")


def _protected_block(rel_path: str, *texts: str) -> str | None:
    """Return an error string if writing/patching `rel_path` is forbidden by the
    protected-path denylist, else None.

    `texts` are the change payloads scanned for symbol-level protection: the full
    content for write_file, or old_str + new_str for patch_file. Scanning new_str
    too means the agent can't *inject* a reference to a gate symbol either.
    """
    rel = rel_path.replace("\\", "/")
    if rel in _PROTECTED_FILES:
        return (f"BLOCKED: '{rel}' is a protected safety file — the self-coder "
                "cannot modify it. Changes to this file must be made by a human "
                "in a Claude Code session.")
    symbols = _PROTECTED_SYMBOLS.get(rel)
    if symbols:
        blob = "\n".join(t for t in texts if t)
        hit = next((s for s in symbols if s in blob), None)
        if hit:
            return (f"BLOCKED: this edit touches the protected safety-gate symbol "
                    f"'{hit}' in '{rel}'. You may extend this file with new "
                    "routing/features, but you cannot alter its confirmation gate.")
    return None


SELF_CODER_SYSTEM = """You are Jarvis's self-coding agent.
Repo: the Jarvis checkout (your working directory). Paths you give to tools are
resolved relative to it, so write them repo-relative ("core/foo.py").

Rules:
- Always read relevant files before writing anything.
- READ EFFICIENTLY: for a large file (hundreds+ of lines), don't read the whole
  thing. First locate the symbol with Grep (or `grep -n '<symbol>' <path>` via
  run_bash), then Read that file with offset/limit to pull just the relevant
  range. Reading a whole multi-thousand-line module up front wastes most of the
  task budget before you edit anything. Read a file in full only when it is small.
- Use Glob to find files by name/pattern, Grep to search contents, Read to view
  a file (with offset/limit for a window).
- PREFER patch_file over write_file for modifying existing files — it is safer.
- Only use write_file for brand-new files.
- After writing code, run `python3 -m py_compile <file>` via run_bash to check
  syntax.
- Never delete files. Never modify .env. Never commit API keys or secrets.
- You do NOT commit. When your change is complete and syntax-clean, stop and
  report what you changed; the harness runs the test gate and commits on green.

Tools available: Read, Grep, Glob, run_bash (allowlisted, non-mutating shell),
write_file, patch_file. In read-only/inspection mode you have ONLY Read, Grep, and
Glob — no write tools and no shell — so report your findings instead of changing
anything."""


# ── Pricing (single source of truth for both the final cost and the mid-loop
#    budget gate) ───────────────────────────────────────────────────────────────
# Opus 4.8: $5/M in, $25/M out. Sonnet 4.6: $3/M in, $15/M out. Cache read ≈ 0.1x
# input, cache write ≈ 1.25x input (per model). This is the SAME math the pre-SDK
# loop used; only the token SOURCE changed (SDK usage dicts instead of resp.usage).
def _price_tokens(model: str, in_t: int, out_t: int,
                  cache_r: int, cache_w: int) -> float:
    m = model or ""
    if "haiku" in m:
        in_rate, out_rate = 1.0, 5.0
    elif "sonnet" in m:
        in_rate, out_rate = 3.0, 15.0
    else:
        in_rate, out_rate = 5.0, 25.0  # opus / unknown
    return ((in_t / 1_000_000) * in_rate
            + (out_t / 1_000_000) * out_rate
            + (cache_r / 1_000_000) * (in_rate * 0.1)
            + (cache_w / 1_000_000) * (in_rate * 1.25))


# Model-visible tool names the SDK session exposes (built-ins + MCP-qualified
# shims), mapped to a short label + a human summary for progress callbacks.
def _progress_summary(name: str, inp: dict) -> tuple[str, str]:
    inp = inp or {}
    short = name.split("__")[-1] if name.startswith("mcp__") else name
    if name == "Read":
        return short, f"Reading {inp.get('file_path') or inp.get('path', '')}"
    if name == "Grep":
        return short, f"Searching — {inp.get('pattern', '')[:60]}"
    if name == "Glob":
        return short, f"Finding {inp.get('pattern', '')}"
    if short == "run_bash":
        return short, (inp.get("command", "") or "")[:60]
    if short == "write_file":
        return short, f"Writing {inp.get('path', '')}"
    if short == "patch_file":
        return short, f"Patching {inp.get('path', '')}"
    return short, short


def _usage_tokens(usage: dict | None) -> tuple[int, int, int, int]:
    """Pull (input, output, cache_read, cache_write) from an SDK usage dict,
    tolerating missing keys/None (fake transports, CLI version drift)."""
    u = usage or {}
    return (
        int(u.get("input_tokens", 0) or 0),
        int(u.get("output_tokens", 0) or 0),
        int(u.get("cache_read_input_tokens", 0) or 0),
        int(u.get("cache_creation_input_tokens", 0) or 0),
    )


# ── Tool implementations ─────────────────────────────────────

def _resolve_path(path: str) -> Path | None:
    """Resolve to absolute path, ensuring it stays inside JARVIS_DIR.

    The self-coder's working directory isn't always JARVIS_DIR, so relative
    project paths ("memory/...", "voice/...") and ~-prefixed paths are
    normalized to absolute before resolution.
    """
    # Relative project paths → anchor under the jarvis repo; ~ → home expansion.
    if not path.startswith('/') and not path.startswith('~'):
        path = str(JARVIS_DIR / path)
    path = os.path.expanduser(path)
    p = Path(path)
    if not p.is_absolute():
        p = JARVIS_DIR / p
    try:
        resolved = p.resolve()
        jarvis_resolved = JARVIS_DIR.resolve()
        if not str(resolved).startswith(str(jarvis_resolved)):
            return None
        return resolved
    except Exception:
        return None


def _tool_read_file(path: str, offset: int | None = None,
                    limit: int | None = None) -> str:
    """Read a file. With `offset`/`limit`, return only that 1-based line window
    (with line numbers) instead of the whole file — this is the budget lever that
    lets the agent pull one function out of a 3000-line module after locating it
    with `grep -n`, rather than ingesting the entire file (which previously burned
    most of a task's token budget on a single read before any edit was made).

    A full read of a large file also gets a one-line nudge at the top pointing at
    the cheaper offset/limit + grep-first workflow, so the model learns it."""
    p = _resolve_path(path)
    if p is None:
        return f"Error: path '{path}' is outside the jarvis directory"
    if not p.exists():
        return f"Error: file not found: {path}"
    try:
        text = p.read_text(encoding="utf-8")
    except Exception as e:
        return f"Error reading file: {e}"

    lines = text.splitlines()
    if offset is not None or limit is not None:
        start = max(1, offset or 1)
        end = (start + limit - 1) if limit else len(lines)
        window = lines[start - 1:end]
        numbered = "\n".join(f"{start + i}\t{ln}" for i, ln in enumerate(window))
        header = (f"[{path}: lines {start}-{min(end, len(lines))} of "
                  f"{len(lines)}]\n")
        return header + numbered

    if len(lines) > 600:
        nudge = (f"[NOTE: {path} is {len(lines)} lines. To save budget, prefer "
                 f"`grep -n '<symbol>' {path}` via run_bash to find the line, then "
                 f"read_file with offset/limit for just that range. Full contents "
                 f"below.]\n")
        return nudge + text
    return text


def _tool_write_file(path: str, content: str) -> str:
    p = _resolve_path(path)
    if p is None:
        return f"Error: path '{path}' is outside the jarvis directory"
    if p.name == ".env":
        return "Error: cannot modify .env"
    blocked = _protected_block(_rel_to_jarvis(p), content)
    if blocked:
        return blocked
    _guard_scan_output(content)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"Written: {path}"
    except Exception as e:
        return f"Error writing file: {e}"


# ── run_bash allowlist (replaces the old substring blocklist) ─────────────
#
# The old blocklist — ["rm -rf /", "sudo", "--force"] matched as substrings —
# was permissive by default and trivially bypassed: "rm -rf ~/Documents" (no
# leading slash), "chmod", "curl ... | bash", "git push --force-with-lease",
# "pkill", a heredoc writing outside the repo, "pip install <anything>".
#
# This flips the default from permit→deny. The shell is now DENY by default and
# only the small set of command SHAPES the self-coder actually needs are
# permitted, in two independent layers:
#
#   1. _BASH_METACHARS — any metacharacter that could chain a second command,
#      substitute command output, pipe to another interpreter, redirect, or
#      expand a variable is rejected outright. This is what makes the allowlist
#      hold under chaining: "git status && rm -rf ~" and "curl x | bash" never
#      reach layer 2.
#   2. Allowlist by command shape — the first token (and, for python/pip/git,
#      the sub-form) must match an explicitly permitted pattern, validated below.
#
# The path jail (_resolve_path) still governs the file tools underneath this;
# this allowlist is a second, shell-specific layer, not a replacement.

# Metacharacters that enable chaining / substitution / redirection / escape.
# Rejected anywhere in the command — even inside quotes. We err toward refusal;
# the agent can always re-issue a simpler single command.
_BASH_METACHARS = (";", "|", "&", ">", "<", "`", "$", "(", ")", "\n", "\r")

# Read-only / inspection binaries — safe with any (metachar-free) arguments.
# (No mutating tools here: rm/mv/cp/chmod/mkdir/touch/pkill/sudo are absent and
# therefore denied. `find` is intentionally excluded — its -delete/-exec flags
# mutate without a metacharacter; use list_files / grep instead.)
# `curl` was deliberately REMOVED once the web_search tool was wired in: it was
# the last network-reach path from run_bash (a bare `curl http://x/?d=...` can
# exfiltrate or pull arbitrary content even under the metachar ban). Live web
# access now goes through web_search, so run_bash has no external reach at all.
_BASH_SAFE_BINARIES = {
    "ls", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep",
    "pwd", "echo", "which", "file", "stat", "sort", "uniq", "diff",
    "tree",
}

# git subcommands the shell may run: read-only inspection plus the revert form
# "git checkout -- <file>" that fix_routing relies on. Commits and pushes go
# through the git_commit tool / _git helper, never run_bash, so push/reset/etc.
# are deliberately absent (this is what blocks "git push --force-with-lease").
_GIT_SAFE_SUBCMDS = {"status", "diff", "log", "show", "branch", "rev-parse", "stash"}

# A bare PyPI package name, optionally version-pinned with ==/!=/~= (==2.1.0).
_PKG_SPEC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*((==|!=|~=)[0-9A-Za-z.*]+)?$")


def _validate_pip(args: list[str]) -> str | None:
    """pip is allowed ONLY as `pip install <package> ...` with plain package
    names — no flags (-e/-r/--index-url), no local paths, no VCS/URLs. Those are
    the vectors that turn a dependency install into arbitrary code execution; a
    bare package name is the legitimate, expected need (see step-3 reasoning)."""
    if not args or args[0] != "install":
        return ("Error: pip is only allowed as 'pip install <package> ...' "
                "(no uninstall, no flags, no requirements files, no URLs).")
    pkgs = args[1:]
    if not pkgs:
        return "Error: 'pip install' needs at least one package name."
    for tok in pkgs:
        if tok.startswith("-"):
            return (f"Error: pip flag '{tok}' is not allowed — only plain package "
                    "names (no -e, -r, --index-url, etc.).")
        if "/" in tok or ":" in tok:
            return (f"Error: pip target '{tok}' looks like a path or URL — only "
                    "PyPI package names are allowed.")
        if not _PKG_SPEC_RE.match(tok):
            return f"Error: '{tok}' is not a valid package name."
    return None


def _validate_python(args: list[str]) -> str | None:
    """Allow `python -m py_compile|pytest|pip ...` and running a repo .py file.
    Block `-c` / stdin / arbitrary `-m` modules — inline code is a full escape."""
    if not args:
        return "Error: bare 'python' is not allowed (no interactive shell)."
    first = args[0]
    if first == "-m":
        if len(args) < 2:
            return "Error: 'python -m' needs a module name."
        mod = args[1]
        if mod in ("py_compile", "pytest"):
            return None
        if mod == "pip":
            return _validate_pip(args[2:])
        return (f"Error: 'python -m {mod}' is not allowed. Only py_compile, "
                "pytest, and pip are permitted modules.")
    if first.startswith("-"):
        return (f"Error: 'python {first}' is not allowed (no -c / inline code / "
                "stdin). Run a repo .py file, or python -m py_compile|pytest.")
    if not first.endswith(".py"):
        return "Error: python may only run a .py file inside the repo."
    resolved = _resolve_path(first)
    if resolved is None:
        return f"Error: '{first}' is outside the jarvis repo."
    if not resolved.exists():
        return f"Error: file not found: {first}"
    return None


def _validate_git(args: list[str]) -> str | None:
    if not args:
        return "Error: bare 'git' is not allowed."
    sub = args[0]
    if sub in _GIT_SAFE_SUBCMDS:
        return None
    if sub == "checkout":
        if len(args) >= 2 and args[1] == "--":
            return None  # revert form only: git checkout -- <paths>
        return ("Error: 'git checkout' is only allowed as the revert form "
                "'git checkout -- <file>'.")
    return (f"Error: 'git {sub}' is not allowed via run_bash. Permitted: "
            "status, diff, log, show, branch, rev-parse, stash, and "
            "'git checkout -- <file>'. Commits/pushes use the git_commit tool.")


def _validate_bash_command(command: str) -> str | None:
    """Return an error string if `command` is not on the run_bash allowlist,
    else None. Deny-by-default: only explicitly permitted shapes pass."""
    cmd = command.strip()
    if not cmd:
        return "Error: empty command."
    # Layer 1 — no chaining / substitution / redirection / variable expansion.
    for ch in _BASH_METACHARS:
        if ch in cmd:
            shown = {"\n": "\\n", "\r": "\\r"}.get(ch, ch)
            return (f"Error: blocked shell metacharacter '{shown}'. run_bash runs a "
                    "single command — no chaining, piping, redirection, command "
                    "substitution, or variable expansion.")
    # Layer 2 — tokenize and match an allowed command shape.
    try:
        tokens = shlex.split(cmd)
    except ValueError as e:
        return f"Error: could not parse command ({e})."
    if not tokens:
        return "Error: empty command."
    binary = os.path.basename(tokens[0])
    args = tokens[1:]
    if binary in ("python", "python3"):
        return _validate_python(args)
    if binary in ("pip", "pip3"):
        return _validate_pip(args)
    if binary == "git":
        return _validate_git(args)
    if binary == "pytest":
        return None
    if binary in _BASH_SAFE_BINARIES:
        return None
    return (f"Error: command '{binary}' is not on the self-coder allowlist. "
            "Permitted: python3 (py_compile / pytest / a repo .py file), "
            "pip install <package>, read-only git (status/diff/log/show/branch/"
            "rev-parse) plus 'git checkout -- <file>', and inspection tools "
            "(ls/cat/grep/head/tail/wc). For web content use the web_search tool; "
            "use the file tools for writes.")


def _tool_run_bash(command: str) -> str:
    blocked = _validate_bash_command(command)
    if blocked:
        return blocked
    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=str(JARVIS_DIR),
            capture_output=True,
            text=True,
            timeout=60,
        )
        output = result.stdout + result.stderr
        if len(output) > 4000:
            output = output[:4000] + "\n... (truncated)"
        return output or "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: command timed out after 60 seconds"
    except Exception as e:
        return f"Error running command: {e}"


def _tool_list_files(directory: str) -> str:
    p = _resolve_path(directory)
    if p is None:
        return f"Error: path '{directory}' is outside the jarvis directory"
    if not p.exists() or not p.is_dir():
        return f"Error: directory not found: {directory}"
    try:
        files = sorted(p.rglob("*.py"))
        files = [f for f in files if ".venv" not in str(f) and "__pycache__" not in str(f)]
        return "\n".join(str(f.relative_to(JARVIS_DIR)) for f in files)
    except Exception as e:
        return f"Error listing files: {e}"


def _tool_patch_file(path: str, old_str: str, new_str: str) -> str:
    p = _resolve_path(path)
    if p is None:
        return f"Error: path '{path}' is outside the jarvis directory"
    if p.name == ".env":
        return "Error: cannot modify .env"
    blocked = _protected_block(_rel_to_jarvis(p), old_str, new_str)
    if blocked:
        return blocked
    if not p.exists():
        return f"Error: file not found: {path}"
    try:
        content = p.read_text(encoding="utf-8")
    except Exception as e:
        return f"Error reading file: {e}"
    count = content.count(old_str)
    if count == 0:
        return f"Error: old_str not found in {path}"
    if count > 1:
        return f"Error: old_str found {count} times in {path} — must be unique"
    _guard_scan_output(new_str)
    try:
        p.write_text(content.replace(old_str, new_str, 1), encoding="utf-8")
        return f"Patched: {path}"
    except Exception as e:
        return f"Error writing file: {e}"


def _tool_git_commit(message: str, files: list[str] | None = None) -> str:
    """Commit changes in the jarvis repo.

    When `files` is a non-empty list, stage ONLY those paths
    (`git add -- <files>`) so an autonomous commit can never sweep up unrelated
    working-tree edits — the blast-radius bug behind commit 9805532, where a
    single Deepgram fix pulled 7 unrelated files into one commit.

    When `files` is None/empty the caller is explicitly asking to commit the
    whole tree (the human "save your changes" voice command, which routes
    through SelfCoder.git_commit). Only there do we fall back to `git add -A`.
    The self-coder loop never reaches this fallback: it always passes the set
    of files the agent actually touched (see execute_task).
    """
    try:
        if files:
            resolved = []
            for f in files:
                p = _resolve_path(f)
                if p is None:
                    return (f"Error: refusing to stage '{f}' — it resolves outside "
                            "the jarvis directory.")
                resolved.append(str(p))
            add = subprocess.run(
                ["git", "add", "--", *resolved],
                cwd=str(JARVIS_DIR),
                capture_output=True, text=True, timeout=30,
            )
        else:
            add = subprocess.run(
                "git add -A",
                shell=True, cwd=str(JARVIS_DIR),
                capture_output=True, text=True, timeout=30,
            )
        if add.returncode != 0:
            return f"Error: git add failed: {add.stderr}"
        commit = subprocess.run(
            ["git", "commit", "-m", message],
            cwd=str(JARVIS_DIR),
            capture_output=True, text=True, timeout=30,
        )
        if commit.returncode != 0:
            output = commit.stdout + commit.stderr
            if "nothing to commit" in output:
                return "Nothing to commit — working tree clean."
            return f"Error: git commit failed: {commit.stderr}"
        lines = (commit.stdout + commit.stderr).strip().split("\n")
        return "\n".join(lines[:5])
    except Exception as e:
        return f"Error: {e}"


def _mark_cache_breakpoint(messages: list) -> None:
    """Mark the last block of the last message with cache_control so the growing
    conversation prefix (tools + system + prior turns, including file contents
    from tool_results) is cached and reused across the agentic loop.

    This is where prompt caching actually pays off in Jarvis: the self-coder
    runs Opus for up to 20 iterations, re-sending the whole transcript each time.
    Once that transcript crosses Opus's 4096-token cache floor (read_file results
    get there fast), every subsequent iteration reads the prefix at ~0.1x instead
    of re-ingesting it at full price. Below the floor the API ignores the marker
    harmlessly, so there's no downside on small tasks.

    Only one breakpoint is kept (stripped then re-applied each call) — the API
    still reads the longest matching cached prefix written by earlier turns.
    """
    if not messages:
        return
    # Strip any stale markers so we never exceed the 4-breakpoint limit.
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    block.pop("cache_control", None)

    last = messages[-1]
    content = last.get("content")
    if isinstance(content, str):
        last["content"] = [{
            "type": "text", "text": content,
            "cache_control": {"type": "ephemeral"},
        }]
    elif isinstance(content, list) and content and isinstance(content[-1], dict):
        content[-1]["cache_control"] = {"type": "ephemeral"}


def _dispatch_tool(name: str, inputs: dict) -> str:
    if name == "read_file":
        return _tool_read_file(inputs["path"], inputs.get("offset"),
                               inputs.get("limit"))
    if name == "write_file":
        return _tool_write_file(inputs["path"], inputs["content"])
    if name == "patch_file":
        return _tool_patch_file(inputs["path"], inputs["old_str"], inputs["new_str"])
    if name == "run_bash":
        return _tool_run_bash(inputs["command"])
    if name == "list_files":
        return _tool_list_files(inputs["directory"])
    if name == "git_commit":
        return _tool_git_commit(inputs["message"], inputs.get("files"))
    return f"Unknown tool: {name}"


# ── SelfCoder class ──────────────────────────────────────────

class SelfCoder:
    _DAILY_CAP = 5.00   # USD/day across all self-coder calls; pause past this

    # ── Cost-tiered task routing ──────────────────────────────────────────────
    # A code-WRITING task gets Opus + the full autonomous_change() safety flow
    # (branch → test → PR). A read-only INSPECTION task (status check, "what does
    # X do", log review, reporting) gets the cheap model and answers directly —
    # no branch/PR/commit. The bias is deliberately toward "build": a real
    # code-writing task misrouted onto the cheap no-safety path is the ONLY
    # dangerous direction, so ANY build signal wins and ambiguity defaults build.
    #
    # Build verbs are matched on WORD BOUNDARIES (not substrings) so a function
    # name like `autonomous_change` doesn't trip "change", and content words like
    # "error"/"logs" stay pure inspection signals. Ambiguous content words
    # (error/bug/broken/commit) are intentionally NOT build signals — "show me
    # the errors" is a query; an actual fix request carries a real verb ("fix").
    _BUILD_WORDS = (
        "add", "adds", "fix", "fixes", "build", "implement", "create", "creates",
        "write", "writes", "refactor", "rename", "delete", "remove", "modify",
        "patch", "wire", "integrate", "replace", "rewrite", "scaffold",
        "introduce", "edit", "append", "insert", "change", "changes", "update",
        "updates", "setup",
    )
    _BUILD_RE = re.compile(r"\b(" + "|".join(_BUILD_WORDS) + r")\b")
    _BUILD_PHRASES = ("support for", "set up", "make it", "make the", "hook up")
    _INSPECT_SIGNALS = (
        "check", "status", "what does", "what is", "what's", "what are",
        "what was", "what were", "when did", "when was",
        "show me", "show ", "list ", "report", "read ", "review", "look at",
        "explain", "describe", "summarize", "summary", "tell me", "how does",
        "how do", "why does", "find ", "search ", "inspect", "count",
        "which ", "where is", "where are", "is there", "do you have",
        "git log", "git status", "git diff", "logs",
    )

    def __init__(self):
        self.model = MODEL_COMPLEX  # "claude-opus-4-8" — code-writing default
        self.jarvis_dir = JARVIS_DIR
        self._ensure_reflection_table()
        self._ensure_spend_table()
        self._ensure_auto_fix_table()

    # ── Daily spend tracking (self_coder_spend table) ────────────

    def _ensure_spend_table(self):
        try:
            from memory.memory import get_connection
            conn = get_connection()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS self_coder_spend (
                    date  TEXT PRIMARY KEY,
                    spent REAL NOT NULL DEFAULT 0.0
                )
            """)
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[SelfCoder] spend table init failed: {e}")

    def _today_key(self) -> str:
        from datetime import date
        return date.today().isoformat()

    def _today_spend(self) -> float:
        try:
            from memory.memory import get_connection
            conn = get_connection()
            row = conn.execute(
                "SELECT spent FROM self_coder_spend WHERE date = ?",
                (self._today_key(),),
            ).fetchone()
            conn.close()
            return float(row["spent"]) if row else 0.0
        except Exception:
            return 0.0

    def _record_spend(self, amount: float) -> float:
        if not amount or amount <= 0:
            return self._today_spend()
        try:
            from memory.memory import get_connection
            conn = get_connection()
            conn.execute("""
                INSERT INTO self_coder_spend (date, spent) VALUES (?, ?)
                ON CONFLICT(date) DO UPDATE SET spent = spent + excluded.spent
            """, (self._today_key(), amount))
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[SelfCoder] record_spend failed: {e}")
        return self._today_spend()

    def reset_daily_spend(self) -> str:
        try:
            from memory.memory import get_connection
            conn = get_connection()
            conn.execute("DELETE FROM self_coder_spend WHERE date = ?", (self._today_key(),))
            conn.commit()
            conn.close()
            return "Self-coding budget reset for today."
        except Exception as e:
            return f"Could not reset budget: {e}"

    def _ensure_reflection_table(self):
        try:
            from memory.memory import get_connection
            conn = get_connection()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS coding_reflections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT DEFAULT (datetime('now')),
                    task_description TEXT NOT NULL,
                    files_changed TEXT,
                    outcome TEXT NOT NULL,
                    new_capability TEXT
                )
            """)
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[SelfCoder] reflection table init failed: {e}")

    def _get_files_changed(self) -> str:
        try:
            r = subprocess.run(
                "git diff --name-only HEAD~1 HEAD 2>/dev/null",
                shell=True, cwd=str(JARVIS_DIR),
                capture_output=True, text=True, timeout=10,
            )
            files = r.stdout.strip()
            if not files:
                r = subprocess.run(
                    "git diff --name-only HEAD",
                    shell=True, cwd=str(JARVIS_DIR),
                    capture_output=True, text=True, timeout=10,
                )
                files = r.stdout.strip()
            return files or "none"
        except Exception:
            return "unknown"

    def _write_reflection(self, task: str, result: str, outcome: str):
        try:
            files = self._get_files_changed()
            sentences = re.split(r'(?<=[.!?])\s+', result.strip())
            capability = sentences[0][:120] if sentences else task[:80]
            from memory.memory import get_connection
            conn = get_connection()
            conn.execute("""
                INSERT INTO coding_reflections (task_description, files_changed, outcome, new_capability)
                VALUES (?, ?, ?, ?)
            """, (task[:200], files, outcome, capability))
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[SelfCoder] write_reflection failed: {e}")

    def get_recent_reflections(self, n: int = 5) -> str:
        try:
            self._ensure_reflection_table()
            from memory.memory import get_connection
            conn = get_connection()
            rows = conn.execute("""
                SELECT timestamp, task_description, files_changed, outcome, new_capability
                FROM coding_reflections ORDER BY timestamp DESC LIMIT ?
            """, (n,)).fetchall()
            conn.close()
            if not rows:
                return "No coding reflections yet."
            lines = [f"Last {len(rows)} build(s):"]
            for r in rows:
                dt = (r["timestamp"] or "")[:16]
                lines.append(f"[{dt}] {r['outcome'].upper()}: {r['task_description'][:60]}")
                if r["files_changed"] and r["files_changed"] != "none":
                    lines.append(f"  Files: {r['files_changed']}")
                if r["new_capability"]:
                    lines.append(f"  Result: {r['new_capability']}")
            return "\n".join(lines)
        except Exception as e:
            return f"Could not retrieve reflections: {e}"

    # Words too generic to signal task relevance (would match everything).
    _RECALL_STOPWORDS = frozenset({
        "the", "and", "for", "add", "fix", "make", "with", "that", "this",
        "into", "from", "your", "you", "can", "read", "have", "does", "what",
        "when", "then", "them", "was", "not", "but", "get", "set", "run",
        "code", "file", "files", "jarvis", "please", "should", "would", "want",
    })

    @classmethod
    def _recall_keywords(cls, text: str) -> set[str]:
        """Lowercased content words (len>3, non-stopword) used for the crude
        overlap-based relevance score. Deliberately simple — this is a prompt
        nudge, not retrieval; false negatives just mean 'inject nothing', which
        is the safe/bounded default."""
        words = re.findall(r"[a-z_][a-z0-9_]{3,}", (text or "").lower())
        return {w for w in words if w not in cls._RECALL_STOPWORDS}

    def _recall_failed_attempts(self, task: str, limit: int = 10,
                                max_inject: int = 3) -> str:
        """Cold-start guard: surface prior self-coder attempts that did NOT
        cleanly succeed and are RELEVANT to `task`, so the model doesn't repeat
        known dead-ends. Returns a block to prepend to the initial turn, or ""
        when nothing relevant (bounded — an unrelated task pulls in nothing).

        Relevance: keyword overlap between `task` and each candidate's
        task/files. We query outcome IN ('failed','partial') — NOT just 'failed'
        — because the real table has zero 'failed' rows; 'partial' (hit
        iteration/budget limit) is the actual "did not fully succeed" signal.
        `limit` bounds the candidate pool pulled from SQL; `max_inject` bounds
        how many make it into the prompt. Any error returns "" — recall must
        never break the coding loop.
        """
        try:
            task_kw = self._recall_keywords(task)
            if not task_kw:
                return ""
            self._ensure_reflection_table()
            from memory.memory import get_connection
            conn = get_connection()
            # Candidate pool: recent not-clean-success attempts. Pull a few extra
            # (limit floored at 20) so relevance filtering has something to rank.
            rows = conn.execute("""
                SELECT timestamp, task_description, files_changed, outcome, new_capability
                FROM coding_reflections
                WHERE outcome IN ('failed', 'partial')
                ORDER BY timestamp DESC LIMIT ?
            """, (max(limit, 20),)).fetchall()
            conn.close()

            scored = []
            for r in rows:
                cand_kw = self._recall_keywords(
                    f"{r['task_description']} {r['files_changed'] or ''}")
                overlap = task_kw & cand_kw
                if len(overlap) >= 2:  # need >1 shared content word to count as related
                    scored.append((len(overlap), r["timestamp"] or "", r))
            if not scored:
                return ""
            # Best overlap first, then most recent.
            scored.sort(key=lambda s: (s[0], s[1]), reverse=True)

            lines = ["⚠️ Past self-coder attempts on related work that did NOT "
                     "fully succeed — do not repeat these dead-ends:"]
            for _, _, r in scored[:max_inject]:
                dt = (r["timestamp"] or "")[:10]
                reason = " ".join((r["new_capability"] or "").split())[:80]
                files = ", ".join((r["files_changed"] or "").split())[:80]
                # Collapse embedded newlines/whitespace so each attempt is one line.
                desc = " ".join((r["task_description"] or "").split())[:90]
                bullet = f"\n- [{r['outcome'].upper()} {dt}] {desc}"
                if reason:
                    bullet += f" → {reason}"
                if files and files != "none":
                    bullet += f" (files: {files})"
                lines.append(bullet)
            return "".join(lines)
        except Exception as e:
            print(f"[SelfCoder] recall_failed_attempts failed: {e}")
            return ""

    def _recall_prior_wins(self, task: str, limit: int = 20,
                           max_inject: int = 3) -> str:
        """Cold-start REUSE (companion to _recall_failed_attempts): surface prior
        self-coder builds that SUCCEEDED and are relevant to `task`, plus a
        compact tail of recent auto_fixes, so the model reuses what already
        worked instead of re-discovering it every run. Returns a block to
        prepend to the initial turn, or "" when nothing relevant/present.

        Successful reflections are keyword-relevance-filtered exactly like
        _recall_failed_attempts (shared _recall_keywords), so an unrelated task
        pulls in nothing (bounded prompt). auto_fixes are a different domain
        (voice phrase→action_type self-healing), so they're surfaced by RECENCY,
        not keyword overlap, and only when the table is non-empty. Any error
        returns "" — recall must never break the coding loop.
        """
        try:
            sections: list[str] = []

            # ── Relevant successful builds (positive priors) ──────────────
            task_kw = self._recall_keywords(task)
            if task_kw:
                self._ensure_reflection_table()
                from memory.memory import get_connection
                conn = get_connection()
                rows = conn.execute("""
                    SELECT timestamp, task_description, files_changed, new_capability
                    FROM coding_reflections
                    WHERE outcome = 'passed'
                    ORDER BY timestamp DESC LIMIT ?
                """, (max(limit, 20),)).fetchall()
                conn.close()
                scored = []
                for r in rows:
                    cand_kw = self._recall_keywords(
                        f"{r['task_description']} {r['files_changed'] or ''}")
                    overlap = task_kw & cand_kw
                    if len(overlap) >= 2:  # >1 shared content word to count as related
                        scored.append((len(overlap), r["timestamp"] or "", r))
                if scored:
                    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
                    win_lines = ["✅ Past self-coder builds on related work that "
                                 "SUCCEEDED — reuse these patterns/files where they fit:"]
                    for _, _, r in scored[:max_inject]:
                        dt = (r["timestamp"] or "")[:10]
                        desc = " ".join((r["task_description"] or "").split())[:90]
                        cap = " ".join((r["new_capability"] or "").split())[:80]
                        files = ", ".join((r["files_changed"] or "").split())[:80]
                        bullet = f"\n- [PASSED {dt}] {desc}"
                        if cap:
                            bullet += f" → {cap}"
                        if files and files != "none":
                            bullet += f" (files: {files})"
                        win_lines.append(bullet)
                    sections.append("".join(win_lines))

            # ── Recent auto_fixes (recency, different domain) ─────────────
            self._ensure_auto_fix_table()
            from memory.memory import get_connection
            conn = get_connection()
            af = conn.execute("""
                SELECT timestamp, original_phrase, action_type_guessed, outcome
                FROM auto_fixes ORDER BY timestamp DESC LIMIT ?
            """, (max_inject,)).fetchall()
            conn.close()
            if af:
                af_lines = ["🔧 Recent autonomous routing self-fixes (for context):"]
                for r in af:
                    dt = (r["timestamp"] or "")[:10]
                    where = f" → {r['action_type_guessed']}" if r["action_type_guessed"] else ""
                    phrase = " ".join((r["original_phrase"] or "").split())[:60]
                    af_lines.append(f"\n- [{r['outcome'].upper()} {dt}] '{phrase}'{where}")
                sections.append("".join(af_lines))

            return "\n\n".join(sections)
        except Exception as e:
            print(f"[SelfCoder] recall_prior_wins failed: {e}")
            return ""

    # ── Auto-fix learning log (auto_fixes table) ────────────────

    def _ensure_auto_fix_table(self):
        try:
            from memory.memory import get_connection
            conn = get_connection()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS auto_fixes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT DEFAULT (datetime('now')),
                    original_phrase TEXT NOT NULL,
                    action_type_guessed TEXT,
                    patch_applied TEXT,
                    outcome TEXT NOT NULL,
                    restart_triggered INTEGER DEFAULT 0
                )
            """)
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[SelfCoder] auto_fixes table init failed: {e}")

    def log_auto_fix(self, phrase: str, action_type: str | None,
                     patch_applied: str, outcome: str,
                     restart_triggered: bool = False):
        """Record one autonomous routing fix attempt (success or failure)."""
        try:
            self._ensure_auto_fix_table()
            from memory.memory import get_connection
            conn = get_connection()
            conn.execute("""
                INSERT INTO auto_fixes
                    (original_phrase, action_type_guessed, patch_applied,
                     outcome, restart_triggered)
                VALUES (?, ?, ?, ?, ?)
            """, (phrase[:200], (action_type or "")[:60], (patch_applied or "")[:1000],
                  outcome, 1 if restart_triggered else 0))
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[SelfCoder] log_auto_fix failed: {e}")

    def get_recent_auto_fixes(self, n: int = 5) -> str:
        """Human-readable summary of the last n autonomous fixes (for voice)."""
        try:
            self._ensure_auto_fix_table()
            from memory.memory import get_connection
            conn = get_connection()
            rows = conn.execute("""
                SELECT timestamp, original_phrase, action_type_guessed,
                       outcome, restart_triggered
                FROM auto_fixes ORDER BY timestamp DESC LIMIT ?
            """, (n,)).fetchall()
            conn.close()
            if not rows:
                return "I haven't had to auto-fix any phrases yet."
            lines = [f"Last {len(rows)} phrase{'s' if len(rows) != 1 else ''} I taught myself:"]
            for r in rows:
                ok = "✓" if r["outcome"] == "fixed" else "✗"
                where = f" → {r['action_type_guessed']}" if r["action_type_guessed"] else ""
                lines.append(f"{ok} '{r['original_phrase']}'{where} ({r['outcome']})")
            return "\n".join(lines)
        except Exception as e:
            return f"Could not retrieve auto-fixes: {e}"

    def _py_compile(self, rel_path: str) -> tuple[bool, str]:
        """Syntax-check a project file with py_compile. Returns (ok, error_text)."""
        try:
            r = subprocess.run(
                ["python3", "-m", "py_compile", rel_path],
                cwd=str(JARVIS_DIR), capture_output=True, text=True, timeout=30,
            )
            return (r.returncode == 0, (r.stderr or r.stdout).strip())
        except Exception as e:
            return (False, str(e))

    @staticmethod
    def _parse_action_type(text: str) -> str | None:
        """Pull the action_type out of a 'FIXED: added to <action_type>' line."""
        if not text:
            return None
        m = _re.search(r"added to\s+\[?([a-z_]+)\]?", text, _re.IGNORECASE)
        return m.group(1).lower() if m else None

    def execute_task(self, task: str, context: str = "",
                     progress_callback=None, max_tokens: int = 4096,
                     auto_commit: bool = True,
                     max_cost_usd: float = 0.75,
                     read_only: bool = False,
                     model: str | None = None,
                     max_iterations: int = 20,
                     task_budget_tokens: int | None = None,
                     _log_reflection: bool = True,
                     _transport=None) -> str:
        """Execute a coding task autonomously via the Claude Agent SDK.

        The agentic loop runs through claude_agent_sdk.query() with a locked-down,
        exclusive tool surface (agents.sdk_bridge.build_sdk_options): read-only
        built-ins (Read/Grep/Glob) plus the in-process MCP shims for the
        allowlisted shell (run_bash) and — when NOT read_only — the hardened
        file-write tools (write_file/patch_file). read_only=True omits the write
        server entirely, so an inspection run cannot modify a file (the capability
        is structurally absent, not merely refused by a runtime check).

        `model` overrides self.model for this run (the read-only inspect path
        passes MODEL_SIMPLE/sonnet — far cheaper than Opus for status checks and
        "what does X do" queries). `max_iterations` caps the loop (SDK max_turns).
        `_transport` is a test seam (a fake claude_agent_sdk Transport) so the loop
        can be driven deterministically without spawning the real CLI; production
        always leaves it None.

        This method never commits: autonomous_change() owns the branch/test/commit
        flow around it (auto_commit is retained for signature compatibility).
        """
        _model = model or self.model
        start = time.time()
        total_input_tokens = 0
        total_output_tokens = 0
        total_cache_read = 0
        total_cache_write = 0

        # Daily spend guard — if today's self-coder spend already crossed the cap,
        # halt before spending anything more and tell Leon. He can clear it with
        # reset_daily_spend() (or it resets at midnight).
        _spent_today = self._today_spend()
        if _spent_today >= self._DAILY_CAP:
            return (
                f"⚠️ Paused — self-coding has spent ${_spent_today:.2f} today, over "
                f"the ${self._DAILY_CAP:.2f} daily cap. I'll hold off until tomorrow "
                f"unless you tell me to clear the budget."
            )

        def _time_str() -> str:
            elapsed = round(time.time() - start)
            mins, secs = divmod(elapsed, 60)
            return f"{mins}m {secs}s" if mins else f"{secs}s"

        # Per-model pricing so the budget/cap math is accurate on BOTH tiers.
        # Same math as the pre-SDK loop, factored into the shared _price_tokens.
        def _estimated_cost() -> float:
            return _price_tokens(_model, total_input_tokens, total_output_tokens,
                                 total_cache_read, total_cache_write)

        def _cost_suffix() -> str:
            _cost = _estimated_cost()
            cost_str = f"${_cost:.4f}"
            # Roll this task's cost into today's running total (one call per task).
            _day_total = self._record_spend(_cost)
            # Observability only: attach this LLM work (tokens/cost/latency/model)
            # to the active route trace, if one is open. No-op when tracing is off
            # or when execute_task runs outside route_task. This closure is the one
            # terminal chokepoint hit exactly once per task, so exactly one
            # generation is logged per route.
            langfuse_tracing.record_generation(
                model=_model,
                input_tokens=total_input_tokens,
                output_tokens=total_output_tokens,
                cache_read=total_cache_read,
                cache_write=total_cache_write,
                cost_usd=_cost,
                latency_s=time.time() - start,
            )
            print(f"[SelfCoder] Task cost: {total_input_tokens:,} input + "
                  f"{total_output_tokens:,} output tokens = {cost_str} "
                  f"(today: ${_day_total:.2f}/${self._DAILY_CAP:.2f})")
            return (
                f"\n\n💰 Cost: ~{cost_str} "
                f"({total_input_tokens:,} in + {total_output_tokens:,} out tokens)"
            )

        # Estimate time based on task length
        task_words = len(task.split())
        if task_words < 50:
            estimate = "30-60 seconds"
        elif task_words < 150:
            estimate = "1-2 minutes"
        else:
            estimate = "2-4 minutes"

        if progress_callback:
            progress_callback(f"⚙️ Starting task — estimated time: {estimate}")

        user_content = task if not context else f"{task}\n\nContext:\n{context}"
        # Cold-start guard: prepend relevant prior attempts that did NOT cleanly
        # succeed so the model doesn't repeat known dead-ends. Build path only —
        # inspect is read-only/cheap and past BUILD failures aren't relevant to a
        # "what does X do" query, and would waste its lean token budget. Fully
        # guarded (returns "" on any error), so it can never break the loop.
        if not read_only:
            _recall = self._recall_failed_attempts(task)
            if _recall:
                user_content = f"{_recall}\n\n{user_content}"
            # Companion reuse loop: relevant PRIOR SUCCESSES + recent auto_fixes,
            # so the agent isn't cold-starting from scratch. Same build-only,
            # fully-guarded contract as the failed-attempts recall above.
            _wins = self._recall_prior_wins(task)
            if _wins:
                user_content = f"{_wins}\n\n{user_content}"

        # Task budget (item 9): a running token-budget the model SEES each turn so
        # it self-moderates scope before the USD/iteration backstops fire. Floor
        # of 20k is enforced inside BudgetTracker. Advisory only — it never breaks
        # the loop; max_cost_usd / max_iterations remain the hard caps.
        budget_tracker = task_budget.BudgetTracker(task_budget_tokens)

        # Drive the agentic loop through the SDK. The SDK owns tool dispatch (the
        # in-process MCP shims run our existing hardened functions verbatim) and
        # context management; we stream messages only for progress + accounting.
        try:
            outcome = asyncio.run(self._run_agentic_task(
                prompt=user_content, model=_model, max_tokens=max_tokens,
                max_turns=max_iterations, read_only=read_only,
                max_cost_usd=max_cost_usd, progress_callback=progress_callback,
                transport=_transport, budget_tracker=budget_tracker,
            ))
        except Exception as e:
            # A loop/transport failure must not crash the caller. autonomous_change
            # wraps execute_task in its abort/revert flow; other callers surface
            # the text. Record what we can and return the same-shaped string.
            final = f"Self-coder loop error: {e}"
            _result = (
                f"{final}\n\n"
                f"⏱ Completed in {_time_str()} (estimated {estimate})."
                f"{_cost_suffix()}"
            )
            if _log_reflection:
                self._write_reflection(task, final, "partial")
            return _result

        # Surface the SDK's usage into the same local names the cost closures read.
        total_input_tokens = outcome["input_tokens"]
        total_output_tokens = outcome["output_tokens"]
        total_cache_read = outcome["cache_read"]
        total_cache_write = outcome["cache_write"]
        final = outcome["final_text"]
        status = ("partial" if (outcome["over_budget"] or outcome["is_error"])
                  else "passed")

        _result = (
            f"{final}\n\n"
            f"⏱ Completed in {_time_str()} (estimated {estimate})."
            f"{_cost_suffix()}"
        )
        if _log_reflection:
            self._write_reflection(task, final, status)
        return _result

    async def _run_agentic_task(self, prompt: str, model: str, max_tokens: int,
                                max_turns: int, read_only: bool,
                                max_cost_usd: float, progress_callback=None,
                                transport=None, budget_tracker=None) -> dict:
        """Run ONE self-coder task through claude_agent_sdk.query() and return an
        accounting/result summary. Deliberately pure of the caller's bookkeeping
        (spend recording, Langfuse, reflection) — execute_task owns that around it.

        Streamed AssistantMessage usage feeds the mid-loop budget gate (breaking
        the async-for closes the generator and terminates the CLI); the SDK's
        terminal ResultMessage.usage is the authoritative final total. `transport`
        is the test seam — a fake claude_agent_sdk Transport lets the loop be
        driven deterministically without spawning the real CLI (production=None).
        """
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            TextBlock,
            ToolUseBlock,
            query,
        )
        from agents import sdk_bridge

        options = sdk_bridge.build_sdk_options(
            read_only=read_only,
            budget_tracker=budget_tracker,
            model=model,
            max_turns=max_turns,
            system_prompt=SELF_CODER_SYSTEM,
            cwd=str(JARVIS_DIR),
            # The tool surface is already structurally locked to the 6 safe tools,
            # so auto-approving them (no TTY prompt in the subprocess) is safe.
            permission_mode="bypassPermissions",
        )

        # Streamed running totals (budget gate) vs. authoritative final totals.
        s_in = s_out = s_cr = s_cw = 0
        f_in = f_out = f_cr = f_cw = 0
        have_result = False
        is_error = False
        over_budget = False
        result_text = ""
        last_assistant_text = ""
        step = 0

        agen = query(prompt=prompt, options=options, transport=transport)
        try:
            async for msg in agen:
                if isinstance(msg, AssistantMessage):
                    d_in, d_out, d_cr, d_cw = _usage_tokens(msg.usage)
                    s_in += d_in
                    s_out += d_out
                    s_cr += d_cr
                    s_cw += d_cw
                    # Feed the task-budget countdown the model sees next turn.
                    # Unit = every NEW token, counted once: fresh input + output +
                    # cache-WRITE (first-time file reads / new context land here).
                    # cache-READ is excluded — it's the stable prefix re-scanned
                    # each turn (cheap 0.1x and would double-count every iteration).
                    if budget_tracker is not None:
                        budget_tracker.update(s_in + s_out + s_cw)
                    texts = []
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            if block.text and block.text.strip():
                                texts.append(block.text)
                        elif isinstance(block, ToolUseBlock):
                            step += 1
                            short, summary = _progress_summary(block.name,
                                                               block.input)
                            print(f"[SelfCoder] {short}"
                                  f"({list((block.input or {}).keys())})")
                            if progress_callback:
                                progress_callback(f"Step {step}: {short} — {summary}")
                    if texts:
                        last_assistant_text = "\n\n".join(texts)
                    # Budget gate on the running estimate — break rather than let
                    # spend run past the cap (closing the generator kills the CLI).
                    running = _price_tokens(model, s_in, s_out, s_cr, s_cw)
                    if running > max_cost_usd:
                        over_budget = True
                        print(f"[SelfCoder] Budget exceeded: "
                              f"${running:.4f} > ${max_cost_usd}")
                        if progress_callback:
                            progress_callback(
                                f"⚠️ Budget limit ${max_cost_usd} reached. Stopping.")
                        break
                elif isinstance(msg, ResultMessage):
                    have_result = True
                    is_error = bool(msg.is_error)
                    f_in, f_out, f_cr, f_cw = _usage_tokens(msg.usage)
                    if msg.result:
                        result_text = msg.result
                    break
        finally:
            await agen.aclose()

        # Authoritative final usage from the ResultMessage; fall back to the
        # streamed totals when we broke before a result (budget/transport error).
        if have_result and any((f_in, f_out, f_cr, f_cw)):
            t_in, t_out, t_cr, t_cw = f_in, f_out, f_cr, f_cw
        else:
            t_in, t_out, t_cr, t_cw = s_in, s_out, s_cr, s_cw

        final_text = result_text or last_assistant_text
        if not final_text:
            final_text = ("Task hit the iteration/budget limit. Partial work may "
                          "have been done." if over_budget else "Task completed.")

        return {
            "input_tokens": t_in,
            "output_tokens": t_out,
            "cache_read": t_cr,
            "cache_write": t_cw,
            "final_text": final_text,
            "over_budget": over_budget,
            "is_error": is_error,
        }

    # ── Cost-tiered routing: classify → cheap inspect vs. full build ─────────
    def _classify_task(self, task: str) -> str:
        """Return 'build' (code-writing) or 'inspect' (read-only query).

        ANY build signal → 'build'. 'inspect' only when there is a read-only
        signal AND no build signal. No signal at all → 'build' (safe default).
        False positives (a cheap task sent to the expensive build path) are
        acceptable; a build task on the cheap no-safety path is not, so the
        classifier is intentionally conservative."""
        t = task.lower()
        if self._BUILD_RE.search(t) or any(p in t for p in self._BUILD_PHRASES):
            return "build"
        if any(s in t for s in self._INSPECT_SIGNALS):
            return "inspect"
        return "build"

    def inspect_task(self, task: str, context: str = "",
                     progress_callback=None) -> str:
        """Read-only/inspection path: cheap model (sonnet), NO branch/PR/commit,
        low iteration cap. The model answers with read/list/bash tool calls only
        — write/patch/git_commit are blocked by read_only=True, so this path can
        never change code. Used for status checks, "what does X do", log review."""
        if progress_callback:
            progress_callback("🔍 Lightweight query — read-only, cheap model, no build flow.")
        print(f"[SelfCoder] ROUTING → inspect (cheap, read-only): {task[:70]!r}")
        # Nudge lazy reading: grep/list before fully ingesting large files.
        lazy = (
            "This is a READ-ONLY inspection task — you have only Read, Grep, and "
            "Glob (no write tools and no shell in this mode). Use Grep to find the "
            "relevant lines and Read (with offset/limit) to view just that range; "
            "only Read a large file in full if you genuinely need its whole "
            "contents. Answer concisely when you have the answer.\n\n"
        )
        answer = self.execute_task(
            lazy + task, context=context, progress_callback=progress_callback,
            read_only=True, auto_commit=False,
            model=MODEL_SIMPLE, max_iterations=6, _log_reflection=False,
        )
        return f"🔍 Lightweight query (read-only, {MODEL_SIMPLE}):\n\n{answer}"

    def route_task(self, task: str, context: str = "",
                   progress_callback=None) -> str:
        """Single entry for an arbitrary self-coder task: classify, then dispatch
        to the cheap read-only path or the full Opus build-and-PR safety flow.
        The routing decision is logged + surfaced so misclassification is visible
        without digging through cost logs."""
        kind = self._classify_task(task)
        # Observability only: log this routing decision + its real outcome to
        # Langfuse. Adds no routing logic and is a no-op when the kill-switch is
        # off. The generation (tokens/cost/latency) is attached from inside
        # execute_task; the build outcome (test gate) from autonomous_change.
        _tier = MODEL_SIMPLE if kind == "inspect" else MODEL_COMPLEX
        _route = langfuse_tracing.start_route(task, kind, _tier)
        _out = None
        try:
            if kind == "inspect":
                _out = self.inspect_task(task, context=context,
                                         progress_callback=progress_callback)
                # Read-only path has no test/gate to verify against — it
                # "succeeds" by returning an answer, so mark completion, not
                # verification.
                langfuse_tracing.record_outcome(name="completed", success=True)
                return _out
            if progress_callback:
                progress_callback("🛠 Full build task — Opus + branch/test/PR safety flow.")
            print(f"[SelfCoder] ROUTING → build (Opus, safe harness): {task[:70]!r}")
            _out = self.autonomous_change(task, context=context,
                                          progress_callback=progress_callback)
            return _out
        finally:
            langfuse_tracing.end_route(_route, output=_out)

    def test_fix(self, task: str, progress_callback=None) -> str:
        """
        Run a fix locally, test it, then ask Leon before committing.
        """
        if progress_callback:
            progress_callback("Running fix locally without committing...")

        # Apply the fix without committing
        result = self.execute_task(
            task,
            progress_callback=progress_callback,
            auto_commit=False,
            _log_reflection=False,
        )

        # Run syntax check on all modified Python files
        if progress_callback:
            progress_callback("Testing changes...")

        test_result = self._run_local_tests()

        if "PASSED" in test_result:
            if progress_callback:
                progress_callback(
                    f"✅ Tests passed. Say 'Jarvis commit your changes' "
                    f"to push to GitHub, or 'Jarvis revert changes' to undo."
                )
            combined = f"{result}\n\n{test_result}\n\nReady to commit — say 'Jarvis commit your changes' to save."
            self._write_reflection(task, combined, "passed")
            return combined
        else:
            if progress_callback:
                progress_callback(
                    f"⚠️ Tests failed. Reverting changes automatically."
                )
            self._revert_changes()
            combined = f"{result}\n\n{test_result}\n\n⚠️ Tests failed — changes reverted automatically."
            self._write_reflection(task, combined, "failed")
            return combined

    def _run_local_tests(self) -> str:
        """
        Run sanity checks on the codebase without starting the server.

        Three gates, in escalating strength:
          1. Syntax  — py_compile the hot files (catches broken edits).
          2. Import  — `import web.server` (catches import-time breakage).
          3. Behavior — pytest the pending-gate suite (catches a change that
             compiles and imports but silently breaks the confirm/cancel/TTL
             gate). This is the gate that makes a green autonomous_change() PR
             mean "still functional", not just "still parses".
        """
        import subprocess
        # Each command runs with cwd=JARVIS_DIR (below), so they stay
        # repo-relative rather than baking in a checkout location.
        checks = [
            # Syntax check the hot files.
            ("Syntax check",
             "python3 -m py_compile web/server.py "
             "voice/voice_assistant.py voice/always_listener.py "
             "agents/self_coder.py tools/imessage.py",
             30),
            # Import check.
            ("Import check",
             "python3 -c 'import web.server; print(\"OK\")'",
             60),
            # Behavioral check — real confirm/cancel/TTL gate tests.
            ("Behavioral tests (pending gate)",
             "python3 -m pytest tests/test_pending_gate.py -q",
             120),
        ]
        results = []
        all_passed = True
        for name, cmd, timeout in checks:
            try:
                result = subprocess.run(
                    cmd, shell=True, cwd=str(JARVIS_DIR), capture_output=True,
                    text=True, timeout=timeout
                )
            except subprocess.TimeoutExpired:
                results.append(f"❌ {name}: FAILED (timed out after {timeout}s)")
                all_passed = False
                continue
            if result.returncode == 0:
                results.append(f"✅ {name}: PASSED")
            else:
                # pytest puts the useful failure summary on stdout, not stderr.
                detail = (result.stderr or "").strip() or (result.stdout or "").strip()
                results.append(f"❌ {name}: FAILED\n{detail[-400:]}")
                all_passed = False

        summary = "PASSED" if all_passed else "FAILED"
        return f"Test results ({summary}):\n" + "\n".join(results)

    def _revert_changes(self) -> str:
        """
        Revert all uncommitted changes using git checkout.
        """
        import subprocess
        result = subprocess.run(
            "git checkout -- .",
            shell=True, cwd=str(JARVIS_DIR),
            capture_output=True, text=True, timeout=15
        )
        if result.returncode == 0:
            return "Changes reverted."
        return f"Revert failed: {result.stderr.strip()}"

    # ── Hardened autonomous change: branch → write → test → commit → push ──
    def _git(self, *args, timeout: int = 30) -> subprocess.CompletedProcess:
        """Run a git command inside the jarvis repo."""
        return subprocess.run(
            ["git", "-C", str(self.jarvis_dir), *args],
            capture_output=True, text=True, timeout=timeout,
        )

    def autonomous_change(self, task: str, context: str = "",
                          progress_callback=None, open_pr: bool = True,
                          max_cost_usd: float = 0.75) -> str:
        """Make a code change the SAFE way, so self-coding can run hands-off:

          1. require a clean working tree (never sweep up unrelated edits)
          2. cut a fresh branch off the current one
          3. let execute_task write the change (NO auto-commit)
          4. run the test suite — proceed ONLY if it's green
          5. commit on the branch, push it, and surface a PR/compare link
          6. on ANY failure, hard-reset and delete the branch (main stays pristine)

        Never commits to the base branch directly; a human merges the PR. The
        post-merge safety net (poll /health, auto-revert if the deploy is broken)
        lives in the separate _deploy_and_verify() helper, run AFTER the merge —
        it is not bolted on here, where there's no deploy/restart to verify yet.
        """
        def _p(msg: str):
            if progress_callback:
                progress_callback(msg)

        # 1. Clean tree precondition.
        from datetime import datetime
        status = self._git("status", "--porcelain")
        if status.stdout.strip():
            return ("⚠️ Working tree isn't clean — I won't auto-change code on top of "
                    "uncommitted edits. Commit or stash them first, then ask me again.")

        base = self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
        branch = f"jarvis/auto-{datetime.now().strftime('%Y%m%d-%H%M%S')}"

        # 2. Branch.
        cut = self._git("checkout", "-b", branch)
        if cut.returncode != 0:
            return f"Couldn't create branch {branch}: {cut.stderr.strip()}"
        _p(f"🌿 Branch {branch} off {base}")

        def _abort(reason: str) -> str:
            # Hard reset any partial edits, return to base, delete the branch.
            self._git("checkout", "--", ".")
            self._git("checkout", base)
            self._git("branch", "-D", branch)
            self._write_reflection(task, reason, "failed")
            return f"❌ Reverted — {reason} Main is untouched."

        # 3. Write the change (model edits files; we control the commit).
        _p("⚙️ Writing the change…")
        try:
            result = self.execute_task(
                task, context=context, progress_callback=progress_callback,
                auto_commit=False, max_cost_usd=max_cost_usd, _log_reflection=False,
            )
        except Exception as e:
            return _abort(f"the change attempt errored: {e}.")

        # Did anything actually change?
        if not self._git("status", "--porcelain").stdout.strip():
            self._git("checkout", base)
            self._git("branch", "-D", branch)
            return f"No file changes were needed.\n\n{result}"

        # 4. Test gate — the part that was missing before.
        _p("🧪 Running tests…")
        tests = self._run_local_tests()
        # Observability only: link the REAL verification result (the local-test
        # gate, not model confidence) to the active route trace. No-op when
        # tracing is off or when autonomous_change runs outside route_task.
        _tests_passed = "PASSED" in tests
        langfuse_tracing.record_outcome(
            name="local_tests", success=_tests_passed, detail=tests)
        if not _tests_passed:
            return _abort(f"tests failed:\n{tests}")

        # 5. Commit + push.
        msg = f"jarvis(auto): {task[:60]}"
        self._git("add", "-A")
        commit = self._git("commit", "-m", msg,
                           "-m", "Autonomous change by Jarvis self-coder (tests green).",
                           "-m", "Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>")
        if commit.returncode != 0:
            return _abort(f"commit failed: {commit.stderr.strip()}")

        push = self._git("push", "-u", "origin", branch, timeout=120)
        pushed = push.returncode == 0
        link = self._pr_link(branch, base, task) if (pushed and open_pr) else ""

        _p("✅ Tests green, committed.")
        self._write_reflection(task, f"{msg} on {branch}", "passed")

        if not pushed:
            return (f"✅ Change made and committed on `{branch}` (tests green), but the push "
                    f"failed: {push.stderr.strip()}\nYou can push it manually.\n\n{result}")
        return (f"✅ Done — committed on `{branch}` and pushed (tests green). "
                f"Main is untouched; review and merge when ready.{link}\n\n{result}")

    @staticmethod
    def _find_gh() -> str | None:
        """Locate the gh binary. Resolved by absolute path because the server runs
        under launchd with a minimal PATH that omits /opt/homebrew/bin where gh lives."""
        import shutil
        found = shutil.which("gh")
        if found:
            return found
        for cand in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh"):
            if Path(cand).exists():
                return cand
        return None

    def _pr_link(self, branch: str, base: str, task: str) -> str:
        """Open a PR with gh if available; otherwise return a compare URL to click."""
        gh_bin = self._find_gh()
        if gh_bin:
            pr = subprocess.run(
                [gh_bin, "pr", "create", "--head", branch, "--base", base,
                 "--title", f"jarvis(auto): {task[:60]}",
                 "--body", "Autonomous change by Jarvis self-coder. Tests green.\n\n"
                           "🤖 Generated with [Claude Code](https://claude.com/claude-code)"],
                cwd=str(self.jarvis_dir), capture_output=True, text=True, timeout=60,
            )
            url = (pr.stdout or "").strip()
            if pr.returncode == 0 and url:
                return f"\n\nPR opened: {url}"
            print(f"[SelfCoder] gh pr create failed: {(pr.stderr or '').strip()[:200]}")
        # gh missing or failed — build the GitHub compare URL from the origin remote.
        remote = self._git("remote", "get-url", "origin").stdout.strip()
        m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", remote)
        if m:
            return f"\n\nOpen a PR: https://github.com/{m.group(1)}/compare/{base}...{branch}?expand=1"
        return ""

    def fix_from_logs(self, progress_callback=None, read_only: bool = False) -> str:
        """Read the error log and either fix the most recent error, or (read_only)
        just report what's wrong without touching any files."""
        error_log = self.jarvis_dir / "logs" / "jarvis_error.log"
        main_log  = self.jarvis_dir / "logs" / "jarvis.log"

        error_lines = ""
        main_lines  = ""
        try:
            if error_log.exists():
                error_lines = "\n".join(error_log.read_text().splitlines()[-100:])
        except Exception as e:
            error_lines = f"Could not read error log: {e}"
        try:
            if main_log.exists():
                main_lines = "\n".join(main_log.read_text().splitlines()[-50:])
        except Exception as e:
            main_lines = f"Could not read main log: {e}"

        context = (
            f"=== jarvis_error.log (last 100 lines) ===\n{error_lines}\n\n"
            f"=== jarvis.log (last 50 lines) ===\n{main_lines}"
        )
        if read_only:
            return self.execute_task(
                "Read these logs and REPORT the most recent error you find plus a "
                "brief suggested fix. Do NOT modify any files, do NOT run commands "
                "that change state, do NOT commit. If no error found, say everything "
                "looks clean.",
                context=context,
                progress_callback=progress_callback,
                auto_commit=False,
                read_only=True,
            )
        return self.execute_task(
            "Read these logs and fix the most recent error you find. "
            "If no error found, report that everything looks clean.",
            context=context,
            progress_callback=progress_callback,
        )

    def git_commit(self, message: str) -> str:
        """Commit current changes with the given message.

        This is the explicit human "commit/save your changes" path (voice
        command), so it stages the whole tree (git add -A) on purpose. The
        autonomous self-coder loop does NOT use this — it passes the specific
        files it touched to _tool_git_commit so it can't sweep up unrelated edits.
        """
        return _tool_git_commit(message)

    def restart_jarvis(self) -> str:
        """Restart the Jarvis server after code changes.

        Must be DETACHED: this method runs inside the uvicorn process, so a plain
        `pkill uvicorn` (as jarvis_ctl.sh restart does) kills this very process
        before it can relaunch — leaving the server down. We spawn a new-session
        child that sleeps briefly (so this response is delivered first) then asks
        launchd to kick the job, which survives our own death.
        """
        script = (
            "sleep 1; "
            "launchctl kickstart -k gui/$(id -u)/com.jarvis.assistant 2>/dev/null || "
            "{ launchctl unload ~/Library/LaunchAgents/com.jarvis.assistant.plist 2>/dev/null; "
            "sleep 1; launchctl load ~/Library/LaunchAgents/com.jarvis.assistant.plist; }"
        )
        try:
            subprocess.Popen(
                ["/bin/bash", "-c", script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return "Restarting now — I'll be back online in a few seconds."
        except Exception as e:
            return f"Restart failed to launch: {e}"

    # ── Post-deploy health check + auto-rollback (B3) ─────────────────────────
    @staticmethod
    def _poll_health(url: str = "http://localhost:8000/health",
                     timeout_s: int = 30, interval_s: float = 1.0) -> bool:
        """Poll the server's liveness endpoint until it returns HTTP 200 or the
        timeout elapses. Returns True iff the server came up healthy. Uses urllib
        (stdlib) so there's no dependency on the server's own libraries being
        importable — the whole point is to test a process that may be broken."""
        import urllib.request
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=3) as resp:
                    if resp.status == 200:
                        return True
            except Exception:
                pass  # connection refused / 500 / not up yet — keep polling
            time.sleep(interval_s)
        return False

    def _deploy_and_verify(self, commit_sha: str = "HEAD",
                           health_url: str = "http://localhost:8000/health",
                           timeout_s: int = 30,
                           restart_first: bool = False) -> str:
        """Verify the live server after a deploy and auto-roll-back if it's broken.

        autonomous_change() deliberately stops at opening a PR — a HUMAN merges
        it, so there is no in-flow restart to hang a health check on. This helper
        is the post-merge counterpart: run it AFTER a merge has been deployed
        (e.g. from a git post-merge hook, a deploy script, or `python3 -m
        agents.self_coder verify-deploy <sha>`), NOT from inside autonomous_change
        and NOT from inside the live uvicorn process it may restart — a process
        can't poll its own health across its own restart.

        Flow:
          1. (optional) trigger a detached restart so the merged code loads.
          2. poll {health_url} for up to {timeout_s}s.
          3. healthy  → done, nothing to do.
          4. unhealthy → `git revert --no-edit {commit_sha}`, push, restart clean,
             and report the broken sha. We use revert (not reset) because the
             commit is already merged and pushed to a shared main: revert layers
             a new undo-commit on top and never rewrites public history.
        """
        full_sha = (self._git("rev-parse", "--short", commit_sha).stdout.strip()
                    or commit_sha)

        if restart_first:
            self.restart_jarvis()
            time.sleep(2)  # let the old process die before we start polling

        if self._poll_health(health_url, timeout_s=timeout_s):
            return f"✅ Deploy verified — commit {full_sha} is live and healthy."

        # Server did not come up healthy → automatic rollback.
        print(f"[SelfCoder] Health check FAILED for {full_sha} — rolling back.")
        revert = self._git("revert", "--no-edit", commit_sha)
        if revert.returncode != 0:
            return (f"🚨 Deployed commit {full_sha} broke the server AND the automatic "
                    f"revert failed: {revert.stderr.strip()}\n"
                    f"Manual intervention needed — roll back {full_sha} by hand.")

        base = self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
        push = self._git("push", "origin", base, timeout=120)
        self.restart_jarvis()

        push_note = ("reverted and pushed" if push.returncode == 0
                     else f"reverted locally (push failed: {push.stderr.strip()})")
        return (f"🚨 Deployed commit {full_sha} broke the server — automatically "
                f"{push_note}, restarting clean. Server restored to the last good "
                f"commit. Investigate {full_sha} before re-merging.")

    def fix_routing(self, command: str, handler_hint: str = "") -> str:
        """Autonomously wire an unrecognised phrase into Jarvis's routing.

        Adds the keyword to KEYWORD_ACTIONS for the inferred action_type. If that
        action_type has no handler in _dispatch_action() yet, also scaffolds a
        minimal handler method and wires it in. Uses surgical patch_file edits,
        syntax-checks voice/voice_assistant.py, and reverts via git checkout if the
        compile fails. Every attempt is logged to coding_reflections (outcome
        "auto_fix") and the auto_fixes table. Returns "FIXED: added to <type>" on
        success, or "ERROR: <reason>".
        """
        task = f"""Read voice/voice_assistant.py.

A command failed to route correctly: '{command}'
Handler hint: '{handler_hint}'

Make Jarvis handle this command. Use ONLY patch_file for edits (never write_file)
— surgical changes to existing code. Steps:

1. Read KEYWORD_ACTIONS and the _dispatch_action() method in voice/voice_assistant.py.
2. Decide the best action_type for '{command}'.
   - If it fits an EXISTING action_type (spotify, imessage, calendar, email,
     mac_control, mac_automation, browser, vision, macro, accessibility,
     web_search, focus, workflow, mission, self_code), just add '{command}' plus
     2-3 natural variations to that action_type's list in KEYWORD_ACTIONS.
   - If NONE fit, this is a brand-new capability. Then ALSO:
       a) Add a new key to KEYWORD_ACTIONS with the phrase + variations.
       b) Scaffold a minimal handler method on VoiceAssistant named
          _handle_<action_type>(self, command: str) -> str | None that returns a
          short honest placeholder string describing what it will do.
       c) Wire it into _dispatch_action() with an
          `elif action_type == "<action_type>":` branch calling that handler via
          the existing _safe(...) pattern.
3. Run: python3 -m py_compile voice/voice_assistant.py
4. If py_compile passes, reply with EXACTLY: FIXED: added to <action_type>
5. If py_compile fails, revert your edits with `git checkout -- voice/voice_assistant.py`
   via run_bash and reply with EXACTLY: ERROR: <short reason>

Make the smallest possible change. Do not add more than 5 new keyword entries.
Do not modify unrelated logic. Do not commit."""

        result = self.execute_task(
            task,
            auto_commit=False,
            max_tokens=3000,
            max_cost_usd=0.20,
            _log_reflection=False,   # we log our own "auto_fix" reflection below
        )

        action_type = self._parse_action_type(result)

        # Guard: voice_assistant.py MUST still compile. The agent is told to revert
        # on failure, but enforce it here too — a broken module would brick Jarvis.
        ok, compile_err = self._py_compile("voice/voice_assistant.py")
        if not ok:
            self._revert_changes()
            # Re-verify after the revert so we never leave it broken.
            ok2, _ = self._py_compile("voice/voice_assistant.py")
            outcome_note = "reverted (compile failed)" + ("" if ok2 else " — STILL BROKEN")
            self._write_reflection(f"auto-fix routing: {command}",
                                   f"{outcome_note}: {compile_err}", "auto_fix")
            self.log_auto_fix(command, action_type, outcome_note, "failed", False)
            return f"ERROR: py_compile failed, reverted. {compile_err[:200]}"

        # Test gate before the success signal. The caller restarts the LIVE
        # server on "FIXED", and py_compile alone only proves the routing file
        # parses — not that the whole app still imports cleanly. fix_routing is
        # immediate by design (no branch/PR — Leon retries the phrase right
        # away), so instead of the full autonomous_change harness we require the
        # local test suite (compile of the core modules + `import web.server`) to
        # pass before we ever report success. If it fails, revert and fail loudly
        # so we never restart onto a half-broken routing table.
        tests = self._run_local_tests()
        if "PASSED" not in tests:
            self._revert_changes()
            ok2, _ = self._py_compile("voice/voice_assistant.py")
            note = "reverted (tests failed)" + ("" if ok2 else " — STILL BROKEN")
            self._write_reflection(f"auto-fix routing: {command}",
                                   f"{note}: {tests}", "auto_fix")
            self.log_auto_fix(command, action_type, "patch_file edits to "
                              "voice/voice_assistant.py", "failed", False)
            return f"ERROR: post-patch tests failed, reverted. {tests[:200]}"

        success = bool(action_type) or "FIXED" in (result or "").upper()
        outcome = "fixed" if success else "failed"
        self._write_reflection(f"auto-fix routing: {command}", result, "auto_fix")
        # A successful fix always triggers a restart by the caller to load it.
        self.log_auto_fix(command, action_type, "patch_file edits to "
                          "voice/voice_assistant.py", outcome, success)

        if success:
            return f"FIXED: added to {action_type or 'routing'}"
        return f"ERROR: couldn't determine routing. {(result or '')[:200]}"

    # ── GPT-Researcher facade helpers ─────────────────────────
    # The deep-research pipeline's internals are provided by GPT-Researcher,
    # which runs in the isolated .venv-gptresearcher (numpy<2.3 + LangChain 1.0
    # stack conflict with the main app). It is driven as a one-shot subprocess
    # via tools/gpt_research_client.py. These helpers keep deep_research() and
    # research_and_learn() at their original signatures and output contract.

    def _run_gpt_research(self, topic: str, report_type: str = "research_report",
                          progress_callback=None) -> dict:
        """Run one GPT-Researcher pass in the isolated venv. Returns the client
        dict: {ok, report, sources, cost} or {ok:False, error}."""
        try:
            from tools import gpt_research_client
        except Exception as e:
            return {"ok": False, "error": f"researcher client import failed: {e}"}
        if not gpt_research_client.is_available():
            return {
                "ok": False,
                "error": (
                    "The deep-research environment is missing. Run: "
                    "python3 -m venv .venv-gptresearcher && "
                    ".venv-gptresearcher/bin/pip install -r "
                    "requirements-gptresearcher.txt, then restart me."
                ),
            }
        return gpt_research_client.run_research(topic, report_type=report_type)

    def _write_knowledge_doc(self, path: str, topic: str, report: str,
                             sources: list) -> None:
        """Write the GPT-Researcher report + citation block to a knowledge file."""
        from tools import gpt_research_client
        from datetime import datetime as _dt
        header = (
            f"# {topic.title()} — Knowledge Base\n"
            f"*Researched {_dt.now().strftime('%B %d, %Y')} "
            f"via GPT-Researcher (Claude-backed)*\n\n"
        )
        body = report.strip()
        citations = gpt_research_client.format_sources(sources)
        parts = [header, body]
        if citations and "## Sources" not in body:
            parts.append("\n\n" + citations)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("\n".join(parts).strip() + "\n")

    def _store_knowledge(self, topic: str, slug: str, file_path: str,
                         depth: str | None = None) -> None:
        """Upsert the knowledge_base DB row (schema-compatible with the old path)."""
        try:
            from memory.memory import get_connection
            conn = get_connection()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_base (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT UNIQUE NOT NULL,
                    slug TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    depth TEXT,
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now'))
                )
            """)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(knowledge_base)")]
            if "depth" not in cols:
                conn.execute("ALTER TABLE knowledge_base ADD COLUMN depth TEXT")
            conn.execute("""
                INSERT INTO knowledge_base (topic, slug, file_path, depth)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(topic) DO UPDATE SET
                    file_path = excluded.file_path,
                    updated_at = datetime('now'),
                    depth = excluded.depth
            """, (topic, slug, file_path, depth))
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[DBG SELF_CODER] DB store failed: {e}")

    def _spoken_research_summary(self, topic: str, report: str,
                                 file_path: str) -> str:
        """Cheap sonnet pass → the original 'Key takeaways / Top action item'
        voice summary, so the spoken/HUD reply shape is unchanged."""
        try:
            resp = call_claude(
                messages=[{"role": "user", "content":
                    f"Here is a research report on '{topic}':\n\n{report[:6000]}\n\n"
                    f"Return ONLY this format, nothing else:\n\n"
                    f"✅ Research complete: {topic.title()}\n"
                    f"📁 Saved to: {file_path}\n\n"
                    f"Key takeaways:\n- [insight 1]\n- [insight 2]\n- [insight 3]\n"
                    f"- [insight 4]\n- [insight 5]\n\n"
                    f"Top action item for Leon: [single most important next step]"
                }],
                system="You write concise research summaries. Follow the format exactly.",
                model=MODEL_SIMPLE,
                max_tokens=600,
            )
            text = next((b.text for b in resp.content if hasattr(b, "text")), "")
            return text.strip() or (
                f"✅ Research complete: {topic.title()}\n📁 Saved to: {file_path}"
            )
        except Exception:
            return f"✅ Research complete: {topic.title()}\n📁 Saved to: {file_path}"

    def research_and_learn(self, topic: str,
                            progress_callback=None) -> str:
        slug = _re.sub(r'[^a-z0-9]+', '_',
                       topic.lower().strip()).strip('_')
        base_dir = str(KNOWLEDGE_DIR)
        final_path = os.path.join(base_dir, f"{slug}.md")
        start = time.time()

        if progress_callback:
            progress_callback(
                f"🔍 Researching '{topic}' via live web research — "
                f"usually 1-3 minutes. I'll have a synthesized brief for you."
            )

        result = self._run_gpt_research(
            topic, report_type="research_report",
            progress_callback=progress_callback,
        )
        if not result.get("ok"):
            return (
                f"Research on '{topic}' didn't complete: "
                f"{result.get('error', 'unknown error')}\n"
                f"Say 'Jarvis research {topic}' to try again."
            )

        report = result.get("report", "")
        sources = result.get("sources", [])
        self._write_knowledge_doc(final_path, topic, report, sources)
        self._store_knowledge(topic, slug, final_path, depth=None)

        if progress_callback:
            progress_callback("Synthesizing your summary...")
        summary = self._spoken_research_summary(topic, report, final_path)

        elapsed = round(time.time() - start)
        mins, secs = divmod(elapsed, 60)
        time_str = f"{mins}m {secs}s" if mins else f"{secs}s"
        src_note = f"\n📎 {len(sources)} sources cited" if sources else ""
        return f"{summary}{src_note}\n\n⏱ Research completed in {time_str}."

    def recall_knowledge(self, topic: str) -> str:
        """
        Retrieve previously researched knowledge on a topic.
        Checks both deep_research (master) and research_and_learn paths.
        """
        slug = _re.sub(r'[^a-z0-9]+', '_',
                       topic.lower().strip()).strip('_')
        base_dir = str(KNOWLEDGE_DIR)

        # Check all possible file locations in order of preference
        candidates = [
            os.path.join(base_dir, f"{slug}_master.md"),  # deep_research
            os.path.join(base_dir, f"{slug}.md"),          # research_and_learn
        ]

        for path in candidates:
            if os.path.exists(path):
                content = open(path).read()
                lines = content.split('\n')
                relevant = []
                capture = False
                for line in lines:
                    if any(s in line for s in [
                        '## Overview',
                        '## Action Items',
                        '## Key Strategies',
                        '## Executive Summary',
                        '## Quick Reference',
                    ]):
                        capture = True
                    elif line.startswith('## ') and capture:
                        capture = False
                    if capture:
                        relevant.append(line)
                result = '\n'.join(relevant) if relevant else content[:2000]
                source = "master" if "_master" in path else "quick"
                print(f"[SelfCoder] recall_knowledge: found {source} "
                      f"knowledge for '{topic}' at {path}")
                return result

        # Check knowledge_base table in DB as fallback
        try:
            from memory.memory import get_connection
            conn = get_connection()
            row = conn.execute(
                "SELECT file_path FROM knowledge_base WHERE slug = ?",
                (slug,)
            ).fetchone()
            conn.close()
            if row:
                path = os.path.expanduser(row["file_path"])
                if os.path.exists(path):
                    return open(path).read()[:2000]
        except Exception as e:
            print(f"[SelfCoder] DB recall failed: {e}")

        return (
            f"I haven't researched {topic} yet. "
            f"Say 'Jarvis research {topic}' to start."
        )

    def deep_research(self, topic: str, depth: str = "deep",
                      progress_callback=None) -> str:
        """
        Deep research, now powered by GPT-Researcher (Claude-backed) running in
        the isolated .venv-gptresearcher. Depth maps to GPT-Researcher report
        types of increasing thoroughness:
          "deep"          → research_report  (broad web report, ~1-3 min)
          "comprehensive" → detailed_report  (subtopic-structured, longer)
          "exhaustive"    → deep             (recursive deep-research tree)
        Writes the master document to <slug>_master.md and records it in the
        knowledge_base table, exactly as the previous pipeline did, so callers
        and recall_knowledge() are unchanged.

        Note: GPT-Researcher completes in minutes, not the hours the old
        multi-session loop took, so the "continue deep research" resume path now
        simply re-runs a fresh pass rather than restoring subtopic progress.
        """
        slug = _re.sub(r'[^a-z0-9]+', '_', topic.lower().strip()).strip('_')
        base_dir = str(KNOWLEDGE_DIR)
        base_path = os.path.join(base_dir, slug)
        master_path = f"{base_path}_master.md"

        report_type = {
            "deep": "research_report",
            "comprehensive": "detailed_report",
            "exhaustive": "deep",
        }.get(depth, "research_report")

        start = time.time()

        if hasattr(self, '_set_mode'):
            self._set_mode("research", {"topic": topic, "depth": depth})

        if progress_callback:
            progress_callback(
                f"🔬 Deep research: '{topic}' ({depth} mode)\n"
                f"🌐 Running live web research via GPT-Researcher (Claude-backed).\n"
                f"⏱ Estimated time: "
                f"{'1-3 min' if depth=='deep' else '3-8 min' if depth=='comprehensive' else '8-20 min'}"
            )

        result = self._run_gpt_research(
            topic, report_type=report_type,
            progress_callback=progress_callback,
        )
        if not result.get("ok"):
            if progress_callback:
                progress_callback(
                    f"⚠️ Deep research couldn't complete: {result.get('error')}"
                )
            return (
                f"Deep research on '{topic}' didn't complete: "
                f"{result.get('error', 'unknown error')}\n"
                f"Say 'Jarvis deep research {topic}' to try again."
            )

        report = result.get("report", "")
        sources = result.get("sources", [])

        if progress_callback:
            progress_callback("🔄 Synthesizing master document...")

        self._write_knowledge_doc(master_path, topic, report, sources)
        self._store_knowledge(topic, slug, master_path, depth=depth)

        if hasattr(self, '_set_mode'):
            self._set_mode("research", {
                "topic": topic, "depth": depth,
                "sources": len(sources), "done": True,
            })

        elapsed = round(time.time() - start)
        mins, secs = divmod(elapsed, 60)
        hours = mins // 60
        mins = mins % 60
        if hours:
            time_str = f"{hours}h {mins}m"
        elif mins:
            time_str = f"{mins}m {secs}s"
        else:
            time_str = f"{secs}s"

        return (
            f"✅ Deep research complete: {topic.title()}\n"
            f"📁 Master document: {master_path}\n"
            f"📚 {len(sources)} sources synthesized\n"
            f"⏱ Total time: {time_str}\n\n"
            f"Say 'Jarvis what do you know about {topic}' to get a summary."
        )


# ── CLI entry: post-merge deploy verification ────────────────────────────────
# Invoke AFTER a human merges + deploys, from OUTSIDE the server process (e.g. a
# git post-merge hook or deploy script):
#     python3 -m agents.self_coder verify-deploy [commit_sha]
# Polls /health and auto-reverts the commit if the server didn't come up healthy.
if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "verify-deploy":
        sha = sys.argv[2] if len(sys.argv) >= 3 else "HEAD"
        coder = SelfCoder()
        print(coder._deploy_and_verify(sha, restart_first=True))
    else:
        print("Usage: python3 -m agents.self_coder verify-deploy [commit_sha]")
        sys.exit(1)
