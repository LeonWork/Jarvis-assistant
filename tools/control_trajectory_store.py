"""Private, opt-in trajectory storage for Mac-control prompt optimization."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable
from typing import Any

from memory.memory import get_connection


_SECRET_KEY = re.compile(
    r"(?i)(?:password|passcode|secret|token|api[_-]?key|authorization|cookie|credential)"
)
_SECRET_TEXT = re.compile(
    r"(?i)(?:bearer\s+[a-z0-9._~+/=-]{12,}|sk-[a-z0-9_-]{12,}|"
    r"(?:api[_-]?key|token|password)\s*[:=]\s*[^\s,;]+)"
)


def prompt_version(prompt: str) -> str:
    """Stable identifier for the exact control prompt used by a run."""
    return hashlib.sha256(prompt.encode("utf-8", errors="replace")).hexdigest()[:16]


def sanitize_receipt(value: Any, *, parent_tool: str = "") -> Any:
    """Remove likely credentials and typed text before a receipt reaches SQLite."""
    if isinstance(value, dict):
        tool = str(value.get("tool", parent_tool))
        clean: dict[str, Any] = {}
        for key, item in value.items():
            if _SECRET_KEY.search(str(key)):
                clean[key] = "<redacted>"
            elif key == "arguments" and tool == "type_text":
                clean[key] = "<redacted typed text>"
            else:
                clean[key] = sanitize_receipt(item, parent_tool=tool)
        return clean
    if isinstance(value, list):
        return [sanitize_receipt(item, parent_tool=parent_tool) for item in value]
    if isinstance(value, str):
        return _SECRET_TEXT.sub("<redacted>", value)
    return value


class ControlTrajectoryStore:
    """Store local control outcomes; only explicitly approved rows become eval data."""

    def __init__(self, connect: Callable[[], Any] | None = None):
        self._connect = connect or get_connection
        self._ensure_schema()

    def _connection(self):
        conn = self._connect()
        try:
            import sqlite3
            conn.row_factory = sqlite3.Row
        except Exception:
            pass
        return conn

    def _ensure_schema(self) -> None:
        conn = self._connection()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS control_trajectories (
                    run_id TEXT PRIMARY KEY,
                    started_at REAL NOT NULL,
                    completed_at REAL,
                    prompt_version TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    goal_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    final_result TEXT,
                    receipt_json TEXT,
                    quality_score REAL,
                    efficiency_score REAL,
                    feedback TEXT,
                    approved_for_optimization INTEGER NOT NULL DEFAULT 0,
                    dataset_split TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_control_trajectories_approved
                ON control_trajectories(approved_for_optimization, dataset_split, completed_at)
                """
            )
            conn.commit()
        finally:
            conn.close()

    def start(self, goal: str, prompt: str) -> str:
        run_id = uuid.uuid4().hex
        conn = self._connection()
        try:
            conn.execute(
                """
                INSERT INTO control_trajectories
                    (run_id, started_at, prompt_version, goal, goal_sha256)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    time.time(),
                    prompt_version(prompt),
                    goal,
                    hashlib.sha256(goal.encode("utf-8", errors="replace")).hexdigest(),
                ),
            )
            conn.commit()
            return run_id
        finally:
            conn.close()

    def finish(self, run_id: str, *, status: str, final_result: str,
               receipt: dict[str, Any]) -> None:
        clean_receipt = sanitize_receipt(receipt)
        failures = int(clean_receipt.get("failed_actions", 0) or 0)
        verified = bool(clean_receipt.get("verified", False))
        quality = 1.0 if status == "completed" and verified else 0.0
        efficiency = round(1.0 / (1.0 + failures), 4)
        feedback = self._feedback(status, clean_receipt)
        conn = self._connection()
        try:
            cursor = conn.execute(
                """
                UPDATE control_trajectories
                SET completed_at = ?, status = ?, final_result = ?, receipt_json = ?,
                    quality_score = ?, efficiency_score = ?, feedback = ?
                WHERE run_id = ?
                """,
                (
                    time.time(), status, final_result[:2000],
                    json.dumps(clean_receipt, ensure_ascii=False, sort_keys=True),
                    quality, efficiency, feedback, run_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown control trajectory: {run_id}")
            conn.commit()
        finally:
            conn.close()

    def approve(self, run_id: str, split: str) -> None:
        if split not in {"train", "val"}:
            raise ValueError("split must be 'train' or 'val'")
        conn = self._connection()
        try:
            cursor = conn.execute(
                """
                UPDATE control_trajectories
                SET approved_for_optimization = 1, dataset_split = ?
                WHERE run_id = ? AND status != 'running'
                """,
                (split, run_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown or incomplete control trajectory: {run_id}")
            conn.commit()
        finally:
            conn.close()

    def revoke(self, run_id: str) -> None:
        conn = self._connection()
        try:
            cursor = conn.execute(
                """
                UPDATE control_trajectories
                SET approved_for_optimization = 0, dataset_split = NULL
                WHERE run_id = ?
                """,
                (run_id,),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown control trajectory: {run_id}")
            conn.commit()
        finally:
            conn.close()

    def list_approved(self, split: str) -> list[dict[str, Any]]:
        if split not in {"train", "val"}:
            raise ValueError("split must be 'train' or 'val'")
        return self._query(
            """
            SELECT * FROM control_trajectories
            WHERE approved_for_optimization = 1 AND dataset_split = ?
            ORDER BY completed_at ASC
            """,
            (split,),
        )

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._query(
            "SELECT * FROM control_trajectories ORDER BY started_at DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        )

    def _query(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        conn = self._connection()
        try:
            rows = conn.execute(sql, params).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                raw = item.pop("receipt_json", None)
                item["receipt"] = json.loads(raw) if raw else {}
                item["approved_for_optimization"] = bool(item["approved_for_optimization"])
                result.append(item)
            return result
        finally:
            conn.close()

    @staticmethod
    def _feedback(status: str, receipt: dict[str, Any]) -> str:
        failures = int(receipt.get("failed_actions", 0) or 0)
        families = ", ".join(receipt.get("attempted_families", [])) or "none"
        if receipt.get("recovery_exhausted"):
            return f"Recovery budget exhausted after {failures} failures; tried: {families}."
        if status == "completed" and receipt.get("verified"):
            if failures:
                return f"Verified success after recovering from {failures} failures; tried: {families}."
            return f"Verified success; strategy families: {families}."
        if not receipt.get("verified"):
            return f"Run ended without a verified outcome; strategy families: {families}."
        return f"Run ended with status {status}; strategy families: {families}."
