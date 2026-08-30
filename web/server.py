#!/usr/bin/env python3
"""
JARVIS WEB SERVER — Phase 5B
Brain + Memory + Mac Agent + Mac Controller + Gmail + Calendar + Web Research
Multi-client sync: web UI and iPhone see all messages simultaneously
Wake word voice assistant running in background
Run: python3 web/server.py
"""

import sys
import os
import asyncio
import tempfile
import threading
import time
import re
from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime, timedelta

import psutil
import httpx
import socket
import subprocess
import signal
from dotenv import load_dotenv

sys.path.append(str(Path(__file__).parent.parent))
load_dotenv(Path(__file__).parent.parent / ".env")

# FIDES turn-taint. Guarded exactly as gmail_calendar / voice_assistant guard it:
# a core-import problem must never break the server. Without it _new_turn()
# returns None and fides_check fails open on a None turn — the documented
# wiring-gap behaviour, identical to how /ws behaved before turns were threaded.
try:
    from core.turn_taint import TurnTaint as _TurnTaint
except Exception:  # pragma: no cover - defensive
    _TurnTaint = None

# Item 21 context drops. Guarded the same way: a drop queue that fails to import
# must degrade to "no drops", never take down the chat surface.
try:
    from core import context_drops
except Exception:  # pragma: no cover - defensive
    class _NoContextDrops:
        @staticmethod
        def attach_to_turn(user_input, turn=None):
            return user_input, []
    context_drops = _NoContextDrops()


def _new_turn():
    """A fresh per-message TurnTaint, or None if the module is unavailable."""
    return _TurnTaint() if _TurnTaint is not None else None


def _free_port_if_stale(port: int = 8000, host: str = "127.0.0.1") -> None:
    """Prevent the launchd KeepAlive crash-loop on `[Errno 48] address already
    in use`. If something is already bound to `port` (typically a stale uvicorn
    worker that hasn't released the socket after a restart), terminate it so the
    new process can bind cleanly instead of crashing and being relaunched in a
    tight loop."""
    # Quick check: is the port actually busy?
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
            return  # port is free — nothing to do
        except OSError:
            pass  # port busy — fall through and reclaim it

    my_pid = os.getpid()
    try:
        out = subprocess.run(
            ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
            capture_output=True, text=True, timeout=10,
        ).stdout
    except Exception as e:
        print(f"⚠️  Could not probe port {port} holders: {e}")
        return

    pids = {int(p) for p in out.split() if p.strip().isdigit()} - {my_pid}
    for pid in pids:
        try:
            print(f"⚠️  Port {port} held by stale PID {pid} — terminating it")
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except Exception as e:
            print(f"⚠️  Failed to terminate PID {pid}: {e}")

    if pids:
        # Give the OS a moment to release the socket before uvicorn binds.
        for _ in range(20):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind((host, port))
                    print(f"✅ Port {port} reclaimed")
                    return
                except OSError:
                    time.sleep(0.25)
        # Last resort: force kill anything still holding it.
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
        time.sleep(0.5)


# Reclaim the port as early as possible so launchd's KeepAlive relaunch does not
# crash-loop on a stale worker still holding the socket.
JARVIS_HOST = os.getenv("JARVIS_HOST", "127.0.0.1").strip() or "127.0.0.1"
_free_port_if_stale(int(os.getenv("JARVIS_PORT", "8000")), host=JARVIS_HOST)

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import json
from tools.mac_capability_doctor import format_summary as format_mac_capability_summary
from tools.mac_capability_doctor import get_report as get_mac_capability_report

# ── Shared-secret auth for non-localhost access ──────────────────────────────
# The server is loopback-only by default. If JARVIS_HOST is deliberately changed
# for the mobile app (jarvis-mobile), non-loopback clients must present
# JARVIS_API_TOKEN, sent as the X-Jarvis-Token header on both HTTP and WebSocket.
# The legacy ?token= query transport was removed 2026-07-20 (see _ws_token).
# Loopback is exempt, so desktop UX is unchanged.
import secrets as _secrets


def _ensure_api_token() -> str:
    tok = os.getenv("JARVIS_API_TOKEN", "").strip()
    if tok and tok not in ("generate_a_random_string_here", "change-this-in-production"):
        return tok
    tok = _secrets.token_urlsafe(32)
    env_path = Path(__file__).parent.parent / ".env"
    try:
        with open(env_path, "a") as f:
            f.write(f"\nJARVIS_API_TOKEN={tok}\n")
        print("[AUTH] Generated JARVIS_API_TOKEN into .env (LAN clients must supply it)")
    except Exception as e:
        print(f"[AUTH] WARNING: could not persist JARVIS_API_TOKEN to .env: {e}")
    os.environ["JARVIS_API_TOKEN"] = tok
    return tok


JARVIS_API_TOKEN = _ensure_api_token()
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _request_authorized(client_host: str, token: str | None) -> bool:
    """Loopback is always allowed; every other client must present the token."""
    if client_host in _LOCAL_HOSTS:
        return True
    return bool(token) and token == JARVIS_API_TOKEN


# ── WebSocket origin allowlist (anti-CSWSH) ──────────────────────────────────
# The loopback exemption above is safe for HTTP but NOT for WebSockets: a browser
# page on ANY website can open ws://localhost:8000/ws, and because that TCP
# connection originates from 127.0.0.1 the loopback exemption would authorize it
# with no token — classic Cross-Site WebSocket Hijacking. Browsers ALWAYS send an
# Origin header on the WS handshake reflecting the page's origin, and JS cannot
# forge it, so we can reliably reject any non-HUD web origin. Native clients (the
# jarvis-mobile React-Native app, curl, python) send no Origin and authenticate
# with the token instead.
_ALLOWED_WS_ORIGINS = {"http://localhost:8000", "http://127.0.0.1:8000"}
# Optional operator extension: comma-separated origins added to the allowlist.
for _o in os.getenv("JARVIS_ALLOWED_WS_ORIGINS", "").split(","):
    _o = _o.strip()
    if _o:
        _ALLOWED_WS_ORIGINS.add(_o)
# Kill-switch: set JARVIS_WS_ORIGIN_CHECK=0 to fall back to the pre-fix behaviour
# (loopback-exempt, no origin check). Present only as an emergency escape hatch.
_WS_ORIGIN_CHECK = os.getenv("JARVIS_WS_ORIGIN_CHECK", "1").strip() != "0"


def _ws_token(websocket) -> str | None:
    """Pull the shared secret off a WebSocket handshake. Header only.

    X-Jarvis-Token is the sole accepted transport. Headers are not written to
    uvicorn's access log and do not survive in URL history or proxy logs, unlike
    a query string — the 2026-07-10 audit found a real token sitting in plaintext
    log lines because of exactly that. React Native supplies it via
    `new WebSocket(url, protocols, {headers})`.

    The legacy `?token=` fallback was removed on 2026-07-20 once jarvis-mobile
    was confirmed connecting over LAN with header auth. Nothing else ever sent
    it: browsers cannot set WebSocket headers at all, but the HUD authenticates
    by loopback + Origin allowlist and sends no token.
    """
    return websocket.headers.get("x-jarvis-token")


def _ws_authorized(client_host: str, origin: str | None, token: str | None) -> bool:
    """Authorize a WebSocket handshake, closing the CSWSH hole in
    _request_authorized. Order of checks:

      1. A valid shared-secret token always authorizes. This is how the native
         mobile app connects; it sends no browser Origin, so it can never be
         caught by the origin gate below.
      2. Token-less connections must be BOTH loopback AND carry either no Origin
         (a non-browser local client) or an allowlisted HUD Origin. A page on any
         other site reaches us over loopback but sends its own (unforgeable)
         Origin, so it is rejected here — this is the CSWSH fix.
    """
    if token and token == JARVIS_API_TOKEN:
        return True
    if _WS_ORIGIN_CHECK and origin is not None and origin not in _ALLOWED_WS_ORIGINS:
        return False
    return _request_authorized(client_host, token)


import logging as _logging


class _TokenRedactingLogFilter(_logging.Filter):
    """Redact `token=<secret>` from uvicorn access/handshake log lines.

    KEPT DELIBERATELY as defence-in-depth, not because anything still sends a
    token in a query string. It was installed when the mobile client used
    `?token=`, which wrote the shared secret verbatim into logs/*.log on every
    request and handshake — turning the logs into a secondary credential store
    (2026-07-10 audit). That transport was removed on 2026-07-20, so today this
    filter should never fire.

    It stays because the cost is a regex over log records and the failure it
    guards against is silent and permanent: any future middleware, debug print,
    or reintroduced query param that puts a token on a log line would recreate
    the leak with no signal. Do not remove it for tidiness.

    Defensive: never raises, always passes the record through.
    """

    _pat = re.compile(r'(token=)[^&\s"\']+')

    def filter(self, record):  # noqa: A003 (logging API name)
        try:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self._pat.sub(r'\1<redacted>', a) if isinstance(a, str) else a
                    for a in record.args
                )
            if isinstance(record.msg, str) and 'token=' in record.msg:
                record.msg = self._pat.sub(r'\1<redacted>', record.msg)
        except Exception:
            pass
        return True


def _install_token_log_redaction() -> None:
    """Attach the redactor to every uvicorn logger. Called from lifespan startup
    so it runs after uvicorn's dictConfig has built the loggers (a filter on a
    logger is applied in Logger.handle, before its handlers emit)."""
    redactor = _TokenRedactingLogFilter()
    for name, lgr in list(_logging.root.manager.loggerDict.items()):
        if name.startswith("uvicorn") and isinstance(lgr, _logging.Logger):
            lgr.addFilter(redactor)
    _logging.getLogger("uvicorn.access").addFilter(redactor)

from core.jarvis import JarvisBrain, SEARCH_TOOL
from core.api_client import call_brain, get_token_stats
from core.conversation_manager import conversation, build_api_messages
from core.intent_classifier import classify_intent
from core.intent_router import init_router_background, semantic_classify, shadow_compare
from voice.voice_assistant import _GAP_PHRASES, _keyword_classify, _should_skip_gap_detector, EXIT_MODE_PHRASES
from core.personality import classify_task_complexity
from agents.mac_agent import MacAgent, route_mac_command
from memory.memory import initialize_database, get_connection
from tools.initiative import (
    initialize_initiative_tables,
    initiative_prompt,
    is_acceptance,
    is_rejection,
    mark_initiative,
    maybe_suggest_initiative,
)
from config.config import (
    BRAIN_MODEL_COMPLEX, BRAIN_MODEL_SIMPLE,
    ENABLE_GMAIL, ENABLE_CALENDAR, ENABLE_RESEARCH,
    MODEL_COMPLEX, MODEL_SIMPLE,
    MORNING_BRIEFING_TIME, MORNING_BRIEFING_ENABLED,
)


def _format_briefing_time(hour: int, minute: int) -> str:
    return f"{hour:02d}:{minute:02d}"


def _parse_briefing_time(command: str) -> str | None:
    lower = command.lower()
    match = re.search(
        r'\b(?:to|at)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b',
        lower,
    )
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    meridiem = match.group(3)
    if minute > 59:
        return None
    if meridiem:
        if hour < 1 or hour > 12:
            return None
        if meridiem == "pm" and hour != 12:
            hour += 12
        if meridiem == "am" and hour == 12:
            hour = 0
    elif hour > 23:
        return None
    return _format_briefing_time(hour, minute)


def _write_config_assignment(name: str, value) -> None:
    import re
    config_path = Path(__file__).parent.parent / "config" / "config.py"
    text = config_path.read_text()
    rendered = repr(value)
    pattern = rf"^{name}\s*=.*$"
    replacement = f"{name} = {rendered}"
    if re.search(pattern, text, flags=re.MULTILINE):
        text = re.sub(pattern, replacement, text, flags=re.MULTILINE)
    else:
        text += f"\n{replacement}\n"
    config_path.write_text(text)


