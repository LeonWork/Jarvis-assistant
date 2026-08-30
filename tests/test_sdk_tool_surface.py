"""Step 0 (Phase C2) — prove the SDK self-coder session's REAL tool surface is
exactly the intended allowlist, with nothing leaked.

Why this test exists / why it is stronger than Phase B's
--------------------------------------------------------
Phase B's tests (test_sdk_bash_lockdown.py) introspect the *Python*
ClaudeAgentOptions object: `"Bash" not in opts.allowed_tools`. That proves what
we *passed in*, not what the CLI *resolves*. Phase C's investigation found the
gap: `allowed_tools` is an auto-APPROVE permission list, it does NOT restrict
which tools are available. With only Phase B's config, a live session resolves
to 50+ tools — Task, Write, Edit, WebFetch, Skill, Cron*, SendMessage,
ScheduleWakeup, and the user's entire claude-mem plugin MCP suite — because
`setting_sources=None` makes the SDK load `["user","project"]` settings.

The available surface is resolved by the `claude` CLI binary, not by Python, so
the only faithful way to test it is to spawn the CLI and read the `system:init`
message it emits — which lists the resolved `tools`. That message is produced
during the init handshake, BEFORE any model inference, so this test does not
bill the model (we stop at init).

The lockdown levers (all verified empirically in Phase C2):
  • ClaudeAgentOptions.tools=["Read","Grep","Glob"]  — exclusive base built-in
    set (the `--tools` CLI flag). This is the real allowlist lever, NOT
    allowed_tools.
  • setting_sources=[]   — drop user/project settings (this is what evicts the
    claude-mem plugins and Skills; `None` would re-add them).
  • strict_mcp_config=True — ignore any config-file MCP servers; only the two
    in-process SDK MCP servers (shell + files) are exposed.

Run: pytest tests/test_sdk_tool_surface.py -v
(skips automatically if the `claude` CLI or an API key is unavailable.)
"""

import asyncio
import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from claude_agent_sdk import SystemMessage, query

from agents import sdk_bridge


def _cli_available() -> bool:
    if shutil.which("claude"):
        return True
    return any(os.path.exists(p) for p in ("/opt/homebrew/bin/claude",
                                           "/usr/local/bin/claude"))


def _auth_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY")
                or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))


requires_cli = pytest.mark.skipif(
    not (_cli_available() and _auth_available()),
    reason="needs the `claude` CLI and an API key to read the real system:init "
           "tool surface",
)


def _capture_init(opts) -> dict:
    """Spawn the CLI via query(), capture the system:init message's resolved tool
    list, and stop before any model turn. Closes the generator explicitly (from
    inside the same coroutine) to avoid the async-generator teardown race that a
    bare `break` + GC would trigger."""
    captured: dict = {}

    async def run():
        agen = query(prompt="ping", options=opts)
        try:
            async for msg in agen:
                if (isinstance(msg, SystemMessage)
                        and getattr(msg, "subtype", None) == "init"):
                    captured["tools"] = set(msg.data.get("tools") or [])
                    captured["mcp"] = msg.data.get("mcp_servers") or []
                    return
        finally:
            await agen.aclose()

    asyncio.run(asyncio.wait_for(run(), timeout=90))
    return captured


# Tools that MUST NOT be reachable — the ambient surface Phase C flagged. Absence,
# not a deny-hook, is the guarantee we assert here.
AMBIENT_TOOLS_THAT_MUST_BE_ABSENT = {
    "Task", "Bash", "BashOutput", "KillShell", "Write", "Edit", "NotebookEdit",
    "WebFetch", "WebSearch", "Skill", "Workflow", "SendMessage",
    "PushNotification", "ScheduleWakeup", "CronCreate", "CronDelete", "CronList",
    "Monitor", "EnterWorktree", "ExitWorktree", "DesignSync", "ToolSearch",
    "TaskCreate", "TaskGet", "TaskList", "TaskUpdate",
}


@pytest.fixture(scope="module")
def init_surface():
    """Capture the resolved init surface ONCE (one CLI spawn) and share it across
    the assertions below, so the whole module costs a single ~30s handshake."""
    if not (_cli_available() and _auth_available()):
        pytest.skip("no CLI / API key")
    opts = sdk_bridge.build_sdk_options(max_turns=1)
    return _capture_init(opts)


