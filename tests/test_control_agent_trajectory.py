import agents.control_agent as ca


class _Block:
    def __init__(self, type, text=None):
        self.type = type
        self.text = text


class _Response:
    content = [_Block("text", "Done safely.")]
    stop_reason = "end_turn"


class _FakeStore:
    def __init__(self):
        self.started = []
        self.finished = []

    def start(self, goal, prompt):
        self.started.append((goal, prompt))
        return "run-1"

    def finish(self, run_id, **kwargs):
        self.finished.append((run_id, kwargs))


def test_agent_persists_terminal_trajectory(monkeypatch):
    store = _FakeStore()
    agent = ca.ControlAgent(trajectory_store=store)
    monkeypatch.setattr(ca, "call_claude", lambda **_kwargs: _Response())

    result = agent.do("check current state")

    assert result == "Done safely."
    assert store.started[0][0] == "check current state"
    assert "VERIFY before" in store.started[0][1]
    assert store.finished[0][0] == "run-1"
    assert store.finished[0][1]["status"] == "completed"
    assert store.finished[0][1]["receipt"]["verified"] is True