def _handle_briefing_command(command: str) -> str | None:
    global MORNING_BRIEFING_TIME, MORNING_BRIEFING_ENABLED
    import config.config as cfg
    lower = command.lower()
    if "briefing" not in lower:
        return None
    if "set" in lower and "time" in lower:
        parsed = _parse_briefing_time(command)
        if not parsed:
            return "Tell me the briefing time like 'set briefing time to 7am'."
        MORNING_BRIEFING_TIME = parsed
        cfg.MORNING_BRIEFING_TIME = parsed
        _write_config_assignment("MORNING_BRIEFING_TIME", parsed)
        return f"Morning briefing time set to {parsed} Calgary time."
    if any(p in lower for p in ["turn off", "disable", "stop"]):
        MORNING_BRIEFING_ENABLED = False
        cfg.MORNING_BRIEFING_ENABLED = False
        _write_config_assignment("MORNING_BRIEFING_ENABLED", False)
        return "Morning briefing auto-fire is off."
    if any(p in lower for p in ["turn on", "enable"]):
        MORNING_BRIEFING_ENABLED = True
        cfg.MORNING_BRIEFING_ENABLED = True
        _write_config_assignment("MORNING_BRIEFING_ENABLED", True)
        return f"Morning briefing auto-fire is on for {MORNING_BRIEFING_TIME} Calgary time."
    if "daily briefing" in lower:
        return (
            f"Morning briefing auto-fire is "
            f"{'on' if MORNING_BRIEFING_ENABLED else 'off'} for "
            f"{MORNING_BRIEFING_TIME} Calgary time."
        )
    if "morning briefing" in lower:
        return _build_briefing()
    return None


def _build_briefing() -> str:
    """Assemble the full briefing: weather + today's calendar + inbox + money move."""
    parts = []
    if research:
        try:
            parts.append(f"WEATHER:\n{research.get_weather()}")
        except Exception:
            pass
    if calendar:
        try:
            parts.append(f"TODAY:\n{calendar.get_todays_events()}")
        except Exception:
            pass
    if gmail:
        try:
            parts.append(f"INBOX:\n{gmail.summarize_inbox()}")
        except Exception:
            pass
    if mission_manager:
        try:
            parts.append(f"MONEY MOVE:\n{mission_manager.daily_money_move()}")
        except Exception:
            pass
    if not parts:
        return "I couldn't assemble the briefing — no data sources responded."
    return "Good morning Leon. Here's your briefing.\n\n" + "\n\n".join(parts)

# ── Initialize all systems ───────────────────────────────────
initialize_database()
initialize_initiative_tables()
brain = JarvisBrain()
mac = MacAgent()

gmail = None
calendar = None
research = None
mac_controller = None
mission_manager = None

if ENABLE_GMAIL or ENABLE_CALENDAR:
    try:
        from tools.gmail_calendar import JarvisGmail, JarvisCalendar, route_gmail_calendar_command
        if ENABLE_GMAIL:
            gmail = JarvisGmail()
        if ENABLE_CALENDAR:
            calendar = JarvisCalendar()
        print("✅ Gmail + Calendar loaded")
    except Exception as e:
        print(f"⚠️  Gmail/Calendar error: {e}")

try:
    from agents.mac_controller import MacController, route_mac_control_command
    mac_controller = MacController()
    print("✅ Mac controller loaded")
except Exception as e:
    print(f"⚠️  Mac controller error: {e}")

# Unified control agent — catch-all do(goal) loop over every Mac-control verb.
# Runs for action requests that no fast keyword route handled, so new tasks work
# without writing a new route_*_command(). Reuses the singletons above.
control_agent = None
try:
    from agents.control_agent import ControlAgent
    control_agent = ControlAgent(mac=mac, mac_controller=mac_controller)
    print("✅ Control agent loaded")
except Exception as e:
    print(f"⚠️  Control agent error: {e}")

screen_watcher = None
try:
    from tools.screen_watcher import ScreenWatcher
    screen_watcher = ScreenWatcher(
        mac_controller=mac_controller,
        voice_ui_emit=None,  # set after voice_ui_emit is defined
    )
    print("✅ Screen watcher initialized (starts in lifespan)")
except Exception as e:
    print(f"⚠️  ScreenWatcher error: {e}")

mac_automations = None
try:
    from tools.mac_automations import MacAutomationEngine
    mac_automations = MacAutomationEngine(mac_controller=mac_controller)
    print("✅ Mac automation engine loaded")
except Exception as e:
    print(f"⚠️  Mac automation engine error: {e}")

spotify = None
try:
    from tools.spotify import JarvisSpotify, route_spotify_command
    spotify = JarvisSpotify()
    if spotify.connected:
        print("✅ Spotify API connected")
    else:
        spotify = None
        print("⚠️  Spotify API: run server once to authenticate")
except Exception as e:
    print(f"⚠️  Spotify error: {e}")

workspace_launcher = None
try:
    from tools.workspaces import WorkspaceLauncher, route_workspace_command
    workspace_launcher = WorkspaceLauncher()
    if spotify:
        workspace_launcher.set_spotify(spotify)
    print("✅ Workspace launcher loaded")
except Exception as e:
    print(f"⚠️  Workspace error: {e}")

try:
    from tools.phrase_learner import (
        initialize_phrase_tables,
        log_phrase,
        resolve_learned_phrase,
        route_phrase_command,
        get_pending_suggestion,
    )
    initialize_phrase_tables()
    print("✅ Phrase learner ready")
except Exception as e:
    print(f"⚠️  Phrase learner error: {e}")
    def log_phrase(*_): pass
    def resolve_learned_phrase(_): return None
    def route_phrase_command(_): return None
    def get_pending_suggestion(): return None

if ENABLE_RESEARCH:
    try:
        from tools.research import JarvisResearch, route_research_command
        research = JarvisResearch()
        brain.set_research(research)
        print("✅ Research module loaded")
    except Exception as e:
        print(f"⚠️  Research error: {e}")

try:
    from tools.missions import MissionManager, route_mission_command
    mission_manager = MissionManager(research=research)
    print("✅ Mission manager loaded")
except Exception as e:
    print(f"⚠️  Mission manager error: {e}")
    def route_mission_command(_, __): return None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Capture the running loop so the voice thread can push messages to UI clients.
    global MAIN_LOOP
    MAIN_LOOP = asyncio.get_running_loop()

    # Stop the shared-secret token (passed as ?token= by the mobile client) from
    # being written to logs/*.log on every request/handshake.
    _install_token_log_redaction()

    # Warm the semantic intent router off-thread (~2s model load) so the first
    # non-keyword command doesn't pay the cold-start; until ready it returns
    # None and routing behaves exactly as before.
    init_router_background()

    # Run the permission checks from inside the real launchd-hosted process.
    # macOS privacy grants are process-identity-specific, so a Terminal-side
    # check is not authoritative for Jarvis.  This is read-only and never opens
    # a consent prompt.
    try:
        mac_report = await asyncio.to_thread(get_mac_capability_report, refresh=True)
        print("\n" + format_mac_capability_summary(mac_report))
    except Exception as e:
        print(f"⚠️  Mac capability doctor failed: {e}")

    def _run_voice():
        global _va_instance
        try:
            from voice.voice_assistant import VoiceAssistant
            va = VoiceAssistant(control_agent=control_agent)
            va.ui_emit = voice_ui_emit          # mirror spoken turns to the UI
            va.ui_state = voice_state_emit      # mirror voice/VAD state to the orb
            if getattr(va, "speaker", None) is not None:
                va.speaker.state_callback = voice_state_emit  # speaking/idle transitions
            va.server_set_mode = set_jarvis_mode  # expose mode setter to voice pipeline
            # Override workflow notify so web-triggered workflows also push to UI clients
            if va.workflow_engine:
                def _server_wf_notify(text: str):
                    voice_ui_emit("jarvis", text)
                va.workflow_engine.notify_fn = _server_wf_notify
                try:
                    va.workflow_engine.save_workflow(
                        "test_notify", "Notification test",
                        "manual", None,
                        [{"type": "notify", "message": "Workflow test complete"}],
                    )
                except Exception:
                    pass
            _va_instance = va                   # expose so chat handler can suppress listener
            # Launch DBOS here, exactly once, now that the app is fully wired
            # (notify_fn rebound above, _va_instance set). Construction of
            # WorkflowEngine is deliberately inert — see launch_dbos()'s
            # docstring — so this is the ONLY place DBOS may be launched. Must
            # happen before the workflow scheduler starts (below) since DBOS
            # auto-recovers + dispatches pending workflows immediately at
            # launch, and a recovered step must hit the real notify path, not
            # a half-initialized one.
            if va.workflow_engine and getattr(va.workflow_engine, "mode", None) == "dbos":
                try:
                    va.workflow_engine.launch_dbos()
                except Exception as e:
                    print(f"⚠️  DBOS launch error: {e}")
            # Share the voice assistant's already-initialized screen drivers with the
            # unified control agent so both paths use ONE Computer Use / accessibility
            # instance (consistent resume/cancel state), instead of each lazily making
            # its own. Reconciles PR #2's ComputerUseControl with the control agent.
            if control_agent is not None:
                if getattr(va, "vision_control", None) is not None:
                    control_agent.vision = va.vision_control
                if getattr(va, "accessibility_control", None) is not None:
                    control_agent.accessibility = va.accessibility_control
            va.start()
        except Exception as e:
            print(f"⚠️  Voice assistant error: {e}")

    threading.Thread(target=_run_voice, daemon=True).start()
    print("🎙️  Voice assistant started in background")

    try:
        from tools.imessage import _scheduler_loop
        threading.Thread(target=_scheduler_loop, daemon=True).start()
        print("✅ iMessage scheduler started")
    except Exception as e:
        print(f"⚠️  iMessage scheduler error: {e}")

    # Wait briefly for voice assistant to initialize before starting monitors
    def _start_monitors():
        import time as _t
        _t.sleep(5)
        try:
            from tools.monitors import ProactiveMonitor
            monitor = ProactiveMonitor(
                notify_fn=voice_ui_emit,
                gmail=gmail,
                calendar=calendar,
            )
            monitor.start_all()
        except Exception as e:
            print(f"⚠️  Monitors error: {e}")

    threading.Thread(target=_start_monitors, daemon=True).start()
    print("🔍 Proactive monitors starting...")

    if screen_watcher:
        screen_watcher.voice_ui_emit = voice_ui_emit
        screen_watcher.start()
        if _va_instance:
            screen_watcher.speaker = _va_instance.speaker

        # Activate proactive background agent — surfaces terminal errors and
        # stuck states to the user via the chat broadcast channel.
        def _proactive_broadcast(msg: str):
            if _ws_loop:
                import asyncio
                asyncio.run_coroutine_threadsafe(
                    broadcast({"type": "message", "role": "jarvis",
                               "content": msg, "source": "proactive",
                               "timestamp": datetime.now().strftime("%I:%M %p")}),
                    _ws_loop,
                )
        screen_watcher.enable_proactive_agent(_proactive_broadcast, _va_instance)
        print("✅ Screen watcher started (proactive agent enabled)")

    def _start_workflow_scheduler():
        import time as _t
        _t.sleep(6)
        try:
            from tools.workflows import WorkflowScheduler
            va = _va_instance
            if va and va.workflow_engine:
                sched = WorkflowScheduler(va.workflow_engine)
                sched.start()
            else:
                print("⚠️  Workflow scheduler: workflow engine not ready")
        except Exception as e:
            print(f"⚠️  Workflow scheduler error: {e}")

    threading.Thread(target=_start_workflow_scheduler, daemon=True).start()
    print("⏰ Workflow scheduler starting...")

    # Proactive voice alert engine — Jarvis speaks up unprompted (calendar,
    # email, system, weather, and the morning briefing). Runs as a background
    # asyncio task on the main loop; cancelled cleanly on shutdown.
    proactive_task = None
    try:
        from core.proactive_alerts import start_monitor_loop

        async def _proactive_runner():
            await asyncio.sleep(8)  # let the voice assistant finish booting
            await start_monitor_loop(get_va=lambda: _va_instance, interval=60)

        proactive_task = asyncio.create_task(_proactive_runner())
        print("🔔 Proactive alert engine scheduled")
    except Exception as e:
        print(f"⚠️  Proactive alert engine failed to start: {e}")

    # Ambient context engine — always-on situational awareness (frontmost app,
    # window, meeting state) refreshed every 15s; Vision only on app changes.
    ambient_task = None
    try:
        import core.ambient_context as ambient_context

        async def _ambient_runner():
            await asyncio.sleep(8)  # let the voice assistant finish booting
            await ambient_context.start_background_loop(
                get_va=lambda: _va_instance, interval=15,
            )

        ambient_task = asyncio.create_task(_ambient_runner())
        print("🛰️  Ambient context engine scheduled")
    except Exception as e:
        print(f"⚠️  Ambient context engine failed to start: {e}")

    # Editor context engine — deep VS Code / Cursor awareness (live file content,
    # error/diagnostic state, test results). No-ops unless an editor is frontmost.
    editor_task = None
    try:
        import core.editor_context as editor_context

        async def _editor_runner():
            await asyncio.sleep(8)  # let the voice assistant finish booting
            await editor_context.start_background_loop(
                get_va=lambda: _va_instance, interval=10,
            )

        editor_task = asyncio.create_task(_editor_runner())
        print("🧑‍💻 Editor context engine scheduled")
    except Exception as e:
        print(f"⚠️  Editor context engine failed to start: {e}")

    # API-error monitor — log-only reader that surfaces new api_errors rows so the
    # table is no longer writes-only. No get_va: needs no voice assistant.
    api_error_task = None
    try:
        import core.api_error_monitor as api_error_monitor

        async def _api_error_runner():
            await api_error_monitor.start_monitor_loop(interval=300)

        api_error_task = asyncio.create_task(_api_error_runner())
        print("🩺 API-error monitor scheduled")
    except Exception as e:
        print(f"⚠️  API-error monitor failed to start: {e}")

    yield

    for _task in (proactive_task, ambient_task, editor_task, api_error_task):
        if _task is not None:
            _task.cancel()
            try:
                await _task
            except (asyncio.CancelledError, Exception):
                pass

    # Cleanly destroy DBOS (dbos mode only) so its background threads/system-db
    # connection don't linger past server shutdown.
    try:
        eng = getattr(_va_instance, "workflow_engine", None)
        if eng is not None and getattr(eng, "mode", None) == "dbos" and eng._dbos:
            eng._dbos.shutdown()
    except Exception as e:
        print(f"[DBOS] shutdown error: {e}")


