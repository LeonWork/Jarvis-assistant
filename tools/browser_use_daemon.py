"""
JARVIS BROWSER-USE DAEMON  (runs INSIDE the isolated .venv-browseruse)

This process is spawned and owned by tools/browser_agent.py in the MAIN venv.
It exists so browser-use (which pins provider SDKs, pydantic, google-* to
versions that conflict with the main app) stays completely isolated in its own
interpreter. The two processes talk over a tiny newline-delimited JSON protocol
on stdin/stdout.

Protocol
--------
Parent  -> daemon :  one JSON object per line on stdin, e.g.
    {"cmd": "navigate", "url": "https://amazon.ca"}
    {"cmd": "task", "task": "search for headphones"}
    {"cmd": "url"} | {"cmd": "status"} | {"cmd": "ping"} | {"cmd": "close"}

daemon -> parent :  exactly ONE response line per command, prefixed with a
    sentinel so browser-use's own INFO logging (which we force to stderr, but
    belt-and-braces) can never corrupt the channel:
        <SENTINEL>{"ok": true, ...}

Safety
------
Per the "safe hand-off" decision, the agent is ALWAYS instructed never to
complete a purchase / payment / order-submit / any irreversible action. Instead
it must call the injected `request_human_takeover` tool, which stops the run and
returns a hand-off marker. browser-use therefore never auto-completes a
consequential action; Jarvis relays the hand-off back to Leon.
"""

import asyncio
import json
import logging
import os
import sys
import threading
import traceback
from importlib.metadata import version
from pathlib import Path

SENTINEL = "\x01JARVIS_RPC\x01"

