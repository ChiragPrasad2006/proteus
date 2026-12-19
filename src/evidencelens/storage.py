"""Lightweight SQLite persistence for EvidenceLens runs and stage outputs."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from pydantic import BaseModel


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class EvidenceStore:
    """SQLite store using WAL mode and enforced foreign keys."""

    def __init__(self, db_path: str | Path = "evidencelens.db") -> None:
        self.db_path = Path(db_path)
        if self.db_path.parent and str(self.db_path.parent) not in ("", "."):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def init_db(self) -> None:
        """Create tables and indexes if they do not exist."""
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    query TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stage_outputs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                    stage_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    model_used TEXT,
                    prompt_tokens INT,
                    completion_tokens INT,
                    latency_ms REAL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_stage_outputs_run
                    ON stage_outputs(run_id, id);
                """
            )

    def create_run(
        self,
        query: str,
        mode: str,
        run_id: str | None = None,
        status: str = "PENDING",
    ) -> dict[str, Any]:
        """Insert a new run row and return it."""
        run_id = run_id or str(uuid.uuid4())
        timestamp = _now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO runs (run_id, query, mode, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, query, mode, status, timestamp, timestamp),
            )
        return {
            "run_id": run_id,
            "query": query,
            "mode": mode,
            "status": status,
            "created_at": timestamp,
            "updated_at": timestamp,
        }

    def save_stage_output(
        self,
        run_id: str,
        stage_name: str,
        payload: BaseModel,
        *,
        model_used: str | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        latency_ms: float | None = None,
    ) -> int:
        """Serialize a Pydantic payload with ``model_dump_json`` and store it."""
        if not isinstance(payload, BaseModel):
            raise TypeError("payload must be a Pydantic BaseModel")
        if model_used is None:
            candidate = getattr(payload, "model_used", None)
            if isinstance(candidate, str):
                model_used = candidate
        payload_json = payload.model_dump_json()
        timestamp = _now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO stage_outputs (
                    run_id, stage_name, payload_json, model_used,
                    prompt_tokens, completion_tokens, latency_ms, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    stage_name,
                    payload_json,
                    model_used,
                    prompt_tokens,
                    completion_tokens,
                    latency_ms,
                    timestamp,
                ),
            )
            return int(cursor.lastrowid)

    def get_run_stages(self, run_id: str) -> list[dict[str, Any]]:
        """Return all stage outputs for a run in insertion order."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM stage_outputs WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        stages: list[dict[str, Any]] = []
        for row in rows:
            stage = dict(row)
            stage["payload"] = json.loads(stage["payload_json"])
            stages.append(stage)
        return stages

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Return one run row, or ``None`` when it does not exist."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return dict(row) if row else None

    def update_run_status(self, run_id: str, status: str) -> bool:
        """Update a run's status and ``updated_at``. Returns True if a row changed."""
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                (status, _now(), run_id),
            )
            return cursor.rowcount > 0