app = FastAPI(title="Jarvis", docs_url=None, redoc_url=None, lifespan=lifespan)
print("🔄 Jarvis server loaded — watching for changes")

connected_clients: set[WebSocket] = set()

# Set in lifespan — the asyncio loop the websocket clients live on. The voice
# assistant runs in a separate thread and uses this to schedule broadcasts.
MAIN_LOOP: asyncio.AbstractEventLoop | None = None

# Exposed so websocket_endpoint can suppress the voice pipeline while a chat
# command is in-flight, preventing the AlwaysListener from double-processing.
_va_instance = None

# Deduplication: shared across both pipelines (chat handler + voice_ui_emit).
# Either side updates this when it broadcasts a jarvis response; the other side
# checks it to suppress exact duplicates within 1.5 seconds.
_last_jarvis_broadcast: dict = {"content": "", "t": 0.0}
_last_voice_broadcast: dict = {"content": "", "role": "", "t": 0.0}  # legacy compat

_jarvis_mode: str = "idle"


def set_jarvis_mode(mode: str, context: dict = None):
    global _jarvis_mode
    _jarvis_mode = mode
    if MAIN_LOOP:
        asyncio.run_coroutine_threadsafe(
            broadcast({
                "type": "mode_change",
                "mode": mode,
                "context": context or {},
                "timestamp": datetime.now().strftime("%I:%M %p"),
            }),
            MAIN_LOOP,
        )
    print(f"[DBG MODE] Mode → {mode} {context or ''}")

# ── /api/stats caches ────────────────────────────────────────────────────────
_weather_cache: dict = {"data": None, "t": 0.0}
# Live weather dict shared with tools/research.py — written here after every
# successful Open-Meteo fetch so voice weather answers match the UI widget.
_live_weather: dict = {"temp": None, "feels_like": None, "desc": None, "wind": None, "t": 0.0}
_WEATHER_CODES: dict = {
    0: "Clear", 1: "Cloudy", 2: "Cloudy", 3: "Cloudy",
    45: "Foggy", 48: "Foggy",
    51: "Drizzle", 53: "Drizzle", 55: "Drizzle",
    61: "Rain", 63: "Rain", 65: "Rain",
    71: "Snow", 73: "Snow", 75: "Snow",
    80: "Showers", 81: "Showers", 82: "Showers",
    95: "Thunderstorm",
}
_calendar_stats_cache: dict = {"data": None, "t": 0.0}


async def broadcast(message: dict, exclude: WebSocket | None = None) -> None:
    dead: set[WebSocket] = set()
    for client in connected_clients:
        if client is exclude:
            continue
        try:
            await client.send_json(message)
        except Exception:
            dead.add(client)
    connected_clients.difference_update(dead)


# ── Local conversational tier: streamed reply for the HUD ────────────────────
# A local reply can take 60s+, which as a single delayed `message` reads as a
# hang. Streaming turns that into visible progress: measured time-to-first-token
# is ~1.0s. The HUD appends deltas into one bubble (see runtime.tsx) rather than
# pushing a bubble per chunk.

def _local_convo_active(model: str) -> bool:
    """True when this conversational turn will be served by the local model."""
    from core import api_client
    return api_client._should_use_local_convo(model, stream=True)


def _stream_local_convo(api_msgs: list, system: str, model: str,
                        tools_list: list, research, msg_id: str) -> tuple[str, str]:
    """Blocking: stream a local reply to the HUD, resolving one search round-trip.

    Runs in a worker thread (the stream iteration is blocking), pushing each
    chunk onto the event loop with run_coroutine_threadsafe — the same bridge
    the browser/vision progress path already uses.

    Returns (full_text, model_used).
    """
    from core.api_client import call_local_stream
    from config.config import MODEL_LOCAL_CONVO

    def emit(payload: dict):
        if MAIN_LOOP:
            asyncio.run_coroutine_threadsafe(broadcast(payload), MAIN_LOOP)

    def drain(messages: list, tools: list | None) -> tuple[str, list]:
        _t0 = time.time()
        _first = None
        with call_local_stream(messages=messages, system=system,
                               model=MODEL_LOCAL_CONVO, max_tokens=1024,
                               tools=tools) as stream:
            _opened = time.time() - _t0
            for chunk in stream.text_stream:
                if _first is None:
                    _first = time.time() - _t0
                    print(f"[TIMING local-convo] post-returned={_opened:.2f}s "
                          f"first-chunk={_first:.2f}s msgs={len(messages)} "
                          f"tools={bool(tools)}", flush=True)
                emit({"type": "message_delta", "id": msg_id, "chunk": chunk})
            print(f"[TIMING local-convo] total={time.time()-_t0:.2f}s "
                  f"chars={len(stream.text)}", flush=True)
            return stream.text, list(stream.tool_calls)

    emit({"type": "message_start", "id": msg_id, "role": "jarvis",
          "timestamp": datetime.now().strftime("%I:%M %p")})

    text, tool_calls = drain(api_msgs, tools_list or None)

    # A tool call arrives with no text to stream. Run the search, then stream the
    # SECOND call — so live-data questions stay grounded AND still stream, rather
    # than trading one for the other.
    if tool_calls and research is not None:
        fn = (tool_calls[0] or {}).get("function", {})
        try:
            query = json.loads(fn.get("arguments") or "{}").get("query", "")
        except Exception:
            query = ""
        if query:
            emit({"type": "message_delta", "id": msg_id,
                  "chunk": f"_searching: {query}_\n\n"})
            try:
                results = research.search(query) or "No results found."
            except Exception as e:
                get_brain_logger().exception("local convo search failed")
                results = f"Search unavailable ({type(e).__name__})."
            # Hand the result back as an Anthropic-shaped tool_result block so
            # _to_openai_messages renders it — including the anti-fabrication
            # grounding line, which a hand-rolled string here would bypass.
            followup = [
                *api_msgs,
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "local_search",
                     "name": "search_web", "input": {"query": query}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "local_search",
                     "content": results}]},
            ]
            text, _ = drain(followup, None)

    emit({"type": "message_end", "id": msg_id, "content": text,
          "model": MODEL_LOCAL_CONVO})
    return text, MODEL_LOCAL_CONVO


def voice_ui_emit(role: str, content: str) -> None:
    """Thread-safe bridge: push a spoken command/reply from the voice thread to
    all connected UI clients as a chat message."""
    if MAIN_LOOP is None or not content or not content.strip():
        return

    # Deduplicate against the chat pipeline: if the websocket_endpoint already
    # broadcast the exact same jarvis response within 1.5 s, the AlwaysListener
    # processed the same utterance that the browser SR already sent — drop it.
    if role == "jarvis":
        now = time.time()
        last = _last_jarvis_broadcast
        if last["content"] == content and now - last["t"] < 10.0:
            print(f"[DBG EMIT] Suppressed duplicate voice→jarvis response — {content[:60]!r}")
            return
        last["content"] = content
        last["t"] = now

    message = {
        "type": "message",
        "role": role,
        "content": content,
        "source": "voice",
        "timestamp": datetime.now().strftime("%I:%M %p"),
    }
    try:
        asyncio.run_coroutine_threadsafe(broadcast(message), MAIN_LOOP)
    except Exception as e:
        print(f"⚠️  voice_ui_emit failed: {e}")


def voice_state_emit(state: str, volume: float | None = None) -> None:
    """Thread-safe bridge: push the assistant's live voice/VAD state
    (idle/listening/thinking/speaking) from the voice thread to UI clients so
    the orb animates against real backend state rather than client-side guesses.
    Additive — a pure broadcast, it changes no conversation-loop behaviour."""
    if MAIN_LOOP is None:
        return
    msg: dict = {"type": "voice_state", "state": state}
    if volume is not None:
        msg["volume"] = volume
    try:
        asyncio.run_coroutine_threadsafe(broadcast(msg), MAIN_LOOP)
    except Exception:
        pass


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8000", "http://127.0.0.1:8000"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _http_token_guard(request, call_next):
    """Reject non-localhost HTTP requests without a valid token. Loopback (the
    desktop browser) is exempt. WebSocket auth is enforced separately in
    websocket_endpoint (HTTP middleware does not see WS handshakes)."""
    # /health is an unauthenticated liveness probe (no sensitive data) so the
    # self-coder's post-deploy check — and any external monitor — can reach it
    # without a token, from any host.
    if request.url.path == "/health":
        return await call_next(request)
    host = request.client.host if request.client else ""
    # Header only — the ?token= transport was removed 2026-07-20 (see _ws_token).
    token = request.headers.get("x-jarvis-token")
    if not _request_authorized(host, token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return await call_next(request)

static_path = Path(__file__).parent / "static"
static_path.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_path)), name="static")

# New assistant-ui HUD, served side-by-side at /v2 while the legacy HUD stays at
# /. Built (Vite) into web/frontend/dist with base="/v2/". html=True serves
# index.html at /v2/. If the build is absent the mount is skipped (legacy HUD
# unaffected).
frontend_dist = Path(__file__).parent / "frontend" / "dist"
if frontend_dist.exists():
    app.mount("/v2", StaticFiles(directory=str(frontend_dist), html=True), name="hud_v2")