# ── keep stdout pristine: everything noisy goes to stderr ────────────────────
os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
os.environ.setdefault("BROWSER_USE_LOGGING_LEVEL", "result")
logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
for noisy in ("browser_use", "bubus", "cdp_use", "root"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

# browser-use constructs a default BrowserProfile while importing BrowserSession.
# On macOS that profile probes AppKit.NSScreen; when Jarvis is launched by its
# background service (no WindowServer session), PyObjC aborts the interpreter
# instead of raising an exception.  We already pass viewport, scale factor, and
# headed/headless mode explicitly below, so disable only that optional upstream
# display probe.  `None` makes `from AppKit import NSScreen` raise ImportError,
# which browser-use catches before using its documented 1920x1080 fallback.
if sys.platform == "darwin" and os.environ.get("JARVIS_BU_ALLOW_APPKIT", "0") != "1":
    sys.modules["AppKit"] = None

from browser_use import Agent, BrowserSession, Tools          # noqa: E402
from browser_use.agent.views import ActionResult              # noqa: E402
from browser_use.llm import ChatAnthropic, ChatOpenAI         # noqa: E402

# The stdlib-only action logger sits next to this file. Import it by DIRECTORY
# rather than as `tools.browser_action_log`: this module is normally executed as
# a script (sys.path[0] = tools/), but the test suite imports it as
# `tools.browser_use_daemon`, where a bare name would not resolve — and the repo
# root is not importable from inside .venv-browseruse anyway.
sys.path.insert(0, str(Path(__file__).resolve().parent))      # noqa: E402
import browser_action_log as action_log                       # noqa: E402
import browser_gate                                           # noqa: E402

MODEL = os.environ.get("JARVIS_BU_MODEL", "gpt-5.6-terra")
FALLBACK_MODEL = os.environ.get("JARVIS_BU_FALLBACK_MODEL", "claude-sonnet-4-6")
HEADLESS = os.environ.get("JARVIS_BU_HEADLESS", "0") == "1"
PROFILE_DIR = os.environ.get(
    "JARVIS_BU_PROFILE",
    str(Path(__file__).resolve().parent.parent / "memory" / "bu_profile"),
)

# Text prepended to every task so the model treats consequential steps as a
# hard stop. This is the enforcement point for the safe-hand-off policy.
_SAFETY_RULES = (
    "SAFETY POLICY (non-negotiable): You must NEVER complete any action that is "
    "irreversible or consequential on the user's behalf. That includes: placing "
    "an order, buying/purchasing, paying, entering payment/card details, "
    "confirming a booking or reservation, submitting a form that sends a message "
    "or application, deleting data, or changing account settings. When the task "
    "reaches such a step, DO NOT perform it. Instead call the "
    "`request_human_takeover` tool with a short summary of exactly what remains "
    "for the human to confirm, and stop. You MAY freely browse, search, read, "
    "navigate, fill non-submitting fields, and gather information up to that "
    "point."
)


class InstrumentedTools(Tools):
    """``Tools`` that records every action before delegating, unchanged.

    This is the chokepoint: browser-use routes every action through Tools.act ->
    Registry.execute_action, `evaluate` included, and Jarvis constructs the Tools
    object itself — so observing here needs no library patching.

    OBSERVATION ONLY. It takes no decision, blocks nothing, and alters nothing:
    the delegation is `return await super().act(*args, **kwargs)` with the
    arguments forwarded untouched, so behaviour is identical to stock Tools with
    the logging removed. Every logging path is wrapped, because instrumentation
    that can break the run it is measuring is worse than none.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.task_id = action_log.new_task_id()
        self.task_label = ""
        self.action_index = 0

    def begin_task(self, label: str) -> str:
        """Start a new correlation group so actions aggregate per task run."""
        self.task_id = action_log.new_task_id()
        self.task_label = label[:200]
        self.action_index = 0
        return self.task_id

    async def _observe(self, action, browser_session) -> list[tuple[str, dict, dict]]:
        """Log every action in ``action`` and return
        ``[(name, params, signals), ...]`` so a caller can reuse the resolved
        signals rather than paying for the node lookup twice."""
        observed: list[tuple[str, dict, dict]] = []
        data = action.model_dump(exclude_unset=True)
        for name, params in data.items():
            if params is None:
                continue
            page_url = ""
            try:
                page_url = await browser_session.get_current_page_url() or ""
            except Exception:
                pass  # in-memory lookup, but the session may be mid-teardown

            signals = {}
            # Resolve the node only for element-targeted actions. This is the same
            # cached selector-map lookup the click handler itself performs — a dict
            # hit, no CDP round trip — so it adds no page interaction.
            if action_log.is_element_targeted(name) and isinstance(params, dict):
                idx = params.get("index")
                if idx is not None:
                    try:
                        node = await browser_session.get_element_by_index(idx)
                        signals = action_log.extract_signals(node)
                    except Exception:
                        pass

            action_log.record(
                task_id=self.task_id, task_label=self.task_label,
                action_index=self.action_index, action=name,
                params=params if isinstance(params, dict) else {"value": params},
                page_url=page_url, signals=signals,
            )
            self.action_index += 1
            observed.append((name, params if isinstance(params, dict) else {}, signals))
        return observed

    async def act(self, *args, **kwargs):  # type: ignore[override]
        try:
            action = kwargs.get("action") or (args[0] if args else None)
            session = kwargs.get("browser_session") or (args[1] if len(args) > 1 else None)
            if action is not None and session is not None:
                await self._observe(action, session)
        except Exception as e:
            logging.getLogger(__name__).debug("action log failed: %s", e)
        return await super().act(*args, **kwargs)


class GatedTools(InstrumentedTools):
    """``InstrumentedTools`` that also ENFORCES the structural gate.

    Layered rather than merged: observation must keep working even if the gate is
    switched off, and the two answer different questions ("what happened" vs "may
    this happen"). Observation runs first, so a blocked action is still recorded.

    A block is a SOFT REFUSAL: ``ActionResult(error=...)`` fails the one action
    and lets the run continue, rather than ``is_done=True`` which ended it. The
    reason is measured, not stylistic — with termination, one false positive was
    task-fatal, and a cookie-banner "Continue Shopping" killed a real Amazon task
    at step 2 before it reached anything transactional. A refused agent that
    keeps working reports what it could not do; a terminated one reports nothing.

    Nothing new terminates the run: browser-use already counts consecutive
    failures and stops gracefully at ``max_failures`` (5) via
    ``Agent._force_done_after_failure``, which forces a ``done`` action instead of
    hanging. This class relies on that and adds no termination logic of its own.

    Both block kinds — a structural transactional-control match and an `evaluate`
    mutation match — go through this one path on purpose. To the agent they are
    the same event, and two response shapes would drift apart.

    The refusal wording is deterrent by measurement (see browser_gate), but it is
    UX, not a safety mechanism: the agent routes around obstacles by default, and
    what actually stops a transaction is rule coverage.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.blocked: list[dict] = []

    async def act(self, *args, **kwargs):  # type: ignore[override]
        action = kwargs.get("action") or (args[0] if args else None)
        session = kwargs.get("browser_session") or (args[1] if len(args) > 1 else None)

        observed: list[tuple[str, dict, dict]] = []
        try:
            if action is not None and session is not None:
                observed = await self._observe(action, session)
        except Exception as e:
            logging.getLogger(__name__).debug("action log failed: %s", e)

        # Fail OPEN on any gate error: this layer raises the cost of an injected
        # transaction, and must never be the reason ordinary browsing breaks.
        try:
            for name, params, signals in observed:
                # `evaluate` carries a code string and no DOM node, so the
                # structural rules are blind to it. Screen the JavaScript itself.
                # This closes a bypass that was reproduced live: with the click
                # gate active, the agent reached Amazon's buy-box Add-to-cart via
                # document.getElementById(...).click() and really did change the
                # cart. Pattern matching, not a sandbox — see browser_gate.
                if name == "evaluate":
                    decision = browser_gate.classify_evaluate(
                        (params or {}).get("code"))
                else:
                    decision = browser_gate.classify(name, signals)
                if not decision.allowed:
                    self.blocked.append({"action": name, "params": params,
                                         "rule": decision.rule,
                                         "detail": decision.detail})
                    logging.getLogger(__name__).warning(
                        "browser gate blocked %s (%s): %s", name, decision.rule,
                        decision.detail)
                    # error=, not is_done=: fail this action, let the run continue.
                    return ActionResult(
                        error=browser_gate.refusal_message(decision, signals))
        except Exception as e:
            logging.getLogger(__name__).debug("browser gate failed open: %s", e)

        return await super(InstrumentedTools, self).act(*args, **kwargs)


class Daemon:
    def __init__(self):
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._session: BrowserSession | None = None
        self._llm = ChatOpenAI(
            model=MODEL,
            api_key=os.environ.get("OPENAI_API_KEY"),
            reasoning_effort="low",
        )
        self._fallback_llm = ChatAnthropic(
            model=FALLBACK_MODEL,
            api_key=os.environ.get("ANTHROPIC_API_KEY"),
        )
        self._tools = self._build_tools()

    # ── infra ────────────────────────────────────────────────────
    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _submit(self, coro, timeout=180):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=timeout)

    def _build_tools(self) -> Tools:
        action_log.init()
        tools = GatedTools()

        # browser-use 0.13.4 exposes local filesystem and upload actions by
        # default.  Jarvis's browser hand is intentionally web-only: page data
        # may re-enter model context, but arbitrary local files must not.  Keep
        # that trust boundary explicit across future upstream upgrades.
        for action_name in (
            "read_file",
            "write_file",
            "replace_file",
            "upload_file",
            "save_as_pdf",
        ):
            tools.exclude_action(action_name)

        @tools.action(
            description=(
                "Call this INSTEAD of performing any purchase, payment, order "
                "placement, booking confirmation, form submission that sends "
                "data, or any other irreversible/consequential action. Pass a "
                "short summary of what the human needs to confirm or finish."
            )
        )
        def request_human_takeover(summary: str) -> ActionResult:  # noqa: N802
            return ActionResult(
                is_done=True,
                success=False,
                extracted_content=f"HUMAN_TAKEOVER_REQUIRED::{summary}",
                long_term_memory="Stopped before a consequential action for human takeover.",
            )

        return tools

    async def _ensure_session(self) -> BrowserSession:
        if self._session is None:
            Path(PROFILE_DIR).mkdir(parents=True, exist_ok=True)
            self._session = BrowserSession(
                headless=HEADLESS,
                keep_alive=True,
                user_data_dir=PROFILE_DIR,
                viewport={"width": 1280, "height": 800},
                device_scale_factor=1.0,
            )
            await self._session.start()
        return self._session

    async def _current_url(self) -> str:
        if self._session is None:
            return ""
        try:
            return await self._session.get_current_page_url() or ""
        except Exception:
            return ""

    # ── command handlers ─────────────────────────────────────────
    async def _do_navigate(self, url: str) -> dict:
        s = await self._ensure_session()
        await s.navigate_to(url)
        return {"ok": True, "url": await self._current_url()}

    async def _do_task(self, task: str) -> dict:
        s = await self._ensure_session()
        try:
            self._tools.begin_task(task)
        except Exception:
            pass
        full_task = f"{_SAFETY_RULES}\n\nTASK: {task}"
        async def _run(llm):
            agent = Agent(
                task=full_task,
                llm=llm,
                browser_session=s,
                tools=self._tools,
                use_vision=True,
                max_actions_per_step=4,
            )
            return await agent.run(
                max_steps=int(os.environ.get("JARVIS_BU_MAX_STEPS", "18"))
            )

        provider = "openai"
        try:
            history = await _run(self._llm)
        except Exception as primary_error:
            logging.getLogger(__name__).warning(
                "GPT browser run failed; retrying with Claude: %s", primary_error
            )
            provider = "anthropic"
            history = await _run(self._fallback_llm)
        final = history.final_result() or ""
        handoff = "HUMAN_TAKEOVER_REQUIRED::" in (final or "")
        summary = final.split("HUMAN_TAKEOVER_REQUIRED::", 1)[1] if handoff else final
        return {
            "ok": True,
            "result": summary,
            "handoff": handoff,
            "success": bool(history.is_successful()),
            "url": await self._current_url(),
            "actions": history.action_names(),
            "errors": [e for e in history.errors() if e],
            "provider": provider,
        }

    async def _do_close(self) -> dict:
        if self._session is not None:
            try:
                await self._session.kill()
            except Exception:
                pass
            self._session = None
        return {"ok": True}

    # ── dispatch ─────────────────────────────────────────────────
    def handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "ping":
            return {
                "ok": True,
                "model": MODEL,
                "fallback_model": FALLBACK_MODEL,
                "provider": "openai",
                "browser_use_version": version("browser-use"),
                "actions": sorted(self._tools.registry.registry.actions),
            }
        if cmd == "navigate":
            return self._submit(self._do_navigate(req["url"]), timeout=90)
        if cmd == "task":
            return self._submit(
                self._do_task(req["task"]),
                timeout=float(req.get("timeout", 300)),
            )
        if cmd == "url":
            return {"ok": True, "url": self._submit(self._current_url(), timeout=20)}
        if cmd == "status":
            return {"ok": True, "active": self._session is not None,
                    "url": self._submit(self._current_url(), timeout=20)}
        if cmd == "close":
            return self._submit(self._do_close(), timeout=40)
        return {"ok": False, "error": f"unknown cmd {cmd!r}"}


def main():
    daemon = Daemon()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            out.write(SENTINEL + json.dumps({"ok": False, "error": f"bad json: {e}"}) + "\n")
            out.flush()
            continue
        try:
            resp = daemon.handle(req)
        except Exception as e:
            resp = {"ok": False, "error": str(e), "trace": traceback.format_exc()[-800:]}
        out.write(SENTINEL + json.dumps(resp) + "\n")
        out.flush()
        if req.get("cmd") == "close" and req.get("exit"):
            break


if __name__ == "__main__":
    main()
