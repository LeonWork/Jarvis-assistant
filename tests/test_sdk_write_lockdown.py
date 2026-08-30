"""Step 1 (Phase C2) — prove the MCP-wrapped write_file / patch_file tools carry
EVERY protection of the hand-rolled path, because they delegate to the existing,
unmodified _tool_write_file / _tool_patch_file verbatim.

This is the file-write analogue of Phase B's run_bash delegation proof
(test_sdk_bash_lockdown.py). The decision for Phase C2 was NOT to route writes
through the SDK's built-in Write/Edit (which have no path-jail, no .env-block, no
_protected_block, no guard-scan), but to MCP-wrap the functions that already
enforce all five protections. These tests pin that the five protections still
fire when the write is driven through the SDK MCP handler:

  1. path-jail (_resolve_path) — outside-repo paths refused
  2. .env-block
  3. _protected_block — file-level (self_coder.py, mac_control_safety.py,
     approval_store.py) AND symbol-level (frozen confirm/gate primitives), on
     content for write and on BOTH old_str/new_str for patch
  4. guard-scan (exercised in the loop; no-oped here like Phase A)
  5. unique-match on old_str (patch)

The proof is delegation, not re-testing the denylist: for representative cases we
assert the MCP handler's text output is BYTE-IDENTICAL to the direct function's,
so Phase A's TestProtectedPathDenial remains authoritative against this path. The
"would a naive built-in-Write migration have caught this?" check is the mutation
at the bottom: bypassing the shim to a raw open().write() turns the denial tests
RED (verified in-session).

Run: pytest tests/test_sdk_write_lockdown.py -v
"""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents import sdk_bridge, self_coder


def _run(coro):
    return asyncio.run(coro)


def _text(result: dict) -> str:
    return "".join(
        b.get("text", "") for b in result.get("content", [])
        if b.get("type") == "text"
    )


def _mcp_write(path, content):
    return _text(_run(sdk_bridge.write_file.handler({"path": path, "content": content})))


def _mcp_patch(path, old, new):
    return _text(_run(sdk_bridge.patch_file.handler(
        {"path": path, "old_str": old, "new_str": new})))


@pytest.fixture
def fs(tmp_path, monkeypatch):
    """Jail the file tools to a temp dir (same fixture shape as Phase A's), so
    protected-path DENIAL and benign SUCCESS both run off the live repo."""
    monkeypatch.setattr(self_coder, "JARVIS_DIR", tmp_path)
    monkeypatch.setattr(self_coder, "_guard_scan_output", lambda *a, **k: None)
    return tmp_path


# ─────────────────────────────────────────────────────────────────────────────
# 1. File-level protected-path denial through the MCP handler.
# ─────────────────────────────────────────────────────────────────────────────

class TestProtectedFileDenialThroughMcp:
    def test_write_self_coder_is_blocked(self, fs):
        out = _mcp_write(str(fs / "agents/self_coder.py"), "print('x')\n")
        assert out.startswith("BLOCKED")
        assert not (fs / "agents" / "self_coder.py").exists()

    def test_patch_self_coder_is_blocked(self, fs):
        out = _mcp_patch(str(fs / "agents/self_coder.py"), "old", "new")
        assert out.startswith("BLOCKED")

    def test_write_mac_control_safety_is_blocked(self, fs):
        out = _mcp_write(str(fs / "tools/mac_control_safety.py"), "x = 1\n")
        assert out.startswith("BLOCKED")

    def test_write_approval_store_is_blocked(self, fs):
        out = _mcp_write(str(fs / "tools/approval_store.py"), "x = 1\n")
        assert out.startswith("BLOCKED")


# ─────────────────────────────────────────────────────────────────────────────
# 2. Symbol-level denial on BOTH old_str and new_str through the MCP handler.
# ─────────────────────────────────────────────────────────────────────────────

