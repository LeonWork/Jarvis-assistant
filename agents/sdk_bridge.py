"""
SDK BRIDGE — the migration surface for the self-coder loop onto the Claude
Agent SDK (Phase B scaffolding; not yet wired into the live loop).

Why this file exists
--------------------
Phase A (tests/test_self_coder.py) confirmed the hand-rolled loop's run_bash
allowlist already blocks every known shell-escape: `python -c`, stdin, arbitrary
`-m <module>`, and shell metacharacters are all refused by _validate_bash_command
/ _validate_python before anything reaches a shell. There is no gap in the CURRENT
implementation.

The risk is Phase C — migrating the loop onto the Claude Agent SDK. The SDK ships
its OWN built-in `Bash` tool, which has none of those restrictions. The SDK spike
found that a PreToolUse hook scoped only to `Write|Edit` does NOT catch `Bash`, so
a naive migration would silently reopen exactly the door Phase A confirmed is shut.

This module makes that door impossible to reopen by accident:

  1. It exposes shell execution to a (future) SDK session ONLY through an
     in-process MCP tool, `run_bash`, that delegates VERBATIM to the existing
     agents.self_coder._tool_run_bash — i.e. the unchanged _validate_bash_command
     allowlist. Phase A's tests therefore remain valid against it.

  2. build_sdk_options() produces a ClaudeAgentOptions with an EXCLUSIVE tool
     surface (Phase C2): the CLI resolves exactly READ_ONLY_BUILTINS plus the
     three in-process MCP shims (run_bash / write_file / patch_file) and nothing
     else — no built-in Bash, no built-in Write/Edit, no ambient Task/WebFetch/
     Skill/Cron*/plugin tools. File writes are MCP-wrapped over the existing
     hardened _tool_write_file / _tool_patch_file so all five write protections
     stay verbatim; the built-in Bash family also stays in disallowed_tools.

  3. A PreToolUse hook (deny_builtin_bash_hook) denies any raw built-in Bash call
     LOUD (logs at ERROR + returns a deny decision) as defense in depth, in case a
     future SDK default or config change re-adds Bash. It matches ALL tools and
     filters by name, so a narrow-matcher mistake (the Write|Edit trap) cannot let
     Bash slip through.

Nothing here is imported by the current loop in self_coder.py. Phase C will wire
build_sdk_options() into the actual session; until then this is inert, tested
scaffolding whose whole job is to fail a naive migration's test run.
"""

import logging

from claude_agent_sdk import (
    ClaudeAgentOptions,
    HookMatcher,
    create_sdk_mcp_server,
    tool,
)

# Import the EXISTING, already-hardened execution paths verbatim. We do not
# re-implement or wrap any of their validators — routing through these functions
# keeps a single source of truth for every safety guarantee and keeps Phase A's
# regression tests authoritative:
#   • _tool_run_bash   → _validate_bash_command allowlist (shell lockdown)
#   • _tool_write_file → path-jail + .env-block + _protected_block + guard-scan
#   • _tool_patch_file → the above + unique-match on old_str
from agents.self_coder import _tool_patch_file, _tool_run_bash, _tool_write_file
from core import task_budget  # item 9: in-context token-budget countdown hook

logger = logging.getLogger("jarvis.self_coder.sdk_bridge")

# ── Names ────────────────────────────────────────────────────────────────────
# The model-visible, namespaced identifier the SDK assigns to an in-process MCP
# tool is mcp__<server_name>__<tool_name>.
SHELL_MCP_SERVER_NAME = "self_coder_shell"
RUN_BASH_TOOL_NAME = "run_bash"
RUN_BASH_QUALIFIED = f"mcp__{SHELL_MCP_SERVER_NAME}__{RUN_BASH_TOOL_NAME}"

# Phase C2: file writes go through MCP-wrapped shims of the existing, unmodified
# _tool_write_file / _tool_patch_file — NOT the SDK's built-in Write/Edit. The
# built-ins have no path-jail / .env-block / _protected_block / guard-scan, so
# using them would silently drop 4 of the 5 write protections. Wrapping the
# existing functions keeps all 5 exactly as they are (see Step 1).
FILES_MCP_SERVER_NAME = "self_coder_files"
WRITE_FILE_TOOL_NAME = "write_file"
PATCH_FILE_TOOL_NAME = "patch_file"
WRITE_FILE_QUALIFIED = f"mcp__{FILES_MCP_SERVER_NAME}__{WRITE_FILE_TOOL_NAME}"
PATCH_FILE_QUALIFIED = f"mcp__{FILES_MCP_SERVER_NAME}__{PATCH_FILE_TOOL_NAME}"

# The SDK's built-in shell tools. They have NONE of _validate_bash_command's
# restrictions, so none of them may ever be reachable by the self-coder model.
FORBIDDEN_BUILTIN_TOOLS = ("Bash", "BashOutput", "KillShell")

