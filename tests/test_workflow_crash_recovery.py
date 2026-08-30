# tests/test_workflow_crash_recovery.py
import subprocess
import sys
import time
from pathlib import Path

RUNNER = Path(__file__).parent / "fixtures" / "crash_workflow_runner.py"


def test_committed_step_not_reexecuted_after_kill(tmp_path):
    db = tmp_path / "crash.db"
    counter = tmp_path / "counter.txt"
    marker = tmp_path / "marker.txt"

    # Run 1: starts the workflow; step0 commits, step1 writes marker then sleeps.
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(db), str(counter), str(marker), "run"]
    )
    try:
        for _ in range(300):                    # wait up to ~30s for step1 to start
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists(), "child never reached step1"
        proc.kill()                             # SIGKILL mid-step1 (before step 1 can record_step)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert counter.read_text() == "x"           # step0 ran exactly once pre-crash

    # Run 2: resume. Committed step0 must be skipped; counter must stay at one 'x'.
    result = subprocess.run(
        [sys.executable, str(RUNNER), str(db), str(counter), str(marker), "resume"],
        timeout=30,
    )
    assert result.returncode == 0
    assert counter.read_text() == "x", "committed step0 was re-executed on resume"
    resumed_marker = Path(str(marker) + ".resumed")
    assert resumed_marker.exists(), "resume did not execute the uncompleted step (step 1)"