@app.get("/", response_class=HTMLResponse)
async def root():
    # Cut over to the assistant-ui HUD. Its built index.html references absolute
    # /v2/assets/... URLs, which the /v2 mount serves, so it works unchanged at /.
    # Falls back to the legacy particle-orb HUD if the build is ever missing.
    v2_index = Path(__file__).parent / "frontend" / "dist" / "index.html"
    if v2_index.exists():
        return HTMLResponse(content=v2_index.read_text())
    html_path = Path(__file__).parent / "templates" / "index.html"
    return HTMLResponse(content=html_path.read_text())


@app.get("/health")
async def health():
    """Liveness probe for the self-coder's post-deploy verification.

    Deliberately dependency-free — it touches no globals (gmail / _va_instance /
    screen_watcher), so it returns 200 the moment uvicorn + FastAPI routing are
    up. That's exactly what _deploy_and_verify() needs: "did the process come up
    and start serving?" A heavier check could 500 on a half-initialized
    subsystem and trigger a false rollback.
    """
    return {"status": "ok"}


@app.get("/api/status")
async def get_status():
    va = _va_instance
    muted = bool(
        va is not None
        and hasattr(va, "listener")
        and va.listener is not None
        and getattr(va.listener, "quiet_mode", False)
    )
    mac_report = get_mac_capability_report()
    return {
        "status": "online",
        "user": os.getenv("USER_NAME", "Leon"),
        "time": datetime.now().strftime("%I:%M %p"),
        "date": datetime.now().strftime("%A, %B %d"),
        "gmail": gmail is not None,
        "calendar": calendar is not None,
        "research": research is not None,
        "mac_control": mac_controller is not None,
        "mac_control_ready": mac_report["ready_for_mac_control"],
        "mac_control_blockers": mac_report["summary"]["blocked_critical"],
        "spotify": spotify is not None,
        "muted": muted,
        "mode": _jarvis_mode,
        "screen_app": screen_watcher.get_context().get("app", "") if screen_watcher else "",
        "screen_title": screen_watcher.get_context().get("title", "") if screen_watcher else "",
        "browser": _browser_status(),
    }


@app.get("/api/mac-capabilities")
async def get_mac_capabilities(refresh: bool = False):
    """Read-only capability report for the actual Jarvis server process."""
    return await asyncio.to_thread(get_mac_capability_report, refresh=refresh)


def _browser_status() -> dict:
    """Browser-agent state for the UI (available / active / current URL)."""
    va = _va_instance
    ba = getattr(va, "browser_agent", None) if va else None
    if ba is None:
        return {"available": False, "active": False, "url": ""}
    try:
        return ba.status()
    except Exception:
        return {"available": getattr(ba, "available", False), "active": False, "url": ""}


@app.get("/api/stats")
async def get_stats():
    ts = time.time()
    now = datetime.now()

    # Battery
    bat = psutil.sensors_battery()
    bat_pct = round(bat.percent) if bat else None
    bat_charging = bool(bat.power_plugged) if bat else None

    # CPU + RAM (cpu_percent with interval blocks — run off-thread)
    loop = asyncio.get_event_loop()
    cpu_pct = await loop.run_in_executor(None, lambda: psutil.cpu_percent(interval=0.5))
    mem = psutil.virtual_memory()
    ram_pct = round(mem.percent)
    ram_used = round(mem.used / 1024 ** 3, 1)
    ram_total = round(mem.total / 1024 ** 3, 1)

    # Disk — on macOS user data lives on /System/Volumes/Data
    import platform
    _disk_path = "/System/Volumes/Data" if platform.system() == "Darwin" else "/"
    try:
        disk = psutil.disk_usage(_disk_path)
    except Exception:
        disk = psutil.disk_usage("/")
    disk_pct = round(disk.percent)

    # Weather (10-min cache, fetched async)
    weather_temp = None
    weather_desc = "—"
    if _weather_cache["data"] and ts - _weather_cache["t"] < 600:
        weather_temp = _weather_cache["data"]["temp"]
        weather_desc = _weather_cache["data"]["desc"]
    else:
        try:
            url = (
                "https://api.open-meteo.com/v1/forecast"
                "?latitude=51.0447&longitude=-114.0719"
                "&current=temperature_2m,apparent_temperature,weathercode,windspeed_10m"
                "&temperature_unit=celsius&windspeed_unit=kmh"
                "&timezone=America%2FEdmonton"
            )
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(url)
            wdata = resp.json()
            cur = wdata["current"]
            temp       = round(cur["temperature_2m"])
            feels_like = round(cur["apparent_temperature"])
            wind       = round(cur["windspeed_10m"])
            code       = cur["weathercode"]
            desc       = _WEATHER_CODES.get(code, "Clear")
            _weather_cache["data"] = {"temp": temp, "desc": desc}
            _weather_cache["t"] = ts
            weather_temp = temp
            weather_desc = desc
            # Sync full live data to research module so voice answers match widget.
            _live_weather["temp"]       = temp
            _live_weather["feels_like"] = feels_like
            _live_weather["desc"]       = desc
            _live_weather["wind"]       = wind
            _live_weather["t"]          = ts
            try:
                from tools.research import _live_weather as _rlw
                _rlw["temp"]       = temp
                _rlw["feels_like"] = feels_like
                _rlw["desc"]       = desc
                _rlw["wind"]       = wind
                _rlw["t"]          = ts
            except Exception as _sync_err:
                print(f"⚠️  Could not sync weather to research cache: {_sync_err}")
        except Exception as _fetch_err:
            print(f"⚠️  Open-Meteo fetch failed in /api/stats: {_fetch_err}")
            if _weather_cache["data"]:
                weather_temp = _weather_cache["data"]["temp"]
                weather_desc = _weather_cache["data"]["desc"]

    # Spotify now playing
    sp_track = sp_artist = None
    sp_playing = False
    if spotify and spotify.connected:
        try:
            cur = await loop.run_in_executor(None, spotify.sp.current_playback)
            if cur and cur.get("item"):
                sp_track = cur["item"]["name"]
                sp_artist = cur["item"]["artists"][0]["name"]
                sp_playing = bool(cur.get("is_playing"))
        except Exception:
            pass

    # Next calendar event (5-min cache)
    ev_title = ev_time = ev_today = None
    if calendar:
        if _calendar_stats_cache["data"] and ts - _calendar_stats_cache["t"] < 300:
            ev_title = _calendar_stats_cache["data"]["title"]
            ev_time = _calendar_stats_cache["data"]["time"]
            ev_today = _calendar_stats_cache["data"]["today"]
        else:
            try:
                svc = calendar._get_service()
                if svc:
                    t_min = datetime.utcnow().isoformat() + "Z"
                    t_max = (datetime.utcnow() + timedelta(days=2)).isoformat() + "Z"

                    def _fetch_next():
                        return svc.events().list(
                            calendarId="primary",
                            timeMin=t_min,
                            timeMax=t_max,
                            maxResults=1,
                            singleEvents=True,
                            orderBy="startTime",
                        ).execute()

                    result = await loop.run_in_executor(None, _fetch_next)
                    items = result.get("items", [])
                    if items:
                        ev = items[0]
                        ev_title = ev.get("summary", "Untitled")
                        start_str = ev["start"].get("dateTime", ev["start"].get("date", ""))
                        if "T" in start_str:
                            dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
                            ev_time = dt.strftime("%I:%M %p")
                            ev_today = dt.date() == now.date()
                        else:
                            ev_time = "All day"
                            ev_today = True
            except Exception:
                pass
            _calendar_stats_cache["data"] = {
                "title": ev_title, "time": ev_time, "today": ev_today
            }
            _calendar_stats_cache["t"] = ts

    # Jarvis status
    va = _va_instance
    jstatus = "listening"
    if va and hasattr(va, "speaker") and getattr(va.speaker, "is_speaking", False):
        jstatus = "speaking"

    tok = get_token_stats()
    return {
        "battery_percent": bat_pct,
        "battery_charging": bat_charging,
        "cpu_percent": round(cpu_pct),
        "ram_percent": ram_pct,
        "ram_used_gb": ram_used,
        "ram_total_gb": ram_total,
        "disk_percent": disk_pct,
        "time": now.strftime("%I:%M %p"),
        "date": now.strftime("%A, %B %d"),
        "weather_temp": weather_temp,
        "weather_desc": weather_desc,
        "spotify_track": sp_track,
        "spotify_artist": sp_artist,
        "spotify_playing": sp_playing,
        "next_event_title": ev_title,
        "next_event_time": ev_time,
        "next_event_today": ev_today,
        "jarvis_status": jstatus,
        "session_tokens": tok["input"] + tok["output"],
        "session_cost": round(tok["cost"], 4),
        "last_call_tokens": tok["last_call"],
        "cache_read_tokens": tok.get("cache_read", 0),
        "cache_write_tokens": tok.get("cache_write", 0),
    }


@app.get("/api/automations")
async def get_automations():
    if not mac_automations:
        return {"automations": [], "layouts": []}
    return {
        "automations": mac_automations.list_automations(),
        "layouts": mac_automations.list_layouts(),
    }


@app.get("/api/business")
async def get_business_dashboard():
    if not mission_manager:
        return {
            "missions": [],
            "tasks": [],
            "opportunities": [],
            "domains": [],
            "next_move": "Mission manager not available.",
        }
    return mission_manager.dashboard()


@app.get("/api/browser")
async def get_browser_activity():
    """Browser-agent status + recent action history for the UI panel."""
    status = _browser_status()
    history = []
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT action, detail, url, created_at FROM browser_history "
            "ORDER BY id DESC LIMIT 12"
        ).fetchall()
        conn.close()
        history = [dict(r) for r in rows]
    except Exception:
        pass
    return {"status": status, "history": history}


def _approval_summary(payload: dict) -> str:
    """Short human description of what a pending approval will do, from its
    kind-specific payload. Best-effort; used for display only."""
    p = payload or {}
    for key in ("summary", "message", "body", "text", "recipient", "to",
                "contact", "subject", "target", "app", "query", "url", "title"):
        if p.get(key):
            return str(p[key])[:140]
    if p:
        return ", ".join(f"{k}={v}" for k, v in list(p.items())[:3])[:140]
    return ""


def _approval_details(payload: dict) -> dict:
    """Structured recipient/body for message-send kinds, so the HUD card can show
    BOTH (the flat _approval_summary shows only whichever key it hits first — you
    could be one tap from sending a message whose body you never saw). Returns
    {to, body} with None for whichever a non-message kind lacks; the card falls
    back to `summary` when both are absent."""
    p = payload or {}
    to = next((p[k] for k in ("recipient", "to", "contact") if p.get(k)), None)
    body = next((p[k] for k in ("message", "body", "text") if p.get(k)), None)
    return {
        "to": str(to)[:80] if to else None,
        "body": str(body)[:280] if body else None,
    }


@app.get("/api/approvals")
async def get_approvals():
    """READ-ONLY view of the approval store for the HUD's pending panel.

    Surfaces every armed pending action — its kind, time remaining, and the
    exact confirmation phrase the user must say. This endpoint NEVER writes: it
    does not stage, resolve, or otherwise touch the gate. Approval/denial still
    happens by voice exactly as before.
    """
    try:
        from tools.approval_store import get_pending
        rows = get_pending()
    except Exception:
        return {"pending": []}
    now = time.time()
    out = []
    for r in rows:
        try:
            payload = json.loads(r["payload"]) if r["payload"] else {}
        except Exception:
            payload = {}
        try:
            phrases = json.loads(r["confirm_phrases"]) if r["confirm_phrases"] else []
        except Exception:
            phrases = []
        try:
            cancels = json.loads(r["cancel_phrases"]) if r["cancel_phrases"] else []
        except Exception:
            cancels = []
        out.append({
            "id": r["id"],
            "kind": r["kind"],
            "summary": _approval_summary(payload),
            "details": _approval_details(payload),
            # The card's approve/deny buttons replay these exact phrases over /ws,
            # hitting the same voice-gate path a typed/spoken confirm does — so the
            # button resolves AND executes with zero gate-logic duplicated here.
            "confirm_phrase": phrases[0] if phrases else "",
            "cancel_phrase": cancels[0] if cancels else "",
            "ttl_seconds": max(0, round(r["expires_at"] - now)),
            "turns_left": max(0, r["max_turns"] - r["turn_count"]),
        })
    return {"pending": out}