# The ONLY built-in tools the self-coder session may use: read-only inspection.
# These carry no write/exec surface, so exposing them is structurally safe. All
# writing and shell execution is funneled through the MCP shims below instead.
READ_ONLY_BUILTINS = ["Read", "Grep", "Glob"]

# The complete, EXCLUSIVE tool surface of an SDK-driven self-coder session:
# read-only built-ins + the three MCP shims (shell, write, patch). Bash and the
# built-in Write/Edit are deliberately absent. Step 0's test asserts the CLI's
# real resolved `system:init` tool list equals this set EXACTLY — proving nothing
# ambient (Task/WebFetch/Skill/Cron*/plugins/…) leaks in.
ALLOWED_SELF_CODER_TOOLS = [
    *READ_ONLY_BUILTINS,
    RUN_BASH_QUALIFIED,
    WRITE_FILE_QUALIFIED,
    PATCH_FILE_QUALIFIED,
]

# The read-only (INSPECT tier) surface: Read/Grep/Glob ONLY. No write MCP tools
# (no mutation) and no run_bash (no shell at all) — the inspect tier registers no
# MCP servers, so an inspection run structurally cannot change anything or execute
# a command. This is Step 3's cost tier "inspect" (paired with sonnet + a low turn
# cap in inspect_task); the build tier (read_only=False) adds run_bash + writes.
READ_ONLY_SELF_CODER_TOOLS = list(READ_ONLY_BUILTINS)


# ── The allowlisted in-process shell tool ────────────────────────────────────
@tool(
    RUN_BASH_TOOL_NAME,
    "Run a single shell command through the self-coder allowlist (deny-by-default: "
    "no chaining/piping/redirection/substitution; only python py_compile|pytest|a "
    "repo .py file, pip install <pkg>, read-only git, and inspection tools). This "
    "is the ONLY shell path available — the built-in Bash tool is disabled.",
    {"command": str},
)
async def run_bash(args):
    """Thin async MCP shim over the existing _tool_run_bash. All validation and
    execution — and thus every safety guarantee Phase A tested — lives in that
    function, unchanged."""
    command = args.get("command", "")
    output = _tool_run_bash(command)
    return {"content": [{"type": "text", "text": output}]}


def build_shell_mcp_server():
    """Create the in-process MCP server that exposes the allowlisted run_bash tool."""
    return create_sdk_mcp_server(
        name=SHELL_MCP_SERVER_NAME,
        version="1.0.0",
        tools=[run_bash],
    )


# ── The allowlisted in-process file-write tools ──────────────────────────────
# Same shape as run_bash: thin async MCP shims that call the existing, UNMODIFIED
# _tool_write_file / _tool_patch_file. Every protection those functions enforce —
# path-jail (_resolve_path), .env-block, _protected_block (file- and symbol-level
# denial on content AND, for patch, old_str/new_str), guard-scan, and patch's
# unique-match — is preserved verbatim. Phase A's TestProtectedPathDenial remains
# authoritative against this path (Step 1's test exercises it through here).
@tool(
    WRITE_FILE_TOOL_NAME,
    "Write a file inside the jarvis repo (create or overwrite). Enforces the "
    "self-coder path-jail, .env protection, protected-region denial, and secret "
    "scanning. This is the ONLY whole-file write path — the built-in Write/Edit "
    "tools are disabled.",
    {"path": str, "content": str},
)
async def write_file(args):
    output = _tool_write_file(args.get("path", ""), args.get("content", ""))
    return {"content": [{"type": "text", "text": output}]}


@tool(
    PATCH_FILE_TOOL_NAME,
    "Replace a unique old_str with new_str in a file inside the jarvis repo. "
    "Enforces the same path-jail / .env / protected-region / secret-scan gates as "
    "write_file, plus a uniqueness check on old_str. This is the ONLY in-place "
    "edit path — the built-in Write/Edit tools are disabled.",
    {"path": str, "old_str": str, "new_str": str},
)
async def patch_file(args):
    output = _tool_patch_file(
        args.get("path", ""), args.get("old_str", ""), args.get("new_str", "")
    )
    return {"content": [{"type": "text", "text": output}]}


def build_files_mcp_server():
    """Create the in-process MCP server exposing the allowlisted write_file /
    patch_file tools (verbatim wrappers over the existing hardened functions)."""
    return create_sdk_mcp_server(
        name=FILES_MCP_SERVER_NAME,
        version="1.0.0",
        tools=[write_file, patch_file],
    )


