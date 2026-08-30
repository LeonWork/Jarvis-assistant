"""Authenticated client for the native Jarvis Mac Bridge."""

from __future__ import annotations

import json
import os
import socket
import uuid
from pathlib import Path
from typing import Any


class MacBridgeError(RuntimeError):
    pass


class MacBridgeClient:
    def __init__(self, host: str = "127.0.0.1", port: int | None = None,
                 token_path: Path | None = None, timeout: float = 8.0):
        self.host = host
        self.port = port or int(os.getenv("JARVIS_MAC_BRIDGE_PORT", "18790"))
        self.token_path = token_path or (
            Path.home() / "Library" / "Application Support" / "Jarvis" / "bridge.token"
        )
        self.timeout = timeout

    def _token(self) -> str:
        try:
            token = self.token_path.read_text().strip()
        except OSError as exc:
            raise MacBridgeError(f"Mac Bridge token unavailable: {exc}") from exc
        if len(token) < 32:
            raise MacBridgeError("Mac Bridge token is invalid")
        return token

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        request = {
            "id": str(uuid.uuid4()),
            "token": self._token(),
            "method": method,
            "params": params or {},
        }
        payload = json.dumps(request, separators=(",", ":")).encode() + b"\n"
        chunks: list[bytes] = []
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.sendall(payload)
                while True:
                    chunk = sock.recv(65_536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
        except OSError as exc:
            raise MacBridgeError(f"Mac Bridge is unavailable: {exc}") from exc
        try:
            response = json.loads(b"".join(chunks).split(b"\n", 1)[0])
        except (ValueError, IndexError) as exc:
            raise MacBridgeError("Mac Bridge returned invalid JSON") from exc
        if not response.get("ok"):
            raise MacBridgeError(str(response.get("error") or "Mac Bridge request failed"))
        return response.get("result")

    def ping(self) -> dict[str, Any]:
        return self.call("ping")

    def capabilities(self) -> dict[str, Any]:
        return self.call("capabilities")

    def snapshot(self, app: str | None = None, max_nodes: int = 500) -> dict[str, Any]:
        return self.call("ui.snapshot", {"app": app or "", "max_nodes": max_nodes})

    def perform(self, handle: str, action: str = "press", value: str | None = None):
        params = {"handle": handle, "action": action}
        if value is not None:
            params["value"] = value
        return self.call("ui.perform", params)

    def available(self) -> bool:
        try:
            self.ping()
            return True
        except MacBridgeError:
            return False


def summarize_snapshot(snapshot: dict[str, Any], limit: int = 120) -> str:
    lines = [
        f"Native UI snapshot: {snapshot.get('app', 'Unknown')} "
        f"(pid {snapshot.get('pid', '?')})"
    ]
    for node in snapshot.get("nodes", [])[:limit]:
        parts = [f"handle={node.get('handle')}", str(node.get("role", "element"))]
        for key in ("title", "label", "value"):
            value = node.get(key)
            if value not in (None, ""):
                parts.append(f"{key}={str(value)[:160]!r}")
        actions = node.get("actions") or []
        if actions:
            parts.append(f"actions={','.join(map(str, actions[:8]))}")
        lines.append(" | ".join(parts))
    if snapshot.get("truncated"):
        lines.append("[snapshot truncated]")
    return "\n".join(lines)