_agenda_cache: dict = {"data": None, "t": 0.0}


@app.get("/api/agenda")
async def get_agenda():
    """All of today's calendar events as structured items for the TODAY panel.
    Mirrors the next-event fetch in /api/stats but returns the whole day. Uses
    the server's local timezone (Calgary) for the day boundary so 'today' lines
    up with the user's day, not UTC. 5-minute cache."""
    ts = time.time()
    if _agenda_cache["data"] is not None and ts - _agenda_cache["t"] < 300:
        return {"events": _agenda_cache["data"]}

    events: list[dict] = []
    if calendar:
        try:
            svc = calendar._get_service()
            if svc:
                now_local = datetime.now().astimezone()
                start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
                end = now_local.replace(hour=23, minute=59, second=59, microsecond=0)

                def _fetch_today():
                    return svc.events().list(
                        calendarId="primary",
                        timeMin=start.isoformat(),
                        timeMax=end.isoformat(),
                        singleEvents=True,
                        orderBy="startTime",
                    ).execute()

                loop = asyncio.get_event_loop()
                result = await loop.run_in_executor(None, _fetch_today)
                for ev in result.get("items", []):
                    start_str = ev["start"].get("dateTime", ev["start"].get("date", ""))
                    if "T" in start_str:
                        dt = datetime.fromisoformat(start_str.replace("Z", "+00:00")).astimezone()
                        time_str = dt.strftime("%I:%M %p").lstrip("0")
                        all_day = False
                    else:
                        time_str = "All day"
                        all_day = True
                    events.append({
                        "time": time_str,
                        "title": ev.get("summary", "Untitled"),
                        "location": ev.get("location", ""),
                        "all_day": all_day,
                    })
        except Exception as e:
            print(f"⚠️  /api/agenda fetch failed: {e}")

    _agenda_cache["data"] = events
    _agenda_cache["t"] = ts
    return {"events": events}


# ── Whisper transcription (used by iPhone voice input) ──────
_whisper_model = None


def _get_whisper():
    global _whisper_model
    if _whisper_model is None:
        import whisper
        print("🎤 Loading Whisper model (base)...")
        _whisper_model = whisper.load_model("tiny.en")
        print("✅ Whisper ready")
    return _whisper_model


@app.post("/api/transcribe")
async def transcribe_audio(file: UploadFile = File(...)):
    contents = await file.read()
    suffix = Path(file.filename or "audio.wav").suffix or ".wav"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(contents)
        tmp_path = tmp.name
    try:
        model = _get_whisper()
        result = model.transcribe(tmp_path, language="en")
        text = result["text"].strip()
        print(f"📝 Transcribed: {text!r}")
        return {"text": text}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})
    finally:
        os.unlink(tmp_path)