@requires_cli
class TestResolvedToolSurface:
    def test_resolved_surface_is_exactly_the_allowlist(self, init_surface):
        # The strong property: the CLI-resolved tool list equals the declared
        # allowlist EXACTLY — nothing extra leaked, nothing intended missing.
        assert init_surface["tools"] == set(sdk_bridge.ALLOWED_SELF_CODER_TOOLS)

    def test_no_ambient_tools_leaked(self, init_surface):
        leaked = init_surface["tools"] & AMBIENT_TOOLS_THAT_MUST_BE_ABSENT
        assert not leaked, f"ambient tools leaked into the session: {sorted(leaked)}"

    def test_no_plugin_mcp_tools_leaked(self, init_surface):
        plugin_tools = {t for t in init_surface["tools"]
                        if t.startswith("mcp__plugin_")}
        assert not plugin_tools, f"plugin MCP tools leaked: {sorted(plugin_tools)}"

    def test_only_the_two_self_coder_mcp_servers_connected(self, init_surface):
        names = {m.get("name") for m in init_surface["mcp"]}
        assert names == {sdk_bridge.SHELL_MCP_SERVER_NAME,
                         sdk_bridge.FILES_MCP_SERVER_NAME}, names

    def test_read_only_builtins_present(self, init_surface):
        for t in ("Read", "Grep", "Glob"):
            assert t in init_surface["tools"], t

    def test_both_write_mcp_tools_present(self, init_surface):
        assert sdk_bridge.WRITE_FILE_QUALIFIED in init_surface["tools"]
        assert sdk_bridge.PATCH_FILE_QUALIFIED in init_surface["tools"]


@pytest.fixture(scope="module")
def read_only_surface():
    """Capture the resolved init surface of a READ-ONLY session once."""
    if not (_cli_available() and _auth_available()):
        pytest.skip("no CLI / API key")
    opts = sdk_bridge.build_sdk_options(read_only=True, max_turns=1)
    return _capture_init(opts)


@requires_cli
class TestReadOnlySurfaceIsStructural:
    """Step 2/3 (Phase C2) — the read-only (inspect) tier is enforced STRUCTURALLY:
    the write AND shell tools are simply ABSENT from the resolved surface. The
    inspect tier is Read/Grep/Glob ONLY — no write_file/patch_file (no mutation)
    and no run_bash (no shell at all), so an inspection run cannot change anything.
    This is the strong, faithful test the plan's Step 3 asks for ("stronger than a
    runtime check"), and it is why the guarantee is NOT (and cannot faithfully be)
    tested via a fake transport: the guarantee lives in the CLI's resolved tool
    surface, which a fake transport would replace."""

    def test_write_tools_absent_in_read_only(self, read_only_surface):
        assert sdk_bridge.WRITE_FILE_QUALIFIED not in read_only_surface["tools"]
        assert sdk_bridge.PATCH_FILE_QUALIFIED not in read_only_surface["tools"]

    def test_run_bash_absent_in_read_only(self, read_only_surface):
        # Inspect tier is tightened to Read/Grep/Glob only — no shell at all.
        assert sdk_bridge.RUN_BASH_QUALIFIED not in read_only_surface["tools"]

    def test_no_mcp_servers_connected_in_read_only(self, read_only_surface):
        # No write server and no shell server: the inspect tier registers none.
        assert read_only_surface["mcp"] == []

    def test_read_only_surface_is_exactly_the_read_only_allowlist(self, read_only_surface):
        assert read_only_surface["tools"] == set(sdk_bridge.READ_ONLY_SELF_CODER_TOOLS)
        # And that allowlist is exactly the read-only built-ins.
        assert set(sdk_bridge.READ_ONLY_SELF_CODER_TOOLS) == set(sdk_bridge.READ_ONLY_BUILTINS)

    def test_no_ambient_or_builtin_write_leaked_in_read_only(self, read_only_surface):
        leaked = read_only_surface["tools"] & AMBIENT_TOOLS_THAT_MUST_BE_ABSENT
        assert not leaked, f"ambient/write tools leaked into read-only: {sorted(leaked)}"
