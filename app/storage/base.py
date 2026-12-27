from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .. import __version__
from ..settings_schema import SETTING_BY_KEY, default_settings
from ..utils import to_iso, utcnow


LOG_COLUMNS = (
    "created_at", "chat_id", "chat_title", "message_id", "user_id", "username",
    "display_name", "actor_type", "sender_chat_id", "sender_chat_title",
    "forward_origin", "source", "original_text", "normalized_text", "is_ad",
    "score", "threshold", "category", "reason", "model", "cached",
    "prefilter_reason", "media_type", "media_file_id", "media_file_unique_id",
    "punishment", "delete_ok", "delete_error", "punishment_ok",
    "punishment_error", "strike_applied", "restored_at", "restored_by",
    "restored_message_id", "feedback_recorded",
)

LOG_UPDATE_COLUMNS = set(LOG_COLUMNS) - {"created_at", "chat_id", "message_id", "user_id", "actor_type", "source"}

METRIC_FIELDS = (
    "total_messages", "prefilter_skipped", "model_calls", "cache_hits",
    "ai_failures", "ads_detected", "deleted", "muted", "banned",
    "pool_restricted", "restored", "alerts_sent",
)

CLAIM_TTL_SECONDS = 600


class DatabaseCore:
    def __init__(self, path: str | Path, *, defaults: dict[str, Any] | None = None) -> None:
        self.path = str(path)
        self.defaults = dict(defaults) if defaults else default_settings()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self, *, isolation_level: str | None = "") -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=isolation_level)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _initialize(self) -> None:
        schema = (Path(__file__).resolve().parents[1] / "schema.sql").read_text(encoding="utf-8")
        init_conn = self._connect(isolation_level=None)
        try:
            init_conn.execute("PRAGMA journal_mode=WAL")
            init_conn.executescript(schema)
        finally:
            init_conn.close()
        with self._transaction() as conn:
            metric_columns = {row["name"] for row in conn.execute("PRAGMA table_info(metrics_daily)")}
            if "alerts_sent" not in metric_columns:
                # Existing volumes predate the alert counter; keep their metrics.
                conn.execute(
                    "ALTER TABLE metrics_daily ADD COLUMN alerts_sent INTEGER NOT NULL DEFAULT 0"
                )
            ticket_columns = {row["name"] for row in conn.execute("PRAGMA table_info(tickets)")}
            for column, definition in (
                ("auto_ai_review", "INTEGER NOT NULL DEFAULT 1"),
                ("notified_at", "TEXT"),
            ):
                if column not in ticket_columns:
                    conn.execute(f"ALTER TABLE tickets ADD COLUMN {column} {definition}")
            conn.execute("PRAGMA user_version=1")
            now = to_iso(utcnow())
            conn.execute(
                "INSERT OR IGNORE INTO service_config(id, updated_at, updated_by) VALUES(1, ?, ?)",
                (now, "bootstrap"),
            )
            for key, spec in SETTING_BY_KEY.items():
                value = self.defaults.get(key, spec.default)
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value, updated_at, updated_by) VALUES(?, ?, ?, ?)",
                    (key, json.dumps(value), now, "bootstrap"),
                )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (now, "system", "boot", __version__, "schema ready"),
            )


def _id_filter(column: str, ids: list[int] | set[int] | tuple[int, ...]) -> tuple[str, list[int]]:
    values = sorted({int(value) for value in ids})
    if not values:
        return "0", []
    return f"{column} IN ({', '.join('?' for _ in values)})", values


def _normalize_page(page: int, total: int, page_size: int) -> int:
    """Clamp a requested page to the range that actually contains rows."""
    page = max(page, 1)
    pages = max(1, (total + page_size - 1) // page_size)
    return min(page, pages)


def _paged(items: list[dict[str, Any]], total: int, page: int, page_size: int) -> dict[str, Any]:
    pages = max(1, (total + page_size - 1) // page_size)
    return {
        "items": items,
        "total": total,
        "page": _normalize_page(page, total, page_size),
        "pages": pages,
        "page_size": page_size,
    }
