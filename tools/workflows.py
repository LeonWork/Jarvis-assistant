"""
JARVIS WORKFLOW ENGINE
Named procedures stored in jarvis.db that Jarvis can run on command or schedule.
"""

import json
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection
from core.turn_taint import TurnTaint, fides_check
from core.output_firewall import firewall_tool_output
from tools.workflow_store import SqliteWorkflowStore, WorkflowStore, WorkflowRunState


def _ensure_table():
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS workflows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            description TEXT,
            trigger TEXT,
            schedule TEXT,
            steps TEXT NOT NULL,
            last_run TEXT,
            run_count INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.commit()
    conn.close()


def _reconstruct_taint(state: WorkflowRunState) -> TurnTaint:
    """Rebuild a TurnTaint from persisted run state on resume. Fail-safe: a run that
    was tainted stays tainted (with its recorded sources); a clean run stays clean. A
    clean turn is never resurrected from a tainted run."""
    turn = TurnTaint()
    if state.tainted:
        turn.tainted = True
        turn.sources = list(state.taint_sources)
    return turn


class WorkflowEngine:
    def __init__(self, gmail=None, calendar=None, research=None, notify_fn=None,
                 store=None, mode=None, defer_dbos_launch=True):
        _ensure_table()
        self.gmail = gmail
        self.calendar = calendar
        self.research = research
        self.notify_fn = notify_fn  # callback(text) to speak/push notification
        self.mode = (mode or os.getenv("JARVIS_WORKFLOW_STORE", "dbos")).strip().lower()
        if self.mode == "dbos":
            from tools import workflow_dbos
            # Run history in this mode lives in memory/jarvis_dbos.db (DBOS's own
            # system database), not in the sqlite workflow_runs/workflow_steps
            # tables used by the sqlite store — see SqliteWorkflowStore.
            self.store = None
            self._dbos = workflow_dbos
            # set_engine must run on EVERY dbos-mode construction (not just when
            # launching) so the module global is ready before any workflow step
            # executes under a later, separately-triggered launch_dbos() call.
            workflow_dbos.set_engine(self)
            # Construction is deliberately inert: DBOS.launch() is NEVER called
            # here. See launch_dbos() below for why — only the server process may
            # launch DBOS, and only once, against the live system DB.
        else:
            self.store: WorkflowStore = store or SqliteWorkflowStore()
            self._dbos = None

    def launch_dbos(self) -> bool:
        """Launch DBOS against the live system DB. Call ONCE, from the server
        lifespan, AFTER the app is wired. Construction is deliberately inert:
        DBOS recovery is scoped to (executor_id, application_version) and Jarvis
        uses the default executor_id, so ANY process that launches DBOS against
        memory/jarvis_dbos.db becomes a recovery executor for the live server and
        would re-run in-flight (uncommitted) steps — i.e. duplicate an irreversible
        send. Only the server process may launch.
        Returns True if DBOS launched; False if it fell back to sqlite."""
        if self.mode != "dbos":
            return False
        from config.config import MEMORY_DIR
        try:
            self._dbos.init_and_launch(MEMORY_DIR / "jarvis_dbos.db")
            print("✅ DBOS launched (workflow durability: dbos mode)")
            return True
        except Exception as e:
            # Fix 3: a DBOS launch failure must NOT take out all workflows.
            print(f"⚠️  DBOS launch FAILED ({e}) — falling back to sqlite workflow store")
            self.mode = "sqlite"
            self._dbos = None
            self.store = SqliteWorkflowStore()
            return False

    def save_workflow(self, name: str, description: str, trigger: str,
                      schedule: str, steps: list) -> str:
        conn = get_connection()
        conn.execute("""
            INSERT INTO workflows (name, description, trigger, schedule, steps)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                description = excluded.description,
                trigger = excluded.trigger,
                schedule = excluded.schedule,
                steps = excluded.steps
        """, (name, description, trigger, schedule, json.dumps(steps)))
        conn.commit()
        conn.close()
        return f"Workflow '{name}' saved with {len(steps)} step(s)."

    def load_workflow(self, name: str) -> dict | None:
        conn = get_connection()
        # Tolerant lookup: match by name or trigger, ignoring space/underscore
        # differences (spoken "morning test" → stored name "morning_test").
        alt_us = name.replace(" ", "_")
        alt_sp = name.replace("_", " ")
        row = conn.execute(
            "SELECT * FROM workflows WHERE "
            "name = ? COLLATE NOCASE OR name = ? COLLATE NOCASE OR name = ? COLLATE NOCASE "
            "OR trigger = ? COLLATE NOCASE OR trigger = ? COLLATE NOCASE",
            (name, alt_us, alt_sp, name, alt_sp),
        ).fetchone()
        conn.close()
        if not row:
            return None
        d = dict(row)
        d["steps"] = json.loads(d["steps"])
        return d

    def list_workflows(self) -> list:
        conn = get_connection()
        rows = conn.execute(
            "SELECT name, description, trigger, schedule, run_count, last_run FROM workflows ORDER BY name"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def run_workflow(self, name: str, context: dict | None = None,
                     run_id: str | None = None) -> str:
        if self.mode == "dbos":
            return self._run_dbos(name, context, run_id)
        context = context or {}

        # FIDES turn boundary: one workflow run is one turn. Taint accumulates across
        # steps and is persisted, so it survives a crash/resume (see Task 5).
        if run_id is None:
            # Fresh run: resolve the definition.
            workflow = self.load_workflow(name)
            if not workflow:
                return f"No workflow named '{name}' found."
            name = workflow["name"]
            steps = workflow["steps"]
            run_id = self.store.start_run(name, steps, context)
            turn = TurnTaint()
            completed: set[int] = set()
        else:
            # Resume: the persisted run is authoritative — do NOT require the
            # definition to still exist (it may have been deleted/renamed since
            # the crash). Use the snapshot captured at start_run.
            state = self.store.get_state(run_id)
            name = state.name
            steps = state.steps                      # authoritative snapshot from start_run
            turn = _reconstruct_taint(state)         # fail-safe taint rebuild
            completed = state.completed_indexes
            for idx, res in state.step_results.items():
                context[f"step_{idx + 1}_result"] = res

        results = []
        tag = " [resume]" if completed else ""
        print(f"[Workflow] Running '{name}' ({len(steps)} steps){tag}")

        for i, step in enumerate(steps):
            step_type = step.get("type", "")
            if i in completed:
                print(f"[Workflow] Step {i+1}: {step_type} (already done, skipping)")
                results.append(f"Step {i+1} ({step_type}): {context.get(f'step_{i+1}_result', '')}")
                continue
            print(f"[Workflow] Step {i+1}: {step_type}")
            try:
                result = self._run_step(step, context, turn)
                results.append(f"Step {i+1} ({step_type}): {result}")
            except Exception as e:
                # A raised step is recorded as a TERMINAL failure: it is skipped on
                # resume, never retried. This matches the engine's original domain
                # behavior (a failed step is logged and the run continues). DBOS
                # divergence: a @DBOS.step that raises is NOT recorded and WILL re-run
                # on recovery, so the future DbosWorkflowStore path must catch inside
                # the step and return a failed-result to preserve these semantics.
                result = f"failed: {e}"
                results.append(f"Step {i+1} ({step_type}) failed: {e}")
            context[f"step_{i+1}_result"] = result
            # Record AFTER the step returns: the commit boundary is what makes a
            # committed step never re-run on resume (exactly-once for recorded state).
            self.store.record_step(run_id, i, step_type, result, turn.tainted, list(turn.sources))

        summary = f"Workflow '{name}' complete. " + " | ".join(results)
        self.store.complete_run(run_id, summary)

        # Definition-level counters — best-effort; no-ops if the definition was
        # deleted (a resumed run must still finalize regardless).
        conn = get_connection()
        conn.execute(
            "UPDATE workflows SET run_count = run_count + 1, last_run = ? WHERE name = ? COLLATE NOCASE",
            (datetime.now().isoformat(), name),
        )
        conn.commit()
        conn.close()
        return summary

    def _run_dbos(self, name: str, context: dict | None = None,
                  run_id: str | None = None) -> str:
        import uuid
        from dbos import SetWorkflowID
        workflow = self.load_workflow(name)
        if not workflow:
            return f"No workflow named '{name}' found."
        steps = workflow["steps"]
        context = context or {}
        # Honor an explicit run_id: a caller resuming a specific run must attach
        # to that same DBOS workflow id, not silently mint a fresh one (which
        # would start a brand-new duplicate run instead of resuming). With an
        # existing id, SetWorkflowID makes this idempotent — DBOS returns the
        # recorded result instead of re-running committed steps.
        wfid = run_id or uuid.uuid4().hex
        print(f"[Workflow] Running '{workflow['name']}' via DBOS ({len(steps)} steps) id={wfid}")
        with SetWorkflowID(wfid):
            summary = self._dbos.dbos_workflow(workflow["name"], steps, context)
        # definition-level counters (unchanged behavior)
        conn = get_connection()
        conn.execute(
            "UPDATE workflows SET run_count = run_count + 1, last_run = ? WHERE name = ? COLLATE NOCASE",
            (datetime.now().isoformat(), workflow["name"]),
        )
        conn.commit()
        conn.close()
        return summary

    def _run_step(self, step: dict, context: dict, turn: TurnTaint | None = None) -> str:
        step_type = step.get("type", "")

        if step_type == "message":
            from tools.imessage import send_message, draft_reply
            contact = step.get("to", "")
            content = step.get("content", "")
            if not contact or not content:
                return "Missing 'to' or 'content'"
            gate = fides_check("imessage_send", turn, approved=False)
            if not gate.allowed:
                return f"iMessage to {contact} HELD — {gate.reason}"
            send_message(contact, content)
            return f"iMessage sent to {contact}"

        if step_type == "email":
            if not self.gmail:
                return "Gmail not available"
            to = step.get("to", "")
            subject = step.get("subject", "")
            body = step.get("body", "")
            if not to or not subject:
                return "Missing 'to' or 'subject'"
            gate = fides_check("gmail_send", turn, approved=False)
            if not gate.allowed:
                return f"Email to {to} HELD — {gate.reason}"
            # SECURITY: workflows run non-interactively (including on a schedule with
            # no human present), so a blanket confirm=False here was an unconfirmed
            # cold-send path. Default to NOT sending. A workflow author can opt a
            # specific step into unattended sending with an explicit
            # "unattended": true flag — a deliberate, auditable per-step choice, not
            # a global bypass. (No current workflow uses email steps; nothing breaks.)
            if not step.get("unattended"):
                return (f"Email step to {to} ('{subject}') NOT sent — email steps now "
                        f"require an explicit \"unattended\": true flag to send without "
                        f"a human in the loop.")
            self.gmail.send_email(to, subject, body, confirm=False)
            return f"Email sent to {to} (unattended workflow step)"

        if step_type == "research":
            if not self.research:
                return "Research module not available"
            topic = step.get("topic", "")
            if not topic:
                return "Missing 'topic'"
            # Untrusted web content re-enters the workflow's context here — run it
            # through the output firewall, which taints the turn if it detects an
            # injection (so a later send step is held by FIDES above).
            fr = firewall_tool_output(self.research.search(topic), source="research", turn=turn)
            return fr.clean_text[:200]

        if step_type in ("model", "gpt", "claude"):
            from core.api_client import call_model
            from config.config import MODEL_SIMPLE
            prompt = step.get("prompt", "")
            if not prompt:
                return "Missing 'prompt'"
            resp = call_model(
                messages=[{"role": "user", "content": prompt}],
                system="You are Jarvis. Be concise.",
                model=MODEL_SIMPLE,
                max_tokens=512,
            )
            return next((b.text for b in resp.content if hasattr(b, "text")), "No response")

        if step_type == "notify":
            message = step.get("message", "")
            if not message:
                return "Missing 'message'"
            if self.notify_fn:
                self.notify_fn(message)
            return f"Notified: {message}"

        return f"Unknown step type: {step_type}"


def _parse_schedule(s: str) -> str | None:
    """Convert human schedule description to internal format: 'daily:HH:MM', 'hourly', 'weekly:day:HH:MM'."""
    s = s.lower().strip()
    if s == "hourly":
        return "hourly"
    m = re.search(r'daily\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?', s)
    if m:
        h, mn = int(m.group(1)), int(m.group(2) or 0)
        mer = m.group(3)
        if mer == "pm" and h != 12:
            h += 12
        elif mer == "am" and h == 12:
            h = 0
        return f"daily:{h:02d}:{mn:02d}"
    m = re.search(r'weekly\s+(?:on\s+)?(\w+)\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?', s)
    if m:
        _days = {"monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu",
                 "friday": "fri", "saturday": "sat", "sunday": "sun",
                 "mon": "mon", "tue": "tue", "wed": "wed", "thu": "thu",
                 "fri": "fri", "sat": "sat", "sun": "sun"}
        day = _days.get(m.group(1).lower()) or _days.get(m.group(1).lower()[:3])
        if not day:
            return None
        h, mn = int(m.group(2)), int(m.group(3) or 0)
        mer = m.group(4)
        if mer == "pm" and h != 12:
            h += 12
        elif mer == "am" and h == 12:
            h = 0
        return f"weekly:{day}:{h:02d}:{mn:02d}"
    return None


class WorkflowScheduler:
    """Daemon thread that fires scheduled workflows every 60 seconds."""

    def __init__(self, engine: "WorkflowEngine"):
        self.engine = engine
        self._stop = threading.Event()

    def start(self):
        if getattr(self.engine, "mode", "sqlite") != "dbos":
            self._resume_interrupted()   # sqlite path drives its own resume
        # dbos mode: DBOS auto-recovers pending workflows on launch()
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()
        print("✅ Workflow scheduler started")

    def _resume_interrupted(self):
        """On boot, finish any workflow run left 'running' by a crash/restart. Each
        run is resumed independently so one bad run cannot block the others or the
        scheduler."""
        try:
            interrupted = self.engine.store.list_interrupted()
        except Exception as e:
            print(f"[Scheduler] Could not list interrupted runs: {e}")
            return
        for run_id in interrupted:
            try:
                state = self.engine.store.get_state(run_id)
                print(f"[Scheduler] Resuming interrupted workflow '{state.name}' ({run_id})")
                self.engine.run_workflow(state.name, run_id=run_id)
            except Exception as e:
                print(f"[Scheduler] Failed to resume {run_id}: {e}")

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(60):
            try:
                self._check_and_run()
            except Exception as e:
                print(f"[Scheduler] Error: {e}")

    def _check_and_run(self):
        now = datetime.now()
        conn = get_connection()
        rows = conn.execute(
            "SELECT name, schedule, last_run FROM workflows WHERE schedule IS NOT NULL"
        ).fetchall()
        conn.close()
        for row in rows:
            wf = dict(row)
            if self._is_due(wf, now):
                print(f"[Scheduler] Running: {wf['name']}")
                try:
                    self.engine.run_workflow(wf["name"])
                except Exception as e:
                    print(f"[Scheduler] Failed '{wf['name']}': {e}")

    def _is_due(self, wf: dict, now: datetime) -> bool:
        schedule = (wf.get("schedule") or "").strip().lower()
        last_run = wf.get("last_run")
        last_dt = None
        if last_run:
            try:
                last_dt = datetime.fromisoformat(last_run)
            except Exception:
                pass
        parts = schedule.split(":")
        kind = parts[0]
        if kind == "hourly":
            return last_dt is None or (now - last_dt).total_seconds() >= 3600
        elif kind == "daily" and len(parts) >= 3:
            try:
                h, mn = int(parts[1]), int(parts[2])
            except (ValueError, IndexError):
                return False
            if now.hour != h or now.minute != mn:
                return False
            return last_dt is None or last_dt.date() < now.date()
        elif kind == "weekly" and len(parts) >= 4:
            _day_map = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
            day = _day_map.get(parts[1][:3])
            if day is None or now.weekday() != day:
                return False
            try:
                h, mn = int(parts[2]), int(parts[3])
            except (ValueError, IndexError):
                return False
            if now.hour != h or now.minute != mn:
                return False
            return last_dt is None or last_dt.date() < now.date()
        return False


def route_workflow_command(command: str, engine: "WorkflowEngine") -> str | None:
    """Route a workflow voice/chat command to the engine. Returns None if not matched."""
    lower = command.lower()

    if any(p in lower for p in ["what workflows do i have", "list workflows", "show my workflows",
                                  "show workflows", "list my workflows"]):
        workflows = engine.list_workflows()
        if not workflows:
            return "No workflows saved yet. You can create one programmatically using the workflow engine."
        lines = [f"You have {len(workflows)} workflow(s):"]
        for w in workflows:
            desc = f" — {w['description']}" if w.get("description") else ""
            ran = f" (run {w['run_count']}x)" if w.get("run_count") else ""
            lines.append(f"  • {w['name']}{desc}{ran}")
        return "\n".join(lines)

    m = re.search(r'schedule (?:my )?(.+?) workflow\s+(.*)', lower)
    if m:
        name = m.group(1).strip()
        schedule_desc = m.group(2).strip()
        parsed = _parse_schedule(schedule_desc)
        if parsed:
            wf = engine.load_workflow(name)
            if not wf:
                return f"No workflow named '{name}' found."
            conn = get_connection()
            conn.execute(
                "UPDATE workflows SET schedule = ? WHERE name = ? COLLATE NOCASE",
                (parsed, wf["name"]),
            )
            conn.commit()
            conn.close()
            return f"'{wf['name']}' workflow scheduled: {parsed}."
        return (
            "Couldn't parse that schedule. Try: 'daily at 8am', 'hourly', "
            "or 'weekly on monday at 9am'."
        )

    m = re.search(r'run (?:my )?(.+?) workflow', lower)
    if m:
        name = m.group(1).strip()
        return engine.run_workflow(name)

    if any(p in lower for p in ["create a workflow", "create workflow", "new workflow"]):
        return (
            "To create a workflow, use the workflow engine directly. "
            "A workflow is a named sequence of steps: messages, emails, research, or Claude prompts. "
            "Example: engine.save_workflow('morning', 'Morning briefing', 'manual', None, steps)"
        )

    if "automate" in lower:
        return engine.list_workflows() and (
            "Your workflows: " + ", ".join(w["name"] for w in engine.list_workflows())
        ) or "No workflows saved yet."

    return None
