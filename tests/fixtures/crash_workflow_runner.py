# tests/fixtures/crash_workflow_runner.py
"""Child process for the crash-recovery test. Usage:
    python crash_workflow_runner.py <db_path> <counter_path> <marker_path> <run|resume>
"""
import sys
import time
from pathlib import Path

# Make the repo importable and point the DB at the test file BEFORE importing engine.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import memory.memory as mm

MODE_SLEEP_SECONDS = 30


def main():
    db_path, counter_path, marker_path, mode = sys.argv[1:5]
    mm.DB_PATH = Path(db_path)                      # get_connection() reads this at call time
    resumed_marker = Path(str(marker_path) + ".resumed")
    from tools.workflows import WorkflowEngine

    def notify_run(msg):
        if msg == "step0":
            with open(counter_path, "a") as f:
                f.write("x")
        elif msg == "SLEEP":
            Path(marker_path).write_text("started")   # signal parent: step0 committed, step1 live
            time.sleep(MODE_SLEEP_SECONDS)            # parent kill -9 lands here

    def notify_resume(msg):
        # If step0 were wrongly re-run on resume, this would append a second 'x'.
        if msg == "step0":
            with open(counter_path, "a") as f:
                f.write("x")
        elif msg == "SLEEP":
            resumed_marker.write_text("resumed")
        # step1 (SLEEP) returns immediately on resume — no sleep.

    steps = [{"type": "notify", "message": "step0"},
             {"type": "notify", "message": "SLEEP"}]

    if mode == "run":
        eng = WorkflowEngine(notify_fn=notify_run, mode="sqlite")
        eng.save_workflow("crashwf", "d", "manual", None, steps)
        eng.run_workflow("crashwf")                   # hangs in step1 until killed
    elif mode == "resume":
        eng = WorkflowEngine(notify_fn=notify_resume, mode="sqlite")
        for run_id in eng.store.list_interrupted():
            state = eng.store.get_state(run_id)
            eng.run_workflow(state.name, run_id=run_id)
    else:
        raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    main()
