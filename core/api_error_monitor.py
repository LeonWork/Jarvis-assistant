"""Scheduled log-only reader for the api_errors table.

api_errors (written by core/api_client.py::_log_error) was writes-only — nothing
watched it, so a burst of API failures left no trace anyone would see. This periodic
reader logs a one-line ERROR summary to the shared jarvis.brain logger whenever new
rows appear. Log-only by design: voice/proactive alerting is deferred to item 25.

The high-water mark is initialized to MAX(id) at loop start and kept in memory (not
persisted): the goal is to stop FUTURE silence, not backfill history, so only errors
that occur after boot are surfaced. This is a deliberate tradeoff for scope."""
import asyncio
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from memory.memory import get_connection
from core.brain_logging import get_brain_logger

_DEFAULT_INTERVAL = 300  # seconds; API errors aren't urgent — 5 min is plenty


def current_high_water() -> int:
    try:
        conn = get_connection()
        row = conn.execute("SELECT MAX(id) FROM api_errors").fetchone()
        conn.close()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        return 0  # table may not exist yet; treat as empty


def check_once(high_water: int) -> tuple[int, int]:
    """Read api_errors rows with id > high_water. If any, log ONE ERROR summary and
    return (new_count, new_high_water). If none, stay silent and return (0, high_water)."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT id, error_type, model FROM api_errors WHERE id > ? ORDER BY id",
            (high_water,),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return 0, high_water
    new_high = rows[-1][0]
    latest_type, latest_model = rows[-1][1], rows[-1][2]
    get_brain_logger().error(
        "%d new API error(s) since last check; latest: %s (%s)",
        len(rows), latest_type, latest_model,
    )
    return len(rows), new_high


async def start_monitor_loop(interval: int = _DEFAULT_INTERVAL) -> None:
    """Entrypoint: init high-water to the current max id, then tick check_once forever.
    One tick failure never kills the loop; CancelledError propagates for clean shutdown."""
    high_water = current_high_water()
    print(f"🩺 API-error monitor running (tick every {interval}s, "
          f"high-water={high_water})")
    try:
        while True:
            try:
                _, high_water = check_once(high_water)
            except Exception as e:
                print(f"[api-error-monitor] tick error: {e}")
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        print("🩺 API-error monitor stopped")
        raise
