import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

from tools.mac_bridge_client import MacBridgeClient, MacBridgeError, summarize_snapshot


class _SocketDouble:
    def __init__(self, token, result):
        self.token = token
        self.result = result
        self.response = b""

    def __enter__(self): return self
    def __exit__(self, *_): return False

    def sendall(self, payload):
        request = json.loads(payload.split(b"\n", 1)[0])
        response = ({"id": request["id"], "ok": True, "result": self.result}
                    if request["token"] == self.token else
                    {"id": request["id"], "ok": False, "error": "unauthorized"})
        self.response = json.dumps(response).encode() + b"\n"

    def recv(self, _):
        response, self.response = self.response, b""
        return response


def test_authenticated_rpc_round_trip(tmp_path, monkeypatch):
    token = "x" * 44
    token_path = tmp_path / "token"
    token_path.write_text(token)
    fake = _SocketDouble(token, {"version": "0.1.0"})
    monkeypatch.setattr("tools.mac_bridge_client.socket.create_connection", lambda *_args, **_kw: fake)
    client = MacBridgeClient(port=18790, token_path=token_path)
    assert client.ping()["version"] == "0.1.0"


def test_missing_token_is_explicit(tmp_path):
    client = MacBridgeClient(port=1, token_path=tmp_path / "missing")
    with pytest.raises(MacBridgeError, match="token unavailable"):
        client.ping()


def test_snapshot_summary_includes_actionable_handles():
    text = summarize_snapshot({
        "app": "Notes", "pid": 42,
        "nodes": [{"handle": "abc", "role": "AXButton", "title": "New Note", "actions": ["AXPress"]}],
    })
    assert "handle=abc" in text
    assert "New Note" in text