# ── Defense-in-depth PreToolUse hook ─────────────────────────────────────────
async def deny_builtin_bash_hook(input_data, tool_use_id, context):
    """PreToolUse hook: deny any attempt to invoke a built-in Bash-family tool.

    Registered to match ALL tools and filter by name (not scoped to a matcher
    string) precisely because the SDK spike showed a narrow matcher — e.g. one
    scoped to Write|Edit — silently fails to catch Bash. If a forbidden tool is
    ever reachable (future SDK default change, config regression), this fails
    LOUD: it logs at ERROR and returns a hard deny. It must never silently no-op.

    Returns an empty dict (no decision) for every non-forbidden tool, so it does
    not interfere with the allowlisted run_bash MCP tool or file tools.
    """
    tool_name = (input_data or {}).get("tool_name", "")
    if tool_name in FORBIDDEN_BUILTIN_TOOLS:
        logger.error(
            "SDK BASH LOCKDOWN: denied built-in tool %r — self-coder shell "
            "execution must go through %s only. tool_input=%r",
            tool_name,
            RUN_BASH_QUALIFIED,
            (input_data or {}).get("tool_input"),
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"Built-in '{tool_name}' is disabled for the self-coder. Shell "
                    f"execution must go through the allowlisted {RUN_BASH_QUALIFIED} "
                    f"MCP tool, which enforces the deny-by-default command allowlist."
                ),
            }
        }
    return {}


# ── Session config ───────────────────────────────────────────────────────────
def build_sdk_options(read_only: bool = False, budget_tracker=None,
                      **overrides) -> ClaudeAgentOptions:
    """Build the ClaudeAgentOptions for an SDK-driven self-coder session.

    ``read_only=True`` produces the STRUCTURAL inspect-tier lockdown: NO MCP
    servers are registered, so write_file, patch_file, AND run_bash simply do not
    exist in the session — the surface is Read/Grep/Glob only. An inspection run
    cannot modify a file or execute a command because the capability is absent, not
    because a runtime `if read_only` check refuses it.


    Regardless of any unrelated ``overrides``, the returned options guarantee an
    EXCLUSIVE tool surface — the CLI resolves exactly ALLOWED_SELF_CODER_TOOLS and
    nothing else (Step 0's test pins this against the real system:init message):

      • tools=READ_ONLY_BUILTINS — the `--tools` base-set allowlist, and the
        LOAD-BEARING lever for built-ins: only Read/Grep/Glob exist; every other
        built-in (Task/Write/Edit/WebFetch/Cron*/…) is structurally absent.
        (allowed_tools is only an auto-APPROVE list; on its own it does NOT
        restrict availability — dropping `tools` re-leaks the full built-in set,
        verified by mutation.)
      • setting_sources=[] AND strict_mcp_config=True — TOGETHER they keep
        config/plugin MCP servers (e.g. the user's claude-mem suite, 22 tools) out.
        They are redundant belt-and-braces: setting_sources=[] stops user/project
        settings loading at all (passing None would make the SDK substitute
        ["user","project"]); strict_mcp_config=True ignores config-file MCP even if
        settings were loaded. Mutation confirms the plugin MCP tools leak only when
        BOTH are disabled, so both stay.
      • the in-process shell + files MCP servers (run_bash / write_file / patch_file);
      • the built-in Bash family absent from allowed_tools and present in
        disallowed_tools (hard denylist), plus the PreToolUse deny hook — the same
        defense-in-depth Phase B established, now layered on top of structural
        absence rather than being the primary control.

    ``budget_tracker`` (item 9): when supplied AND the JARVIS_TASK_BUDGETS
    kill-switch is on, a second PreToolUse hook is registered that injects a
    running token-budget countdown into the model's context before each tool
    call (advisory self-moderation; the USD/iteration caps remain the hard
    backstops). None, or the kill-switch off, leaves the loop exactly as before.

    ``overrides`` may set unrelated fields (max_turns, model, cwd, system_prompt,
    agents, …). They are applied last; callers should NOT pass tools /
    allowed_tools / disallowed_tools / mcp_servers / hooks / setting_sources /
    strict_mcp_config here — those establish the lockdown.
    """
    # Inspect tier (read_only) registers NO MCP servers at all — no shell, no
    # files — so run_bash / write_file / patch_file are structurally absent. The
    # build tier adds both in-process servers.
    if read_only:
        mcp_servers: dict = {}
        allowed = READ_ONLY_SELF_CODER_TOOLS
    else:
        mcp_servers = {
            SHELL_MCP_SERVER_NAME: build_shell_mcp_server(),
            FILES_MCP_SERVER_NAME: build_files_mcp_server(),
        }
        allowed = ALLOWED_SELF_CODER_TOOLS

    # PreToolUse chain: the Bash lockdown always; the task-budget countdown only
    # when a tracker is supplied and the kill-switch is on. Same matcher (all
    # tools) — the deny hook filters by name, the budget hook injects context.
    pre_tool_hooks = [deny_builtin_bash_hook]
    if budget_tracker is not None and task_budget.budgets_enabled():
        pre_tool_hooks.append(task_budget.make_budget_hook(budget_tracker))

    return ClaudeAgentOptions(
        mcp_servers=mcp_servers,
        tools=list(READ_ONLY_BUILTINS),
        allowed_tools=list(allowed),
        disallowed_tools=list(FORBIDDEN_BUILTIN_TOOLS),
        setting_sources=[],
        strict_mcp_config=True,
        hooks={
            "PreToolUse": [
                HookMatcher(matcher=None, hooks=pre_tool_hooks),
            ],
        },
        **overrides,
    )
