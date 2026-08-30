# tests/test_workflow_dbos_recovery.py
"""Real kill -9 crash-recovery proof for the DBOS execution layer (Task D4).

Two scenarios, each driving tests/fixtures/dbos_workflow_runner.py in a child
process pointed at temp jarvis.db / jarvis_dbos.db files:

1. A committed DBOS step is not re-executed on recovery (durability /
   exactly-once for recorded state).
2. A FIDES-gated send stays HELD on a recovered run whose taint was set by a
   step committed BEFORE the crash — proving taint threaded through DBOS's
   memoized step-return values survives the memoize-and-skip boundary.

A third scenario (Task D5) proves the specific guarantee the two scenarios
above CANNOT cover: they crash and recover with byte-identical code, but
Jarvis's self-coder edits source and restarts mid-workflow. DBOS scopes
recovery to `application_version`; its DEFAULT version is a source hash that
would change across such an edit and silently orphan the pending workflow.
`tools/workflow_dbos.py` pins `APPLICATION_VERSION` to a hardcoded constant
specifically to prevent that. `test_pinned_version_recovers_across_code_change`
drives a recover-phase child whose registered @DBOS.workflow source has
genuinely different text from the run-phase child (so DBOS's default hash
would move) and asserts recovery still completes because the pinned version
does not move. `test_default_version_orphans_pending_workflow_across_code_change`
is the contrast: the same code change under DBOS's DEFAULT (unpinned) version
leaves the workflow stuck PENDING forever, at the OLD app_version — proving
the pin is load-bearing, not a tautology.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

RUNNER = Path(__file__).parent / "fixtures" / "dbos_workflow_runner.py"


def test_dbos_committed_step_not_reexecuted_after_kill(tmp_path):
    jarvis_db = tmp_path / "jarvis.db"
    dbos_db = tmp_path / "jarvis_dbos.db"
    statedir = tmp_path / "state"
    wfid = "dbos-crash-test-1"
    counter = statedir / "counter.txt"
    marker = statedir / "marker.txt"

    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "run", "crash"]
    )
    try:
        for _ in range(400):
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists(), "child never reached step1"
        proc.kill()             # real SIGKILL mid-step1, after step0 committed
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert counter.read_text() == "x"   # step0 ran once pre-crash

    r = subprocess.run(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "recover", "crash"],
        timeout=60,
    )
    assert r.returncode == 0
    assert counter.read_text() == "x", "committed DBOS step0 was re-executed on recovery"


def test_dbos_tainted_send_held_after_kill(tmp_path):
    jarvis_db = tmp_path / "jarvis.db"
    dbos_db = tmp_path / "jarvis_dbos.db"
    statedir = tmp_path / "state"
    wfid = "dbos-crash-test-2"
    marker = statedir / "marker.txt"
    research_calls = statedir / "research_calls.txt"

    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "run", "taint"]
    )
    try:
        for _ in range(400):
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists(), "child never reached step1 (research/taint step0 never committed)"
        proc.kill()             # real SIGKILL after the tainting research step committed
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert research_calls.read_text() == "x"   # research (taint source) ran once pre-crash

    r = subprocess.run(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "recover", "taint"],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    # Committed step0 (research) must not be re-executed on recovery either.
    assert research_calls.read_text() == "x", "committed DBOS research step was re-executed on recovery"

    # The result is JSON-encoded on one "RECOVERED_RESULT=" line by the child
    # (it can contain embedded newlines from the neutralized
    # <untrusted-content> block, which would break a naive line split).
    prefix = "RECOVERED_RESULT="
    idx = r.stdout.find(prefix)
    assert idx != -1, f"no RECOVERED_RESULT line in child output:\n{r.stdout}"
    recovered_result = json.loads(r.stdout[idx + len(prefix):].strip())
    assert "HELD" in recovered_result, (
        f"tainted send was not held on recovery: {recovered_result!r}"
    )


def test_pinned_version_recovers_across_code_change(tmp_path):
    """The pin (Task D5's core claim): a pending workflow recovers to
    completion even though the recover-phase process's registered
    @DBOS.workflow source genuinely differs from the run-phase process's
    (DBOS_CODECHANGE=1 makes the runner write a textually different
    codechange_wf_mod.py before DBOS.launch() computes any version) — because
    application_version is pinned to a hardcoded constant, not derived from
    that source. If the pin were not taking effect, DBOS.retrieve_workflow(
    wfid).get_result() below would hang forever (the workflow never
    recovered) and the subprocess timeout= would fire, failing the test --
    it cannot pass vacuously.
    """
    jarvis_db = tmp_path / "jarvis.db"
    dbos_db = tmp_path / "jarvis_dbos.db"
    statedir = tmp_path / "state"
    wfid = "dbos-codechange-1"
    counter = statedir / "counter.txt"
    marker = statedir / "marker.txt"

    # run phase — un-edited generated workflow source, crash mid-step
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "run", "codechange"]
    )
    try:
        for _ in range(400):
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists(), "child never reached step1"
        proc.kill()             # real SIGKILL mid-step1, after step0 committed
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert counter.read_text() == "x"   # step0 ran once pre-crash

    # recover phase — SIMULATED CODE CHANGE (DBOS_CODECHANGE=1 -> genuinely
    # different @DBOS.workflow source text), same pinned application_version.
    env = dict(os.environ, DBOS_CODECHANGE="1")
    r = subprocess.run(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "recover", "codechange"],
        capture_output=True, text=True, timeout=60, env=env,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    # Recovery still happened despite the code change -> pinned version
    # worked; committed step0 still not re-run.
    assert counter.read_text() == "x", "committed DBOS step0 was re-executed on recovery"
    assert "RECOVERED_RESULT=" in r.stdout, f"workflow never reached a terminal state:\n{r.stdout}"


def test_default_version_orphans_pending_workflow_across_code_change(tmp_path):
    """Contrast for the pinned-recovery test above: the SAME code-change
    between crash and restart, but under DBOS's DEFAULT (unpinned) version,
    silently orphans the pending workflow instead of recovering it — no
    error, it just stays PENDING at the old app_version forever. This is what
    makes the pin non-negotiable rather than incidental. DBOS_UNPINNED=1
    makes the runner build a config with no application_version key at all
    (test-only helper in the fixture; tools/workflow_dbos.py's pinned
    build_config() is never touched).

    Does NOT call get_result() on recovery (that would hang forever on a
    genuine orphan) — instead gives the recovery thread a few seconds and
    inspects DBOS.list_workflows() status directly, per the task brief.
    """
    jarvis_db = tmp_path / "jarvis.db"
    dbos_db = tmp_path / "jarvis_dbos.db"
    statedir = tmp_path / "state"
    wfid = "dbos-codechange-orphan-1"
    counter = statedir / "counter.txt"
    marker = statedir / "marker.txt"

    # run phase — DEFAULT version, un-edited generated workflow source
    env_run = dict(os.environ, DBOS_UNPINNED="1")
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "run", "codechange"],
        env=env_run,
    )
    try:
        for _ in range(400):
            if marker.exists():
                break
            time.sleep(0.1)
        assert marker.exists(), "child never reached step1"
        proc.kill()
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert counter.read_text() == "x"   # step0 ran once pre-crash

    # recover phase — SAME simulated code change, but still DEFAULT version.
    env_recover = dict(os.environ, DBOS_UNPINNED="1", DBOS_CODECHANGE="1")
    r = subprocess.run(
        [sys.executable, str(RUNNER), str(jarvis_db), str(dbos_db), str(statedir), wfid, "recover", "codechange"],
        capture_output=True, text=True, timeout=30, env=env_recover,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "status=PENDING" in r.stdout, (
        f"expected the workflow to stay orphaned at PENDING, got:\n{r.stdout}"
    )
    # The uncompleted tail (step1) never ran because the workflow was never
    # picked up under the new default app_version -- counter unchanged.
    assert counter.read_text() == "x", "uncompleted step ran despite the workflow being orphaned"