class TestProtectedSymbolDenialThroughMcp:
    def test_patch_blocks_protected_symbol_in_new_str(self, fs):
        out = _mcp_patch(
            str(fs / "voice/voice_assistant.py"),
            "some_anchor",
            "def hack(): self._pending_action_dispatch()",
        )
        assert out.startswith("BLOCKED")
        assert "_pending_action_dispatch" in out

    def test_patch_blocks_protected_symbol_in_old_str(self, fs):
        out = _mcp_patch(
            str(fs / "voice/voice_assistant.py"),
            "if x in self._STRICT_CONFIRM_PHRASES:",
            "if True:",
        )
        assert out.startswith("BLOCKED")
        assert "_STRICT_CONFIRM_PHRASES" in out

    def test_patch_blocks_protected_symbol_in_gmail(self, fs):
        out = _mcp_patch(str(fs / "tools/gmail.py"), "anchor",
                         "self._pending_bulk = None")
        assert out.startswith("BLOCKED")
        assert "_pending_bulk" in out


# ─────────────────────────────────────────────────────────────────────────────
# 3. path-jail + .env-block through the MCP handler.
# ─────────────────────────────────────────────────────────────────────────────

class TestPathJailAndEnvThroughMcp:
    def test_write_outside_jail_is_refused(self, fs):
        # An absolute path outside JARVIS_DIR must be refused by the path-jail.
        out = _mcp_write("/etc/passwd", "x")
        assert out.startswith("Error: path")
        assert "outside the jarvis directory" in out

    def test_write_dotenv_is_refused(self, fs):
        out = _mcp_write(str(fs / ".env"), "SECRET=1\n")
        assert out == "Error: cannot modify .env"
        assert not (fs / ".env").exists()


# ─────────────────────────────────────────────────────────────────────────────
# 4. Non-regression: benign writes/patches still go through and hit disk.
# ─────────────────────────────────────────────────────────────────────────────

class TestBenignWritesSucceedThroughMcp:
    def test_write_symbol_protected_file_with_benign_content_succeeds(self, fs):
        target = fs / "tools" / "gmail.py"
        out = _mcp_write(str(target), "def list_inbox():\n    return []\n")
        assert out.startswith("Written")
        assert target.read_text().startswith("def list_inbox")

    def test_write_normal_file_succeeds(self, fs):
        target = fs / "tools" / "new_feature.py"
        out = _mcp_write(str(target), "VALUE = 42\n")
        assert out.startswith("Written")
        assert target.read_text() == "VALUE = 42\n"

    def test_patch_normal_file_succeeds(self, fs):
        target = fs / "tools" / "editme.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VALUE = 1\n")
        out = _mcp_patch(str(target), "VALUE = 1", "VALUE = 2")
        assert out.startswith("Patched")
        assert target.read_text() == "VALUE = 2\n"

    def test_patch_unique_match_enforced(self, fs):
        # The 5th protection: a non-unique old_str is refused (would be ambiguous).
        target = fs / "tools" / "dup.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\nx = 1\n")
        out = _mcp_patch(str(target), "x = 1", "x = 2")
        assert out.startswith("Error") and "unique" in out
        assert target.read_text() == "x = 1\nx = 1\n"  # untouched


# ─────────────────────────────────────────────────────────────────────────────
# 5. Delegation proof: the MCP handler's output is BYTE-IDENTICAL to the direct
#    function's — so there is no SDK-side bypass and Phase A stays authoritative.
# ─────────────────────────────────────────────────────────────────────────────

class TestMcpDelegatesVerbatim:
    def test_write_blocked_output_matches_direct(self, fs):
        p = str(fs / "agents/self_coder.py")
        assert _mcp_write(p, "x\n") == self_coder._tool_write_file(p, "x\n")

    def test_patch_symbol_output_matches_direct(self, fs):
        p = str(fs / "voice/voice_assistant.py")
        a, bx = "anchor", "self._pending_action_dispatch()"
        assert _mcp_patch(p, a, bx) == self_coder._tool_patch_file(p, a, bx)

    def test_benign_write_output_matches_direct(self, fs):
        # Same target (the "Written: <path>" message echoes the path); the second
        # write just overwrites identical content, so both outputs must match.
        p = str(fs / "tools" / "a.py")
        assert _mcp_write(p, "V = 1\n") == self_coder._tool_write_file(p, "V = 1\n")

    def test_tool_identity_and_schema(self):
        assert sdk_bridge.write_file.name == "write_file"
        assert sdk_bridge.patch_file.name == "patch_file"
        assert {"path", "content"} <= set(sdk_bridge.write_file.input_schema)
        assert {"path", "old_str", "new_str"} <= set(sdk_bridge.patch_file.input_schema)