@app.get("/api/screen/snapshot")
async def screen_snapshot():
    """
    Return the current Mac screen as a JPEG for the mobile remote-control view.
    Resolution is scaled to 50% to keep payload ~80-120 KB.

    AUTH: enforced by the _http_token_guard middleware, which gates every path
    except /health — a non-loopback caller must present a valid X-Jarvis-Token
    header. This route carried its own `token` query param and
    _request_authorized() call until 2026-07-20, but passed host="127.0.0.1" as
    a *literal*, so the loopback exemption made that check pass unconditionally:
    it could never reject anything, whatever token was supplied. Removed rather
    than repaired, because a second copy of the middleware's own predicate can
    only agree with it or silently drift from it — and a check that reads like
    auth while doing nothing is worse than no check, since a future caller will
    trust it. The `token` query param went with it: query-string auth was
    removed from the middleware the same day, so it could not have worked.
    """
    from fastapi.responses import Response as _Resp

    import subprocess, tempfile, os
    from PIL import Image
    import io

    tmp = tempfile.mktemp(suffix=".png")
    try:
        subprocess.run(["/usr/sbin/screencapture", "-x", "-C", tmp],
                       check=True, timeout=15)
        with Image.open(tmp) as img:
            w, h = img.size
            img = img.resize((w // 2, h // 2), Image.LANCZOS)
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=70)
            jpeg_bytes = buf.getvalue()
        return _Resp(content=jpeg_bytes, media_type="image/jpeg",
                     headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


@app.websocket("/ws/screen")
async def screen_stream_endpoint(websocket: WebSocket):
    """
    Streams JPEG frames of the Mac screen over WebSocket for mobile remote view.
    The client sends {"fps": 2} to set the refresh rate (max 5 fps).
    Any text message is forwarded to the main VA pipeline as a command, so the
    mobile remote can both see and control the Mac from one connection.
    """
    import asyncio, subprocess, tempfile, os
    from PIL import Image
    import io

    host = websocket.client.host if websocket.client else ""
    if not _ws_authorized(host, websocket.headers.get("origin"), _ws_token(websocket)):
        print(f"🚫 Rejected unauthorized /ws/screen connection from {host!r} origin={websocket.headers.get('origin')!r}")
        await websocket.close(code=1008)
        return
    await websocket.accept()

    fps = 2
    interval = 1.0 / fps

    async def capture_frame() -> bytes:
        tmp = tempfile.mktemp(suffix=".png")
        try:
            await asyncio.to_thread(
                subprocess.run,
                ["/usr/sbin/screencapture", "-x", "-C", tmp],
                check=True, timeout=15,
            )
            with Image.open(tmp) as img:
                w, h = img.size
                img = img.resize((w // 2, h // 2), Image.LANCZOS)
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=65)
                return buf.getvalue()
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    send_frames = True

    async def frame_sender():
        nonlocal interval
        while send_frames:
            try:
                frame = await capture_frame()
                await websocket.send_bytes(frame)
            except Exception:
                break
            await asyncio.sleep(interval)

    frame_task = asyncio.create_task(frame_sender())
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                msg = {"type": "command", "message": raw}

            if msg.get("type") == "fps":
                new_fps = max(1, min(5, int(msg.get("value", 2))))
                interval = 1.0 / new_fps
            elif msg.get("type") == "command" and _va_instance:
                # Route command through the main VA pipeline asynchronously
                cmd = msg.get("message", "").strip()
                if cmd and _ws_loop:
                    asyncio.run_coroutine_threadsafe(
                        broadcast({"type": "message", "role": "user",
                                   "content": cmd, "source": "remote_screen"}),
                        _ws_loop,
                    )
                    import concurrent.futures
                    loop = asyncio.get_event_loop()
                    result = await loop.run_in_executor(
                        None, _va_instance.handle_command, cmd
                    )
                    await websocket.send_json({
                        "type": "response", "content": result,
                        "timestamp": datetime.now().strftime("%I:%M %p"),
                    })
    except WebSocketDisconnect:
        pass
    finally:
        send_frames = False
        frame_task.cancel()


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # Non-loopback clients (e.g. the mobile app, or anyone else on the LAN) must
    # present JARVIS_API_TOKEN in the X-Jarvis-Token header (see _ws_token).
    # Loopback browser is exempt.
    host = websocket.client.host if websocket.client else ""
    if not _ws_authorized(host, websocket.headers.get("origin"), _ws_token(websocket)):
        print(f"🚫 Rejected unauthorized /ws connection from {host!r} origin={websocket.headers.get('origin')!r}")
        await websocket.close(code=1008)
        return
    await websocket.accept()
    connected_clients.add(websocket)
    print(f"🌐 Client connected — {len(connected_clients)} total")

    user_name = os.getenv("USER_NAME", "Leon")
    await websocket.send_json({
        "type": "message",
        "role": "jarvis",
        "initial": True,    # browser suppresses duplicates of this on reconnect
        "content": f"Good to have you back, {user_name}. Systems online. What do you need?",
        "timestamp": datetime.now().strftime("%I:%M %p")
    })

    # Per-connection slot for a control-agent risky action awaiting the user's yes/no.
    # Holds the original goal; on an affirmative reply we re-run do(approve_risky=True).
    pending_control_goal = None

    try:
        while True:
            data = await websocket.receive_text()
            payload = json.loads(data)

            # ── Control messages (not chat commands) ─────────────
            if payload.get("type") == "mute_toggle":
                va = _va_instance
                if va is not None and hasattr(va, "listener") and va.listener is not None:
                    new_state = not va.listener.quiet_mode
                    va.listener.quiet_mode = new_state
                    va.listener.ui_muted   = new_state
                else:
                    new_state = False
                await websocket.send_json({"type": "mute_state", "muted": new_state})
                continue

            user_input = payload.get("message", "").strip()

            if not user_input:
                continue

            # FIDES turn boundary for the /ws surface: one received message = one
            # turn. Deliberately a LOCAL threaded by parameter, never state on the
            # shared _va_instance — connected_clients is a set (concurrent
            # clients), dispatch hops through run_in_executor's thread pool, and
            # the voice listener plus the monitor/proactive threads use the same
            # VoiceAssistant. An attribute would let two live turns share one slot.
            # contextvars are not an option either: verified that a ContextVar set
            # on the event loop is NOT visible inside run_in_executor (3.13.7).
            turn = _new_turn()

            # ── Context drops (Item 21): claim anything the user dropped from the
            # menu bar since the last turn. Claimed at the boundary so the FIDES
            # taint is set BEFORE any tool can dispatch — a drop is untrusted
            # desktop intake, same as a Gmail body.
            #
            # The payload deliberately does NOT join user_input: it would then be
            # classified as part of the command (observed live — a dropped web
            # selection was misrouted to a contact lookup). It is attached to the
            # model's messages further down, and restaged if this turn never gets
            # there.
            try:
                claimed_drops = context_drops.claim_for_turn(turn)
                if claimed_drops:
                    print(f"[ContextDrop] claimed {len(claimed_drops)} drop(s) for this turn")
            except Exception:
                claimed_drops = []
                get_brain_logger().exception("context drop claim failed")

            # ── Explicit mode exit (learning/business/mission/focus → idle) ──
            # BEFORE the mute gate, so it isn't dropped while focus has ui_muted
            # set, and BEFORE routing, so "exit business mode" doesn't re-enter
            # the mode it's leaving. Shares VA._handle_exit_mode with the voice
            # path (clears DND/quiet/ui_muted + cancels any focus timer).
            if (_va_instance is not None
                    and any(p in user_input.lower() for p in EXIT_MODE_PHRASES)):
                exit_r = _va_instance._handle_exit_mode()
                await websocket.send_json({"type": "mute_state", "muted": False})
                await broadcast({
                    "type": "message",
                    "role": "jarvis",
                    "content": exit_r,
                    "source": "chat",
                    "timestamp": datetime.now().strftime("%I:%M %p"),
                    "model": "mode",
                })
                continue

            # ── Mute gate: drop chat commands while UI mute is active ─
            lower_for_mute = user_input.lower()
            focus_stop = (
                "focus" in lower_for_mute
                and any(p in lower_for_mute for p in ["stop", "cancel", "end"])
            )
            if (_va_instance is not None
                    and getattr(_va_instance.listener, 'ui_muted', False)):
                if focus_stop:
                    focus_r = _va_instance._handle_focus(user_input)
                    await websocket.send_json({
                        "type": "message",
                        "role": "jarvis",
                        "content": focus_r,
                        "source": "chat",
                        "timestamp": datetime.now().strftime("%I:%M %p"),
                        "model": "focus",
                    })
                    continue
                await websocket.send_json({
                    "type": "mute_state",
                    "muted": True,
                    "content": "Muted."
                })
                continue

            # Suppress the AlwaysListener from also processing this text for 3 s.
            # When the user uses the orb (browser SR), the mic audio was ALSO
            # heard by the AlwaysListener. Flagging it here prevents a double
            # response (one from this chat handler, one from the voice pipeline).
            va = _va_instance
            if va is not None and hasattr(va, "listener") and va.listener is not None:
                va.listener._chat_suppress_until = time.time() + 3.0
                print(f"[DBG WS] AlwaysListener suppressed for 3 s (chat command in-flight)")

            await broadcast({
                "type": "message",
                "role": "user",
                "content": user_input,
                "source": "chat",
                "timestamp": datetime.now().strftime("%I:%M %p"),
            }, exclude=websocket)

            await broadcast({"type": "typing", "active": True})

            response = None
            model_used = None
            raw_action_result = None
            thread_card_emitted = False  # True once an iMessage card is broadcast here

            try:
                va = _va_instance
                # ── "What's pending?" query (read-only; before the gate) ──────
                # Answer a bare status question directly from the approval store
                # so it isn't swallowed by the gate as an unrelated turn.
                if (va is not None and hasattr(va, "_is_pending_query")
                        and va._is_pending_query(user_input.lower())):
                    readout = va._pending_status_readout()
                    conversation.add_user_message(user_input)
                    conversation.add_assistant_message(readout)
                    _last_jarvis_broadcast["content"] = readout
                    _last_jarvis_broadcast["t"] = time.time()
                    await broadcast({
                        "type": "message",
                        "role": "jarvis",
                        "content": readout,
                        "source": "chat",
                        "timestamp": datetime.now().strftime("%I:%M %p"),
                        "model": "approval_store",
                    })
                    await broadcast({"type": "typing", "active": False})
                    continue

                # ── "What was approved?" history query (read-only) ────────────
                if (va is not None and hasattr(va, "_is_history_query")
                        and va._is_history_query(user_input.lower())):
                    readout = va._approval_history_readout(user_input.lower())
                    conversation.add_user_message(user_input)
                    conversation.add_assistant_message(readout)
                    _last_jarvis_broadcast["content"] = readout
                    _last_jarvis_broadcast["t"] = time.time()
                    await broadcast({
                        "type": "message",
                        "role": "jarvis",
                        "content": readout,
                        "source": "chat",
                        "timestamp": datetime.now().strftime("%I:%M %p"),
                        "model": "approval_store",
                    })
                    await broadcast({"type": "typing", "active": False})
                    continue

                # ── Unified pending-action gate (shared with voice) ───────────
                # ONE early intercept for every armed pending kind: message sends,
                # the destructive confirms (vision_resume / initiative_accept /
                # bulk_archive / bulk_app_close) and the stateful prompts
                # (pattern_gap_teach / contact_lookup). Runs in an executor so a
                # heavy executor (initiative learn/build, vision resume, bulk
                # archive/close) can NEVER block the event loop / freeze other
                # clients — same protection the browser/vision/self_code paths
                # already use, and the Part-3 fix for the mission-learn freeze on
                # the initiative-accept path.
                if va is not None and getattr(va, "_pending_message", None):
                    _pk = (va._pending_message.get("kind")
                           or va._pending_message.get("platform") or "imessage")
                    _pspec = (va._pending_action_spec(_pk)
                              if hasattr(va, "_pending_action_spec") else None)
                    _pmodel = _pspec.get("model", "imessage") if _pspec else "imessage"
                    pending_result = await asyncio.get_event_loop().run_in_executor(
                        None, lambda: va._pending_message_check(user_input))
                    if pending_result is not None:
                        conversation.add_user_message(user_input)
                        conversation.add_assistant_message(pending_result)
                        _last_jarvis_broadcast["content"] = pending_result
                        _last_jarvis_broadcast["t"] = time.time()
                        if getattr(va, "_pending_thread_card", None):
                            va._emit_pending_thread_card()
                        await broadcast({
                            "type": "message",
                            "role": "jarvis",
                            "content": pending_result,
                            "source": "chat",
                            "timestamp": datetime.now().strftime("%I:%M %p"),
                            "model": _pmodel,
                        })
                        await broadcast({"type": "typing", "active": False})
                        continue

                # ── Control-agent risky-action confirm gate ──────────────────
                # A prior control_agent.do() blocked on a destructive step and asked
                # for approval. Interpret this reply as the answer: yes → re-run the
                # SAME goal with approve_risky=True; anything else → cancel.
                if pending_control_goal is not None and control_agent is not None:
                    _goal = pending_control_goal
                    pending_control_goal = None
                    _affirm = user_input.strip().lower() in {
                        "yes", "y", "yeah", "yep", "do it", "confirm", "confirmed",
                        "approved", "approve", "go ahead", "ok", "okay", "sure", "proceed",
                    }
                    if _affirm:
                        def _ctrl_progress2(msg: str):
                            if MAIN_LOOP:
                                asyncio.run_coroutine_threadsafe(
                                    broadcast({
                                        "type": "message", "role": "jarvis", "content": msg,
                                        "source": "chat",
                                        "timestamp": datetime.now().strftime("%I:%M %p"),
                                        "model": "control_progress",
                                    }), MAIN_LOOP,
                                )
                        approved_r = await asyncio.get_event_loop().run_in_executor(
                            None,
                            lambda: control_agent.do(
                                _goal, progress_callback=_ctrl_progress2, approve_risky=True
                            ),
                        )
                        conversation.add_user_message(user_input)
                        conversation.add_assistant_message(approved_r)
                        await broadcast({
                            "type": "message", "role": "jarvis", "content": approved_r,
                            "source": "chat",
                            "timestamp": datetime.now().strftime("%I:%M %p"),
                            "model": "control_agent",
                        })
                        await broadcast({"type": "typing", "active": False})
                        continue
                    # Not an approval — cancel and fall through to handle this input fresh.
                    _cancel = "Okay, I'll leave that for now."
                    await broadcast({
                        "type": "message", "role": "jarvis", "content": _cancel,
                        "source": "chat",
                        "timestamp": datetime.now().strftime("%I:%M %p"),
                        "model": "control_agent",
                    })
                    # fall through: the user's new input still gets processed below.

                # Action undo / history (PR #2's rollback system) — make it reachable
                # from chat too, not just the voice path. Unambiguous keywords, so it's
                # safe to check early before the control agent or Claude see it.
                if response is None:
                    try:
                        from tools.action_log import route_action_log_command
                        _al_r = route_action_log_command(user_input)
                        if _al_r:
                            response = _al_r
                            model_used = "action_log"
                    except Exception as _al_err:
                        print(f"[DBG WS] action_log route error: {_al_err}")

                # Manual phrase teaching commands ("when I say X, I mean Y") —
                # these must run first so teaching itself always works.
                if response is None:
                    phrase_r = route_phrase_command(user_input)
                    if phrase_r:
                        response = phrase_r
                        model_used = "phrase_learner"

                # ── Fast path: built-in instant answers ──────────────────
                # PRECEDENCE: built-ins are checked BEFORE resolve_learned_phrase
                # below, so an exact built-in match always wins over a learned
                # alias of the same text. (add_manual_phrase also refuses to teach
                # an alias that collides with one of these, but this ordering is
                # the real runtime guarantee — the write guard is belt-and-braces.)
                _INSTANT = {
                    "what time":        lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
                    "what's the time":  lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
                    "what is the time": lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
                    "current time":     lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
                    "time is it":       lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
                    "tell me the time": lambda: f"It's {datetime.now().strftime('%I:%M %p')}.",
                    "today's date":     lambda: f"{datetime.now().strftime('%B %d, %Y')}.",
                    "what's today's":   lambda: f"{datetime.now().strftime('%A, %B %d, %Y')}.",
                    "what date":        lambda: f"{datetime.now().strftime('%B %d, %Y')}.",
                    "what day":         lambda: f"{datetime.now().strftime('%A, %B %d')}.",
                    "what's today":     lambda: f"{datetime.now().strftime('%A, %B %d')}.",
                    "what year":        lambda: str(datetime.now().year) + ".",
                }
                if not response:
                    _lower = user_input.lower()
                    for _phrase, _fn in _INSTANT.items():
                        if _phrase in _lower:
                            response = _fn()
                            model_used = "instant"
                            break

                # Exact learned aliases — only AFTER built-ins have had first
                # refusal, so a learned alias can never shadow a built-in.
                if not response:
                    learned = resolve_learned_phrase(user_input)
                    if learned:
                        if learned.get("target_type") == "response":
                            response = learned["target"]
                            model_used = "phrase_learner"
                        else:
                            print(f"[DBG WS] Learned phrase expanded {user_input!r} → {learned['target']!r}")
                            user_input = learned["target"]

                    # ── Add to conversation history + classify intent ─────────
                if not response:
                    conversation.add_user_message(user_input)
                    # Fast keyword pre-classification (same as voice pipeline)
                    kw_type = _keyword_classify(user_input)
                    print(f"[DBG WS] _keyword_classify({user_input!r}) → {kw_type!r}")
                    if kw_type is None:
                        # Semantic hybrid router (Foundation #2): catches action
                        # phrasings the substring tables miss, before paying for
                        # the Haiku classifier. None → unchanged fallback chain.
                        kw_type = semantic_classify(user_input)
                    else:
                        # A/B telemetry only — log semantic vs keyword agreement.
                        threading.Thread(target=shadow_compare,
                                         args=(user_input, kw_type),
                                         daemon=True).start()
                    if kw_type:
                        intent = "action"
                        action_type = kw_type
                        classification = {"intent": "action", "action_type": kw_type}
                    else:
                        classification = classify_intent(
                            user_input, conversation.get_history()[:-1]
                        )
                        intent = classification["intent"]
                        action_type = classification.get("action_type")
                    confidence = classification.get("confidence", 1.0)

                    briefing_r = _handle_briefing_command(user_input)
                    if briefing_r:
                        raw_action_result = briefing_r
                        response = briefing_r
                        model_used = "briefing"

                    # ── Mission / business command center ───────────────
                    if not response and mission_manager and action_type == "mission":
                        mode = "learning" if re.match(r'\s*(?:learn|study)\b', user_input.lower()) else "business"
                        set_jarvis_mode(mode)
                        # Part 3 fix: route_mission_command (esp. the "learn/study"
                        # branch) is long/blocking. Run it in an executor so a
                        # single "learn about X" can't starve the asyncio loop and
                        # freeze every connected client + the proactive loop
                        # (observed WS 1011 keepalive-ping timeout). Matches the
                        # browser/vision/self_code pattern already used below.
                        mission_r = await asyncio.get_event_loop().run_in_executor(
                            None, lambda: route_mission_command(user_input, mission_manager))
                        if mission_r:
                            raw_action_result = mission_r
                            response = mission_r
                            model_used = "mission"

                    # (Pending sends/confirms are now intercepted EARLY by the
                    # unified pending-action gate at the top of this handler —
                    # before instant/classify/mission routing — so there is no
                    # second late check here.)

                    # ── iMessage handler ─────────────────────────────────────
                    # "keep me updated", "let me know when she replies", etc. are
                    # reply-watch follow-ups — route them through _handle_imessage
                    # too, even if the classifier didn't tag them as imessage.
                    KEEP_UPDATED_WS = [
                        "keep me updated", "keep me posted", "let me know when",
                        "notify me when", "alert me when", "watch for",
                        "monitor that", "stay on that", "texts back",
                        "replies back", "tell me when", "keep an eye on",
                    ]
                    _is_keep_updated = any(p in user_input.lower() for p in KEEP_UPDATED_WS)
                    print(f"[DBG WS] iMessage check — action_type={action_type!r} va={va is not None} response={response!r} keep_updated={_is_keep_updated}")
                    if not response and va is not None and (
                        action_type == "imessage" or _is_keep_updated
                    ):
                        extracted_contact = va._extract_contact(user_input) if hasattr(va, "_extract_contact") else None
                        set_jarvis_mode("messaging", {"contact": extracted_contact} if extracted_contact else {})
                        try:
                            print(f"[DBG WS] Calling va._handle_imessage({user_input!r})")
                            imsg_r = va._handle_imessage(user_input)
                            print(f"[DBG WS] _handle_imessage returned: {imsg_r!r}")
                            if imsg_r:
                                raw_action_result = imsg_r
                                response = imsg_r
                                model_used = "imessage"
                                action_type = "imessage"
                                # Single source of truth for thread display: emit the
                                # stashed card once here (deduped against the voice
                                # pipeline by _emit_ui), then replace the response with
                                # a short ack so the whole thread isn't repeated as text.
                                if getattr(va, "_pending_thread_card", None):
                                    contact = (va._active_imessage_contact
                                               or extracted_contact or "them")
                                    va._emit_pending_thread_card()
                                    response = f"Showing messages with {contact}."
                                    raw_action_result = response
                                    thread_card_emitted = True
                        except Exception as _imsg_err:
                            print(f"[DBG WS] iMessage handler error: {_imsg_err}")

                    # ── 0. Workspace launcher (always check) ─────────────
                    if not response and workspace_launcher:
                        ws_r = route_workspace_command(user_input, workspace_launcher)
                        if ws_r:
                            raw_action_result = ws_r
                            response = ws_r
                            model_used = "workspace"

                    # ── 0.1 Mac automation (always check) ────────────────
                    if not response:
                        va = _va_instance
                        if va and va.mac_automations and (
                            action_type == "mac_automation"
                            or _keyword_classify(user_input) == "mac_automation"
                        ):
                            auto_r = va._handle_mac_automation(user_input)
                            if auto_r:
                                raw_action_result = auto_r
                                response = auto_r
                                model_used = "mac_automation"

                    # ── 0.3 Browser / vision / macro / accessibility (progress streamed) ──
                    if not response and va is not None and action_type in (
                        "browser", "vision", "macro", "accessibility"
                    ):
                        def _bvm_progress(msg: str, _at=action_type):
                            if MAIN_LOOP:
                                asyncio.run_coroutine_threadsafe(
                                    broadcast({
                                        "type": "message",
                                        "role": "jarvis",
                                        "content": msg,
                                        "source": "chat",
                                        "timestamp": datetime.now().strftime("%I:%M %p"),
                                        "model": f"{_at}_progress",
                                    }),
                                    MAIN_LOOP,
                                )
                        if action_type == "browser":
                            set_jarvis_mode("browser", {"url": (
                                va.browser_agent.current_url() if va.browser_agent else "")})
                        elif action_type == "vision":
                            set_jarvis_mode("vision", {})
                        try:
                            handler = {
                                "browser": va._handle_browser,
                                "vision": va._handle_vision,
                                "macro": va._handle_macro,
                                "accessibility": va._handle_accessibility,
                            }[action_type]
                            # macro and browser participate in FIDES; vision and
                            # accessibility still take no turn parameter.
                            _hkw = ({"turn": turn}
                                    if action_type in ("macro", "browser") else {})
                            bvm_r = await asyncio.get_event_loop().run_in_executor(
                                None,
                                lambda _kw=_hkw: handler(
                                    user_input, progress_callback=_bvm_progress, **_kw),
                            )
                            if bvm_r:
                                raw_action_result = bvm_r
                                response = bvm_r
                                model_used = action_type
                        except Exception as _bvm_err:
                            print(f"[DBG WS] {action_type} handler error: {_bvm_err}")

                    # ── 0.5 Instagram (keyword-gated, bypass intent guard) ──
                    if not response and va is not None:
                        _lower_ui = user_input.lower()
                        if "instagram" in _lower_ui or " ig " in _lower_ui or _lower_ui.startswith("ig "):
                            try:
                                ig_r = va._handle_instagram(user_input)
                                if ig_r:
                                    raw_action_result = ig_r
                                    response = ig_r
                                    model_used = "instagram"
                            except Exception as _ig_err:
                                print(f"[DBG WS] Instagram handler error: {_ig_err}")

                    # ── Self-code handler ────────────────────────────────
                    if not response and va is not None and action_type == "self_code":
                        if "research" in user_input.lower():
                            topic = re.sub(
                                r'.*(?:deep research|comprehensive research|exhaustive research|research everything about|learn about|research)\s+',
                                '',
                                user_input,
                                flags=re.IGNORECASE,
                            ).strip() or user_input[:80]
                            set_jarvis_mode("research", {"topic": topic})
                        try:
                            def _ws_progress(msg: str):
                                if MAIN_LOOP:
                                    asyncio.run_coroutine_threadsafe(
                                        broadcast({
                                            "type": "message",
                                            "role": "jarvis",
                                            "content": msg,
                                            "source": "chat",
                                            "timestamp": datetime.now().strftime("%I:%M %p"),
                                            "model": "self_code_progress",
                                        }),
                                        MAIN_LOOP,
                                    )

                            sc_r = await asyncio.get_event_loop().run_in_executor(
                                None,
                                lambda: va._handle_self_code(user_input, progress_callback=_ws_progress),
                            )
                            if sc_r:
                                raw_action_result = sc_r
                                response = sc_r
                                model_used = "self_code"
                        except Exception as _sc_err:
                            print(f"[DBG WS] Self-code handler error: {_sc_err}")

                    # ── Workflow handler ─────────────────────────────────
                    if not response and va is not None and action_type == "workflow":
                        try:
                            wf_r = va._handle_workflow(user_input)
                            if wf_r:
                                raw_action_result = wf_r
                                response = wf_r
                                model_used = "workflow"
                        except Exception as _wf_err:
                            print(f"[DBG WS] Workflow handler error: {_wf_err}")

                    # ── Focus timer handler ──────────────────────────────
                    if not response and va is not None and action_type == "focus":
                        try:
                            focus_r = va._handle_focus(user_input)
                            if focus_r:
                                raw_action_result = focus_r
                                response = focus_r
                                model_used = "focus"
                        except Exception as _focus_err:
                            print(f"[DBG WS] Focus handler error: {_focus_err}")

                    # ── Action handlers (skip for pure convo) ────────────
                    if intent != "convo":

                        # 1. Spotify
                        if not response and spotify:
                            sp_r = route_spotify_command(user_input, spotify)
                            if sp_r:
                                raw_action_result = sp_r
                                response = sp_r
                                model_used = "spotify"
                                set_jarvis_mode("music")

                        # 2. Mac agent
                        if not response:
                            mac_r = route_mac_command(user_input, mac)
                            if mac_r:
                                if mac_r.startswith("CONFIRM_REQUIRED:"):
                                    confirm_msg = mac_r.replace("CONFIRM_REQUIRED:", "").strip()
                                    await websocket.send_json({
                                        "type": "confirm",
                                        "content": confirm_msg,
                                        "original_command": user_input
                                    })
                                    await broadcast({"type": "typing", "active": False})
                                    continue
                                raw_action_result = mac_r
                                response = mac_r
                                model_used = "mac_agent"

                        # 2.5 Mac controller
                        if not response and mac_controller:
                            ctrl_r = route_mac_control_command(user_input, mac_controller)
                            if ctrl_r:
                                if ctrl_r.startswith("CONFIRM_REQUIRED:"):
                                    confirm_msg = ctrl_r.replace("CONFIRM_REQUIRED:", "").strip()
                                    await websocket.send_json({
                                        "type": "confirm",
                                        "content": confirm_msg,
                                        "original_command": user_input
                                    })
                                    await broadcast({"type": "typing", "active": False})
                                    continue
                                raw_action_result = ctrl_r
                                response = ctrl_r
                                model_used = "mac_control"

                        # 3. Gmail + Calendar
                        if not response and (gmail or calendar):
                            gc_r = route_gmail_calendar_command(
                                user_input, gmail, calendar, assistant=va, turn=turn)
                            if gc_r:
                                if gc_r.startswith("CONFIRM_REQUIRED:"):
                                    confirm_msg = gc_r.replace("CONFIRM_REQUIRED:", "").strip()
                                    await websocket.send_json({
                                        "type": "confirm",
                                        "content": confirm_msg,
                                        "original_command": user_input
                                    })
                                    await broadcast({"type": "typing", "active": False})
                                    continue
                                raw_action_result = gc_r
                                response = gc_r
                                model_used = "gmail"
                                if action_type == "calendar" or "calendar" in user_input.lower() or "schedule" in user_input.lower():
                                    set_jarvis_mode("calendar")

                        # 4. Web research
                        if not response and research:
                            await broadcast({"type": "searching", "active": True})
                            res_r = route_research_command(user_input, research)
                            if res_r:
                                raw_action_result = res_r
                                response = res_r
                                model_used = "research"
                            await broadcast({"type": "searching", "active": False})

                        # 5. Unified control agent (catch-all do(goal) loop).
                        # Only runs for explicit ACTION intents that no fast route
                        # handled — composes Mac-control verbs to do new tasks
                        # without a hand-written handler. Skipped for hybrid/convo
                        # so chat latency is unaffected.
                        if not response and control_agent and intent == "action":
                            def _ctrl_progress(msg: str):
                                if MAIN_LOOP:
                                    asyncio.run_coroutine_threadsafe(
                                        broadcast({
                                            "type": "message",
                                            "role": "jarvis",
                                            "content": msg,
                                            "source": "chat",
                                            "timestamp": datetime.now().strftime("%I:%M %p"),
                                            "model": "control_progress",
                                        }),
                                        MAIN_LOOP,
                                    )
                            try:
                                ctrl_r = await asyncio.get_event_loop().run_in_executor(
                                    None,
                                    lambda: control_agent.do(
                                        user_input, progress_callback=_ctrl_progress
                                    ),
                                )
                                if control_agent.pending_desc:
                                    # Persist this in the same approval store voice
                                    # uses, so either interface can confirm/cancel it
                                    # and the request survives a reconnect/restart.
                                    _va = _va_instance
                                    if _va is not None:
                                        _armed = _va._stage_pending_action({
                                            "kind": "control_agent",
                                            "goal": user_input,
                                            "description": control_agent.pending_desc,
                                        })
                                        if _armed:
                                            _ask = (f"{control_agent.pending_desc}\n\n"
                                                    "Say 'confirm' to authorize it, or "
                                                    "'cancel' to stop.")
                                        else:
                                            _ask = ("A Mac-control action is already awaiting "
                                                    "confirmation. Say 'what's pending' to review it.")
                                    else:
                                        # Startup-only fallback before VoiceAssistant
                                        # owns the persisted approval gate.
                                        pending_control_goal = user_input
                                        _ask = (f"{control_agent.pending_desc}\n\n"
                                                "Say 'confirm' to authorize it, or cancel.")
                                    await websocket.send_json({
                                        "type": "confirm",
                                        "content": _ask,
                                        "original_command": user_input,
                                    })
                                    await broadcast({
                                        "type": "message", "role": "jarvis", "content": _ask,
                                        "source": "chat",
                                        "timestamp": datetime.now().strftime("%I:%M %p"),
                                        "model": "control_agent",
                                    })
                                    await broadcast({"type": "typing", "active": False})
                                    continue
                                if ctrl_r:
                                    raw_action_result = ctrl_r
                                    response = ctrl_r
                                    model_used = "control_agent"
                            except Exception as _ctrl_err:
                                print(f"[DBG WS] Control agent error: {_ctrl_err}")

                    # Inject action result into conversation before any Claude call
                    if raw_action_result:
                        conversation.add_action_result(
                            action_type or "action", raw_action_result
                        )

                    # ── Phrase learner (always) ──────────────────────────
                    if not response:
                        phrase_r = route_phrase_command(user_input)
                        if phrase_r:
                            response = phrase_r
                            model_used = "phrase_learner"

                    # ── Memory commands (always) ─────────────────────────
                    if not response:
                        mem_r = brain.handle_memory_command(user_input)
                        if mem_r:
                            response = mem_r
                            model_used = "memory"

                    # ── Conversational brain: convo/hybrid/unmatched ─────
                    # For "action" intent with a clean result, skip the LLM to save
                    # a round-trip (the action response is already Jarvis-style text).
                    # For hybrid + convo always call the brain for a richer response.
                    #
                    # Exception: a rendered iMessage thread card is already complete
                    # output (and the card itself is shown via _emit_ui). Never run
                    # it through the brain for a second, redundant response — that's the
                    # duplicate-thread bug when a read comes in via the orb/browser SR.
                    is_thread_card = (
                        action_type == "imessage"
                        and isinstance(raw_action_result, str)
                        and (
                            "─" * 5 in raw_action_result
                            or re.match(r"^\s*last \d+ message",
                                        raw_action_result.strip().lower())
                            or raw_action_result.strip().lower().startswith(
                                "showing your messages with")
                        )
                    )
                    needs_brain = (
                        (not response or intent in ("hybrid", "convo"))
                        and not is_thread_card
                        and not thread_card_emitted
                    )

                    if needs_brain:
                        complexity = classify_task_complexity(user_input)
                        primary_model = (
                            BRAIN_MODEL_COMPLEX if complexity == "complex"
                            else BRAIN_MODEL_SIMPLE
                        )
                        model_used = primary_model
                        fallback_model = (
                            MODEL_COMPLEX
                            if complexity == "complex" else MODEL_SIMPLE
                        )

                        screen_ctx = screen_watcher.get_context_string() if screen_watcher else ""
                        system = conversation.get_system_prompt(
                            user_name=user_name,
                            screen_context=screen_ctx,
                        )
                        if raw_action_result:
                            system += f"\n\n[ACTION JUST COMPLETED]: {raw_action_result}"
                        if screen_ctx and ("Editing:" in screen_ctx or "Last cmd:" in screen_ctx):
                            system += (
                                f"\n\nCODING CONTEXT: {screen_ctx}\n"
                                "Leon may say 'fix this', 'explain this', 'what's wrong here', "
                                "'what did my last command do' — use the context above to answer "
                                "without asking which file or what happened."
                            )

                        tools_list = [SEARCH_TOOL] if research else []
                        # Tiered history (Task 3): only ship as much context as the
                        # intent needs instead of the full ~40-message window. An
                        # unmatched "action" reaching Claude is really a question,
                        # so give it convo-sized context rather than 1 exchange.
                        _hist_intent = intent if intent in ("convo", "hybrid") else "convo"
                        api_msgs = build_api_messages(
                            conversation.get_trimmed_history(_hist_intent)
                        )
                        # Attach any dropped desktop context to the user message
                        # (never the system prompt — see attach_to_messages).
                        if claimed_drops:
                            api_msgs = context_drops.attach_to_messages(api_msgs, claimed_drops)
                            print(f"[ContextDrop] attached {len(claimed_drops)} drop(s) to the model message")
                            claimed_drops = []

                        # Local conversational tier: stream the reply so a slow
                        # local generation reads as progress instead of a hang.
                        # Handled before the Claude call because it owns the whole
                        # turn (including its own search round-trip) and returns
                        # finished text rather than a Message to unpack below.
                        if _local_convo_active(primary_model):
                            _msg_id = f"local-{int(time.time()*1000)}"
                            await broadcast({"type": "typing", "active": True})
                            try:
                                response, model_used = await asyncio.to_thread(
                                    _stream_local_convo, api_msgs, system,
                                    primary_model, tools_list, research, _msg_id,
                                )
                                conversation.add_assistant_message(response)
                                local_convo_done = True
                            except Exception:
                                # Fail OPEN to Claude here (unlike the fast tier):
                                # a dead daemon must not leave the user with no
                                # reply at all on their actual conversation.
                                get_brain_logger().exception(
                                    "local convo tier failed; falling back to Claude")
                                await broadcast({"type": "message_end",
                                                 "id": _msg_id, "content": ""})
                                local_convo_done = False
                            finally:
                                await broadcast({"type": "typing", "active": False})
                        else:
                            local_convo_done = False

                        if local_convo_done:
                            resp = None
                        else:
                            resp = call_brain(
                                messages=api_msgs,
                                system=system,
                                model=primary_model,
                                fallback_model=fallback_model,
                                max_tokens=1024,
                                tools=tools_list or None,
                            )
                            model_used = getattr(resp, "model", None) or model_used

                        # Handle search tool use. Claude may chain multiple
                        # tool_use turns; each one MUST be answered with a
                        # matching tool_result block on the next turn, or the API
                        # returns a 400 ("tool_use ids without tool_result
                        # blocks"). Loop until Claude stops requesting tools, with
                        # a hard cap to avoid runaway loops.
                        follow_msgs = list(api_msgs)
                        _MAX_TOOL_ROUNDS = 5
                        _rounds = 0
                        while (
                            getattr(resp, "stop_reason", None) == "tool_use"
                            and _rounds < _MAX_TOOL_ROUNDS
                        ):
                            _rounds += 1
                            # Collect EVERY tool_use block in this turn and
                            # produce a tool_result for each one.
                            tool_blocks = [
                                b for b in resp.content if b.type == "tool_use"
                            ]
                            tool_results = []
                            for tb in tool_blocks:
                                query = tb.input.get("query", user_input)
                                try:
                                    search_result = (
                                        research.search(query)
                                        if research else "No results."
                                    )
                                except Exception as _se:
                                    search_result = f"Search failed: {_se}"
                                tool_results.append({
                                    "type": "tool_result",
                                    "tool_use_id": tb.id,
                                    "content": search_result or "No results.",
                                })

                            follow_msgs = [
                                *follow_msgs,
                                {"role": "assistant", "content": resp.content},
                                {"role": "user", "content": tool_results},
                            ]
                            resp = call_brain(
                                messages=follow_msgs,
                                system=system,
                                model=primary_model,
                                fallback_model=fallback_model,
                                max_tokens=1024,
                                tools=tools_list or None,
                            )
                            model_used = getattr(resp, "model", None) or model_used

                        if resp is not None:
                            response = next(
                                (b.text for b in resp.content
                                 if hasattr(b, "text") and b.text),
                                "",
                            )
                        # else: the local tier already produced `response` and
                        # streamed it; resp is None and there is nothing to unpack.
                        if raw_action_result is None and response:
                            resp_lower = response.lower()
                            has_gap = any(p in resp_lower for p in _GAP_PHRASES)
                            skip = _should_skip_gap_detector(user_input, action_type or "")
                            # Confidence gate: high-confidence chat isn't a missing
                            # capability — leave it to Claude. Only auto-fix actions.
                            confident_convo = (intent == "convo" and confidence > 0.85)
                            va = _va_instance
                            can_autofix = (
                                has_gap and not skip and not confident_convo
                                and intent in ("action", "hybrid")
                                and va is not None and va.self_coder is not None
                            )
                            if can_autofix:
                                def _broadcast_jarvis(text):
                                    if MAIN_LOOP:
                                        asyncio.run_coroutine_threadsafe(
                                            broadcast({
                                                "type": "message", "role": "jarvis",
                                                "content": text, "source": "chat",
                                                "timestamp": datetime.now().strftime("%I:%M %p"),
                                                "model": "self_code",
                                            }), MAIN_LOOP,
                                        )

                                def _auto_fix_chat(cmd=user_input):
                                    hint = "mac_automation" if any(
                                        w in cmd.lower() for w in
                                        ["layout", "setup", "window", "arrange",
                                         "organize", "desktop", "app", "screen"]
                                    ) else ""
                                    from concurrent.futures import (
                                        ThreadPoolExecutor, TimeoutError as _FT)
                                    ex = ThreadPoolExecutor(max_workers=1)
                                    fut = ex.submit(va.self_coder.fix_routing, cmd, hint)
                                    try:
                                        result = fut.result(timeout=45)
                                    except (_FT, Exception) as e:
                                        print(f"[DBG WS] Auto-fix failed: {e}")
                                        ex.shutdown(wait=False)
                                        _broadcast_jarvis(
                                            "⚠ Couldn't auto-wire that one. What should it do?")
                                        if va is not None:
                                            va._stage_pending_action({
                                                "kind": "pattern_gap_teach",
                                                "command": cmd, "response": ""})
                                        return
                                    ex.shutdown(wait=False)
                                    print(f"[DBG WS] Auto-fix result: {result[:120]!r}")
                                    if result and "FIXED" in result.upper():
                                        _broadcast_jarvis("✅ Wired. Try again.")
                                        time.sleep(0.8)
                                        va.self_coder.restart_jarvis()
                                    else:
                                        _broadcast_jarvis(
                                            "⚠ Couldn't auto-wire that one. What should it do?")
                                        if va is not None:
                                            va._stage_pending_action({
                                                "kind": "pattern_gap_teach",
                                                "command": cmd, "response": ""})

                                _broadcast_jarvis("🔧 Unknown phrase — patching now...")
                                threading.Thread(
                                    target=_auto_fix_chat, daemon=True
                                ).start()
                                response = "I don't have that yet — fixing it now, one moment."
                                model_used = "self_code"
                            elif has_gap and not skip and not confident_convo:
                                # No self-coder available — fall back to teach-me.
                                if va is not None:
                                    va._stage_pending_action({
                                        "kind": "pattern_gap_teach",
                                        "command": user_input, "response": response})
                                response = "I don't know that phrase yet. What should it mean?"
                                model_used = "phrase_learner"
                            else:
                                suggestion = maybe_suggest_initiative(
                                    user_input, response, model_used
                                )
                                if suggestion and va is not None:
                                    va._stage_pending_action({
                                        "kind": "initiative_accept", "initiative": suggestion})
                                    response = f"{response}\n\n{initiative_prompt(suggestion)}"
                                    model_used = "initiative"
                        brain._extract_and_remember(user_input, response)

                    if response:
                        conversation.add_assistant_message(response)

            except Exception as cmd_err:
                print(f"Command error ({user_input!r}): {cmd_err}")
                response = f"Something went wrong: {cmd_err}"
                model_used = "error"

            # A turn that never reached the model (a pure action intent, or an
            # error) must hand its drops back rather than swallow them — otherwise
            # an unrelated "open Spotify" silently eats the screenshot the user
            # just took.
            if claimed_drops:
                try:
                    context_drops.restage(claimed_drops)
                    print(f"[ContextDrop] restaged {len(claimed_drops)} unused drop(s)")
                except Exception:
                    pass
                claimed_drops = []

            if not response:
                response = "I didn't catch that. Try again?"
                model_used = "fallback"

            _last_jarvis_broadcast["content"] = response
            _last_jarvis_broadcast["t"] = time.time()
            await broadcast({
                "type": "message",
                "role": "jarvis",
                "content": response,
                "source": "chat",
                "timestamp": datetime.now().strftime("%I:%M %p"),
                "model": model_used
            })

            async def _reset_mode():
                await asyncio.sleep(30)
                if _jarvis_mode not in ("focus", "business", "mission", "learning"):
                    set_jarvis_mode("idle")
            asyncio.create_task(_reset_mode())

            log_phrase(user_input, model_used or "unknown")

            suggestion = get_pending_suggestion()
            if suggestion:
                await broadcast({
                    "type": "message",
                    "role": "jarvis",
                    "content": suggestion,
                    "timestamp": datetime.now().strftime("%I:%M %p"),
                    "model": "phrase_learner"
                })

            await broadcast({"type": "typing", "active": False})

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"WebSocket error: {e}")
        try:
            await websocket.send_json({"type": "error", "content": str(e)})
        except Exception:
            pass
    finally:
        connected_clients.discard(websocket)
        print(f"🌐 Client disconnected — {len(connected_clients)} remaining")


if __name__ == "__main__":
    print("\n" + "="*50)
    print("  JARVIS — Web Interface (Phase 5B)")
    print("  Open: http://localhost:8000")
    print("  Ctrl+C to stop")
    print("="*50 + "\n")
    uvicorn.run(
        "web.server:app",
        host=JARVIS_HOST,
        port=int(os.getenv("JARVIS_PORT", "8000")),
        reload=True,
        reload_dirs=[str(Path(__file__).parent.parent)],
    )
