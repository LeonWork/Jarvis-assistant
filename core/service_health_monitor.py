"""OS-supervised health check for the com.jarvis.assistant launchd job.

Jarvis's internal `/health` endpoint only proves the process is alive *from
inside itself*. If launchd tears the job down — a crash, an exit-78 plist
regression, or the open BTM plist-disappearance issue (memory entries 6/13)
garbage-collecting the LaunchAgent — nothing in-process can report it, because
the reporter dies with the process. So, unlike core/api_error_monitor.py (which
this mirrors in *logging discipline* — log-only, durable table, no remediation),
this check must run in a SEPARATE process supervised by its own launchd agent
(com.jarvis.healthcheck, StartInterval one-shot). It reads the launchd job's
runtime state via `launchctl print`, and records any state transition
(running → stopped, unload, unexpected restart, recovery) to the service_health
table so a silent teardown leaves a durable trace.

Detection/logging only — auto-restart/remediation is a deliberate follow-up, out
of scope here (same scope discipline as api_error_monitor).

State, unlike api_error_monitor's in-memory high-water, is persisted IN the table
(the last row is the prior state): each StartInterval tick is a fresh process, so
there is no in-memory continuity to carry a baseline forward."""
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection
from core.brain_logging import get_brain_logger

DEFAULT_LABEL = "com.jarvis.assistant"
_PRINT_TIMEOUT = 10  # seconds; launchctl print is local and fast


def _ensure_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS service_health (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ts         TEXT    NOT NULL,
            label      TEXT    NOT NULL,
            event      TEXT    NOT NULL,
            status     TEXT    NOT NULL,
            pid        INTEGER,
            last_exit  INTEGER,
            detail     TEXT
        )
        """
    )
    conn.commit()


def _run_launchctl_print(label: str, uid: int | None = None) -> tuple[int, str]:
    """Return (returncode, combined-text) of `launchctl print gui/<uid>/<label>`.
    A non-zero return code means launchd has no such service (unloaded/absent)."""
    uid = os.getuid() if uid is None else uid
    try:
        p = subprocess.run(
            ["launchctl", "print", f"gui/{uid}/{label}"],
            capture_output=True, text=True, timeout=_PRINT_TIMEOUT,
        )
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # launchctl missing/hung — treat as unknown, not a crash
        return 1, f"launchctl print failed: {e}"


def parse_job_state(rc: int, text: str) -> dict:
    """Parse `launchctl print` output into {present, running, pid, last_exit}.

    rc != 0 → the service is absent (unloaded/booted-out). Otherwise read the
    `state = …`, `pid = …` and `last exit code = …` lines. last_exit is an int
    only when numeric ("(never exited)" and the like stay None."""
    if rc != 0:
        return {"present": False, "running": False, "pid": None, "last_exit": None}

    m_state = re.search(r"^\s*state\s*=\s*(\S+)", text, re.MULTILINE)
    running = bool(m_state) and m_state.group(1).strip().lower() == "running"

    m_pid = re.search(r"^\s*pid\s*=\s*(\d+)", text, re.MULTILINE)
    pid = int(m_pid.group(1)) if m_pid else None

    m_exit = re.search(r"^\s*last exit code\s*=\s*(-?\d+)", text, re.MULTILINE)
    last_exit = int(m_exit.group(1)) if m_exit else None

    return {"present": True, "running": running, "pid": pid, "last_exit": last_exit}


def canonical_status(state: dict) -> str:
    """Collapse a parsed state to a comparable status token. A running job carries
    its pid so a relaunch (pid change) reads as a distinct status → 'restarted'."""
    if not state.get("present"):
        return "absent"
    if state.get("running"):
        return f"running:{state.get('pid')}"
    return "stopped"


def classify_event(prev_status: str | None, new_status: str) -> str:
    """Name the transition. prev_status None = the table's first observation."""
    if prev_status is None:
        return "baseline"
    if new_status == "absent":
        return "unloaded"
    if new_status == "stopped":
        return "stopped"
    # new_status is running:<pid>
    if prev_status.startswith("running:"):
        return "restarted"      # was running under a different pid
    return "recovered"          # came back from stopped/absent


def read_job_state(label: str = DEFAULT_LABEL, uid: int | None = None) -> dict:
    rc, text = _run_launchctl_print(label, uid)
    return parse_job_state(rc, text)


def check_once(conn, label: str = DEFAULT_LABEL, state: dict | None = None,
               now: str | None = None) -> dict | None:
    """Read the job's current state, compare to the last recorded status for this
    label, and if it changed, insert one service_health row and log it. Returns
    the recorded event dict, or None when nothing changed.

    `state` (parsed dict) and `conn` are injectable so tests never shell out."""
    _ensure_table(conn)
    if state is None:
        state = read_job_state(label)
    new_status = canonical_status(state)

    prev = conn.execute(
        "SELECT status FROM service_health WHERE label = ? ORDER BY id DESC LIMIT 1",
        (label,),
    ).fetchone()
    prev_status = prev[0] if prev else None

    if prev_status == new_status:
        return None  # steady state — stay silent, like api_error_monitor

    event = classify_event(prev_status, new_status)
    ts = now or datetime.now().isoformat(timespec="seconds")
    detail = f"{prev_status or '∅'} → {new_status}"
    conn.execute(
        "INSERT INTO service_health (ts, label, event, status, pid, last_exit, detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ts, label, event, new_status, state.get("pid"), state.get("last_exit"), detail),
    )
    conn.commit()

    log = get_brain_logger()
    msg = "launchd job %s: %s (%s)"
    if event in ("stopped", "unloaded"):
        log.error(msg, label, event, detail)
    elif event == "restarted":
        log.warning(msg, label, event, detail)
    else:  # baseline, recovered
        log.info(msg, label, event, detail)

    return {"event": event, "status": new_status, "detail": detail,
            "pid": state.get("pid"), "last_exit": state.get("last_exit")}


def main() -> int:
    """One-shot entrypoint invoked by the com.jarvis.healthcheck StartInterval
    agent: check once against the shared jarvis.db, then exit."""
    conn = get_connection()
    try:
        ev = check_once(conn, DEFAULT_LABEL)
    finally:
        conn.close()
    if ev:
        print(f"🩺 service-health: {DEFAULT_LABEL} {ev['event']} ({ev['detail']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
