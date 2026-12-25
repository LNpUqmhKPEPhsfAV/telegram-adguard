from __future__ import annotations

import json
import hashlib
import os
import re
import secrets
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from . import __version__
from .settings_schema import SETTING_BY_KEY, default_settings, merge_stored_settings, validate_settings_patch
from .utils import local_day_bounds, to_iso, truncate, utcnow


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


class Database:
    def __init__(self, path: str | Path, *, defaults: dict[str, Any] | None = None) -> None:
        self.path = str(path)
        self.defaults = dict(defaults) if defaults else default_settings()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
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
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self._transaction() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(schema)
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

    # ------------------------------------------------------------------ settings
    def get_settings(
        self, conn: sqlite3.Connection | None = None, *, chat_id: int | None = None
    ) -> dict[str, Any]:
        """Return global settings, optionally merged with one group's overrides."""
        def read(c: sqlite3.Connection) -> dict[str, Any]:
            rows = c.execute("SELECT key, value FROM settings").fetchall()
            current = merge_stored_settings(self.defaults, {row["key"]: row["value"] for row in rows})
            if chat_id is not None:
                grows = c.execute(
                    "SELECT key, value FROM group_settings WHERE chat_id=?", (chat_id,)
                ).fetchall()
                current = merge_stored_settings(current, {row["key"]: row["value"] for row in grows})
            return current

        if conn is not None:
            return read(conn)
        with self._reader() as reader:
            return read(reader)

    def get_group_overrides(self, chat_id: int) -> dict[str, Any]:
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT key, value FROM group_settings WHERE chat_id=?", (chat_id,)
            ).fetchall()
        result: dict[str, Any] = {}
        for row in rows:
            spec = SETTING_BY_KEY.get(row["key"])
            if spec is not None:
                result[row["key"]] = spec.from_db(row["value"])
        return result

    def update_settings(
        self, patch: dict[str, Any], actor: str, *, chat_id: int | None = None
    ) -> dict[str, Any]:
        with self._transaction() as conn:
            current = self.get_settings(conn, chat_id=chat_id)
            merged = validate_settings_patch(patch, current)
            now = to_iso(utcnow())
            for key, value in patch.items():
                validated = merged[key]
                if chat_id is None:
                    conn.execute(
                        "INSERT INTO settings(key, value, updated_at, updated_by) VALUES(?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                        (key, json.dumps(validated), now, actor),
                    )
                else:
                    conn.execute(
                        "INSERT INTO group_settings(chat_id, key, value, updated_at, updated_by) VALUES(?, ?, ?, ?, ?) "
                        "ON CONFLICT(chat_id, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                        (chat_id, key, json.dumps(validated), now, actor),
                    )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (
                    now, actor,
                    "settings.update" if chat_id is None else "group_settings.update",
                    "global" if chat_id is None else str(chat_id),
                    json.dumps({k: merged[k] for k in patch}, ensure_ascii=False),
                ),
            )
            return merged

    def reset_group_settings(self, chat_id: int, actor: str) -> int:
        with self._transaction() as conn:
            removed = conn.execute(
                "DELETE FROM group_settings WHERE chat_id=?", (chat_id,)
            ).rowcount
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (to_iso(utcnow()), actor, "group_settings.reset", str(chat_id), f"removed={removed}"),
            )
        return removed

    def add_audit(self, actor: str, action: str, target: str | None = None, details: str = "") -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (to_iso(utcnow()), actor, action, target, details),
            )

    # ----------------------------------------------------------- service config
    SERVICE_CONFIG_COLUMNS = {
        "bot_token_enc", "bot_token_hint", "ai_api_key_enc", "ai_api_key_hint",
        "ai_base_url", "ai_model",
    }

    def get_service_config(self) -> dict[str, Any]:
        """Return the single WebUI-managed bootstrap config row (never env values)."""
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM service_config WHERE id=1").fetchone()
        return dict(row) if row else {}

    def update_service_config(self, actor: str, **fields: str) -> dict[str, Any]:
        """Persist allowed connection fields and write a secret-free audit entry."""
        unknown = set(fields) - self.SERVICE_CONFIG_COLUMNS
        if unknown:
            raise ValueError(f"未知配置字段: {', '.join(sorted(unknown))}")
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM service_config WHERE id=1").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO service_config(id, updated_at, updated_by) VALUES(1, '', 'bootstrap')"
                )
            now = to_iso(utcnow())
            if fields:
                assignments = ", ".join(f"{column}=?" for column in fields)
                conn.execute(
                    f"UPDATE service_config SET {assignments}, updated_at=?, updated_by=? WHERE id=1",
                    (*fields.values(), now, actor),
                )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (
                    now, actor, "service_config.update", "connections",
                    ", ".join(sorted(fields)) or "no changes",
                ),
            )
            updated = conn.execute("SELECT * FROM service_config WHERE id=1").fetchone()
            return dict(updated) if updated else {}

    def recent_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    # -------------------------------------------------------------------- groups
    def upsert_group(
        self, conn: sqlite3.Connection, chat_id: int, title: str | None, username: str | None, now: str
    ) -> None:
        conn.execute(
            "INSERT INTO groups(chat_id, title, username, created_at, updated_at) VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, username=excluded.username, updated_at=excluded.updated_at",
            (chat_id, title, username, now, now),
        )

    def list_groups(self, *, chat_ids: list[int] | set[int] | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM groups"
        params: list[Any] = []
        if chat_ids is not None:
            clause, params = _id_filter("chat_id", chat_ids)
            sql += f" WHERE {clause}"
        sql += " ORDER BY updated_at DESC"
        with self._reader() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def register_group(
        self, chat_id: int, title: str | None, username: str | None, *, now: datetime | None = None
    ) -> None:
        """Record a group without counting a message (used by join-request-only groups)."""
        with self._transaction() as conn:
            self.upsert_group(conn, chat_id, title, username, to_iso(now or utcnow()))

    def register_message(
        self,
        *,
        chat_id: int,
        chat_title: str | None,
        chat_username: str | None,
        user_id: int,
        username: str | None,
        display_name: str | None,
        now: datetime,
        count_message: bool = True,
    ) -> dict[str, Any]:
        """Upsert group/member and optionally count this event. Returns post-update member state."""
        stamp = to_iso(now)
        increment = 1 if count_message else 0
        with self._transaction() as conn:
            self.upsert_group(conn, chat_id, chat_title, chat_username, stamp)
            row = conn.execute(
                "SELECT * FROM members WHERE chat_id=? AND user_id=?", (chat_id, user_id)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO members(chat_id, user_id, username, display_name, first_seen_at, joined_at, "
                    "last_seen_at, message_count) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (chat_id, user_id, username, display_name, stamp, stamp, stamp, increment),
                )
            else:
                conn.execute(
                    "UPDATE members SET username=?, display_name=?, last_seen_at=?, message_count=message_count+? "
                    "WHERE chat_id=? AND user_id=?",
                    (username, display_name, stamp, increment, chat_id, user_id),
                )
            row = conn.execute(
                "SELECT * FROM members WHERE chat_id=? AND user_id=?", (chat_id, user_id)
            ).fetchone()
        return dict(row)

    def record_member_join(
        self,
        *,
        chat_id: int,
        chat_title: str | None,
        chat_username: str | None,
        user_id: int,
        username: str | None,
        display_name: str | None,
        joined_at: datetime,
    ) -> dict[str, Any]:
        stamp = to_iso(joined_at)
        with self._transaction() as conn:
            self.upsert_group(conn, chat_id, chat_title, chat_username, stamp)
            conn.execute(
                "INSERT INTO members(chat_id, user_id, username, display_name, first_seen_at, joined_at, "
                "last_seen_at, message_count) VALUES(?, ?, ?, ?, ?, ?, NULL, 0) "
                "ON CONFLICT(chat_id, user_id) DO UPDATE SET username=excluded.username, "
                "display_name=excluded.display_name, joined_at=excluded.joined_at, message_count=0",
                (chat_id, user_id, username, display_name, stamp, stamp),
            )
            row = conn.execute(
                "SELECT * FROM members WHERE chat_id=? AND user_id=?", (chat_id, user_id)
            ).fetchone()
        return dict(row)

    def get_member(self, chat_id: int, user_id: int) -> dict[str, Any] | None:
        with self._reader() as conn:
            row = conn.execute(
                "SELECT * FROM members WHERE chat_id=? AND user_id=?", (chat_id, user_id)
            ).fetchone()
        return dict(row) if row else None

    # ----------------------------------------------------------------- whitelist
    def is_whitelisted(self, chat_id: int, user_id: int, now: datetime | None = None) -> bool:
        now = now or utcnow()
        with self._reader() as conn:
            row = conn.execute(
                "SELECT 1 FROM whitelist WHERE user_id=? AND (chat_id IS NULL OR chat_id=?) "
                "AND (expires_at IS NULL OR expires_at > ?) LIMIT 1",
                (user_id, chat_id, to_iso(now)),
            ).fetchone()
        return row is not None

    def get_whitelist(self, whitelist_id: int) -> dict[str, Any] | None:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM whitelist WHERE id=?", (whitelist_id,)).fetchone()
        return dict(row) if row else None

    def add_whitelist(
        self,
        *,
        chat_id: int | None,
        user_id: int,
        username: str | None,
        reason: str,
        added_by: str,
        expires_at: datetime | None,
    ) -> int:
        now = to_iso(utcnow())
        with self._transaction() as conn:
            if chat_id is None:
                scope_sql, scope_params = "chat_id IS NULL", []
            else:
                scope_sql, scope_params = "chat_id=?", [chat_id]
            existing = conn.execute(
                f"SELECT id FROM whitelist WHERE user_id=? AND {scope_sql} "
                "AND (expires_at IS NULL OR expires_at > ?) ORDER BY id DESC LIMIT 1",
                (user_id, *scope_params, now),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE whitelist SET username=?, reason=?, added_by=?, created_at=?, expires_at=? WHERE id=?",
                    (username, reason, added_by, now, to_iso(expires_at) if expires_at else None, existing["id"]),
                )
                whitelist_id = int(existing["id"])
            else:
                cur = conn.execute(
                    "INSERT INTO whitelist(chat_id, user_id, username, reason, added_by, created_at, expires_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (chat_id, user_id, username, reason, added_by, now, to_iso(expires_at) if expires_at else None),
                )
                whitelist_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (now, added_by, "whitelist.add", str(user_id), reason),
            )
        return whitelist_id

    def remove_whitelist(self, whitelist_id: int, actor: str) -> bool:
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM whitelist WHERE id=?", (whitelist_id,)).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM whitelist WHERE id=?", (whitelist_id,))
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (to_iso(utcnow()), actor, "whitelist.remove", str(row["user_id"]), f"entry={whitelist_id}"),
            )
        return True

    def list_whitelist(
        self, page: int = 1, page_size: int = 25, search: str = "", *, chat_ids: list[int] | set[int] | None = None
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(username LIKE ? OR reason LIKE ? OR CAST(user_id AS TEXT) LIKE ?)")
            params = [like, like, like]
        if chat_ids is not None:
            clause, id_params = _id_filter("chat_id", chat_ids)
            clauses.append(clause)
            params += id_params
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        page_size = min(max(page_size, 1), 100)
        with self._reader() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM whitelist {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM whitelist {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (max(page, 1) - 1) * page_size],
            ).fetchall()
        return _paged([dict(row) for row in rows], total, page, page_size)

    # --------------------------------------------------------------- account pool
    def pool_hit(self, user_id: int, now: datetime | None = None) -> dict[str, Any] | None:
        now = now or utcnow()
        with self._reader() as conn:
            row = conn.execute(
                "SELECT * FROM account_pool WHERE user_id=? AND strikes > 0 "
                "AND (expires_at IS NULL OR expires_at > ?) "
                "AND (cleared_until IS NULL OR cleared_until <= ?) LIMIT 1",
                (user_id, to_iso(now), to_iso(now)),
            ).fetchone()
        return dict(row) if row else None

    def get_pool_record(self, user_id: int) -> dict[str, Any] | None:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM account_pool WHERE user_id=?", (user_id,)).fetchone()
        return dict(row) if row else None

    def record_ad_hit(
        self,
        *,
        log_id: int,
        user_id: int,
        chat_id: int,
        chat_title: str | None,
        username: str | None,
        display_name: str | None,
        category: str,
        reason: str,
        text: str,
        score: float,
        pool_ttl_days: int,
        now: datetime | None = None,
    ) -> int:
        """Add strike/sample to account pool atomically. Returns the new pool strike count."""
        now = now or utcnow()
        stamp = to_iso(now)
        expires = to_iso(now + timedelta(days=pool_ttl_days))
        excerpt = truncate(" ".join((text or "").split()), 500)
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO account_pool(user_id, username, display_name, strikes, sample_count, first_seen_at, "
                "last_seen_at, expires_at, cleared_until, last_reason, last_category, updated_at) "
                "VALUES(?, ?, ?, 1, 1, ?, ?, ?, NULL, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, display_name=excluded.display_name, "
                "strikes=account_pool.strikes+1, sample_count=account_pool.sample_count+1, "
                "last_seen_at=excluded.last_seen_at, expires_at=excluded.expires_at, cleared_until=NULL, "
                "last_reason=excluded.last_reason, last_category=excluded.last_category, updated_at=excluded.updated_at",
                (user_id, username, display_name, stamp, stamp, expires, reason[:500], category, stamp),
            )
            conn.execute(
                "INSERT INTO ad_samples(user_id, log_id, chat_id, chat_title, text_excerpt, source, category, "
                "score, is_false_positive, created_at) VALUES(?, ?, ?, ?, ?, 'model', ?, ?, 0, ?)",
                (user_id, log_id, chat_id, chat_title, excerpt, category, score, stamp),
            )
            strikes = conn.execute(
                "SELECT strikes FROM account_pool WHERE user_id=?", (user_id,)
            ).fetchone()["strikes"]
        return int(strikes)

    def apply_strike_and_pool(
        self,
        *,
        log_id: int,
        chat_id: int,
        chat_title: str | None,
        user_id: int,
        username: str | None,
        display_name: str | None,
        category: str,
        reason: str,
        text: str,
        score: float,
        pool_ttl_days: int,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Increment this member's strike and the global account pool in one transaction."""
        now = now or utcnow()
        stamp = to_iso(now)
        expires = to_iso(now + timedelta(days=pool_ttl_days))
        excerpt = truncate(" ".join((text or "").split()), 500)
        with self._transaction() as conn:
            conn.execute(
                "UPDATE members SET strikes=strikes+1, last_strike_at=? WHERE chat_id=? AND user_id=?",
                (stamp, chat_id, user_id),
            )
            member_row = conn.execute(
                "SELECT strikes FROM members WHERE chat_id=? AND user_id=?", (chat_id, user_id)
            ).fetchone()
            member_strikes = int(member_row["strikes"]) if member_row else 0
            conn.execute(
                "INSERT INTO account_pool(user_id, username, display_name, strikes, sample_count, first_seen_at, "
                "last_seen_at, expires_at, cleared_until, last_reason, last_category, updated_at) "
                "VALUES(?, ?, ?, 1, 1, ?, ?, ?, NULL, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, display_name=excluded.display_name, "
                "strikes=account_pool.strikes+1, sample_count=account_pool.sample_count+1, "
                "last_seen_at=excluded.last_seen_at, expires_at=excluded.expires_at, cleared_until=NULL, "
                "last_reason=excluded.last_reason, last_category=excluded.last_category, updated_at=excluded.updated_at",
                (user_id, username, display_name, stamp, stamp, expires, reason[:500], category, stamp),
            )
            conn.execute(
                "INSERT INTO ad_samples(user_id, log_id, chat_id, chat_title, text_excerpt, source, category, "
                "score, is_false_positive, created_at) VALUES(?, ?, ?, ?, ?, 'model', ?, ?, 0, ?)",
                (user_id, log_id, chat_id, chat_title, excerpt, category, score, stamp),
            )
            pool_strikes = int(
                conn.execute("SELECT strikes FROM account_pool WHERE user_id=?", (user_id,)).fetchone()["strikes"]
            )
        return {"member_strikes": member_strikes, "pool_strikes": pool_strikes}

    def record_pool_sample(
        self,
        *,
        log_id: int,
        user_id: int,
        username: str | None,
        display_name: str | None,
        category: str,
        reason: str,
        text: str,
        score: float,
        pool_ttl_days: int,
        chat_id: int | None = None,
        chat_title: str | None = None,
        now: datetime | None = None,
    ) -> int:
        """Pool-only record for join-request profile detections (no membership strike)."""
        now = now or utcnow()
        stamp = to_iso(now)
        expires = to_iso(now + timedelta(days=pool_ttl_days))
        excerpt = truncate(" ".join((text or "").split()), 500) or "[头像/简介]"
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO account_pool(user_id, username, display_name, strikes, sample_count, first_seen_at, "
                "last_seen_at, expires_at, cleared_until, last_reason, last_category, updated_at) "
                "VALUES(?, ?, ?, 1, 1, ?, ?, ?, NULL, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, display_name=excluded.display_name, "
                "strikes=account_pool.strikes+1, sample_count=account_pool.sample_count+1, "
                "last_seen_at=excluded.last_seen_at, expires_at=excluded.expires_at, cleared_until=NULL, "
                "last_reason=excluded.last_reason, last_category=excluded.last_category, updated_at=excluded.updated_at",
                (user_id, username, display_name, stamp, stamp, expires, reason[:500], category, stamp),
            )
            conn.execute(
                "INSERT INTO ad_samples(user_id, log_id, chat_id, chat_title, text_excerpt, source, category, "
                "score, is_false_positive, created_at) VALUES(?, ?, ?, ?, ?, 'profile', ?, ?, 0, ?)",
                (user_id, log_id, chat_id, chat_title, excerpt, category, score, stamp),
            )
            return int(
                conn.execute("SELECT strikes FROM account_pool WHERE user_id=?", (user_id,)).fetchone()["strikes"]
            )

    def release_user(
        self,
        *,
        user_id: int,
        username: str | None,
        chat_id: int | None,
        actor: str,
        reason: str,
        whitelist_days: int,
    ) -> dict[str, Any]:
        """Clear strikes/account pool for a user, optionally add whitelist. chat_id=None is global."""
        now_dt = utcnow()
        now = to_iso(now_dt)
        with self._transaction() as conn:
            if chat_id is None:
                member_count = conn.execute(
                    "UPDATE members SET strikes=0 WHERE user_id=? AND strikes>0", (user_id,)
                ).rowcount
            else:
                member_count = conn.execute(
                    "UPDATE members SET strikes=0 WHERE user_id=? AND chat_id=? AND strikes>0",
                    (user_id, chat_id),
                ).rowcount
            pool_existed = conn.execute("SELECT 1 FROM account_pool WHERE user_id=?", (user_id,)).fetchone() is not None
            conn.execute("DELETE FROM account_pool WHERE user_id=?", (user_id,))
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (now, actor, "user.release", str(user_id), f"chat={chat_id or 'global'}; {reason}"),
            )
        whitelist_id = None
        expires_at = now_dt + timedelta(days=whitelist_days) if whitelist_days > 0 else None
        if whitelist_days > 0:
            whitelist_id = self.add_whitelist(
                chat_id=chat_id,
                user_id=user_id,
                username=username,
                reason=reason or f"管理员 {actor} 解封加白",
                added_by=actor,
                expires_at=expires_at,
            )
        return {
            "member_rows": member_count,
            "pool_cleared": pool_existed,
            "whitelist_id": whitelist_id,
            "whitelist_expires_at": to_iso(expires_at) if expires_at else None,
        }

    def active_log_for_message(self, chat_id: int, message_id: int | None) -> dict[str, Any] | None:
        if message_id is None:
            return None
        with self._reader() as conn:
            row = conn.execute(
                "SELECT * FROM moderation_logs WHERE chat_id=? AND message_id=? AND restored_at IS NULL "
                "ORDER BY id DESC LIMIT 1",
                (chat_id, message_id),
            ).fetchone()
        return dict(row) if row else None

    # --------------------------------------------------------------------- claims
    def claim_message(
        self,
        chat_id: int,
        message_id: int,
        *,
        now: datetime | None = None,
        ttl_seconds: int = CLAIM_TTL_SECONDS,
    ) -> str | None:
        """Atomically claim in-flight moderation for (chat_id, message_id).

        Returns a release token, or None when another handler currently owns the claim.
        A claim older than the lease can be taken over, so a crashed handler cannot
        block the message forever.
        """
        now = now or utcnow()
        stamp = to_iso(now)
        stale_before = to_iso(now - timedelta(seconds=ttl_seconds))
        token = secrets.token_hex(12)
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO message_claims(chat_id, message_id, token, claimed_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(chat_id, message_id) DO UPDATE SET token=excluded.token, "
                "claimed_at=excluded.claimed_at WHERE message_claims.claimed_at <= ?",
                (chat_id, message_id, token, stamp, stale_before),
            )
            return token if cur.rowcount == 1 else None

    def release_message_claim(self, chat_id: int, message_id: int, token: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "DELETE FROM message_claims WHERE chat_id=? AND message_id=? AND token=?",
                (chat_id, message_id, token),
            )

    def cleanup_expired(self, now: datetime | None = None) -> dict[str, int]:
        now = now or utcnow()
        stamp = to_iso(now)
        with self._transaction() as conn:
            pool = conn.execute(
                "DELETE FROM account_pool WHERE (expires_at IS NOT NULL AND expires_at <= ?) "
                "OR (strikes <= 0 AND sample_count <= 0)",
                (stamp,),
            ).rowcount
            whitelist = conn.execute(
                "DELETE FROM whitelist WHERE expires_at IS NOT NULL AND expires_at <= ?", (stamp,)
            ).rowcount
            cache = conn.execute("DELETE FROM ai_cache WHERE expires_at <= ?", (stamp,)).rowcount
            conn.execute(
                "DELETE FROM webui_login_codes WHERE expires_at <= ? "
                "OR (used_at IS NOT NULL AND used_at <= ?)",
                (stamp, to_iso(now - timedelta(days=1))),
            )
            conn.execute(
                "DELETE FROM group_admins WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (stamp,),
            )
            result = {"pool": pool, "whitelist": whitelist, "cache": cache}
            if any(result.values()):
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (stamp, "system", "cleanup.expired", None, json.dumps(result)),
                )
        return result

    def list_pool(self, page: int = 1, page_size: int = 25, search: str = "") -> dict[str, Any]:
        where = "WHERE strikes > 0"
        params: list[Any] = []
        if search.strip():
            like = f"%{search.strip()}%"
            where += " AND (username LIKE ? OR display_name LIKE ? OR CAST(user_id AS TEXT) LIKE ? OR last_reason LIKE ?)"
            params = [like, like, like, like]
        page_size = min(max(page_size, 1), 100)
        with self._reader() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM account_pool {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM account_pool {where} ORDER BY strikes DESC, last_seen_at DESC LIMIT ? OFFSET ?",
                [*params, page_size, (max(page, 1) - 1) * page_size],
            ).fetchall()
        return _paged([dict(row) for row in rows], total, page, page_size)

    def get_samples(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT * FROM ad_samples WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)
            ).fetchall()
        return [dict(row) for row in rows]

    # -------------------------------------------------------------- moderation log
    def create_log(self, data: dict[str, Any]) -> int:
        unknown = set(data) - set(LOG_COLUMNS)
        if unknown:
            raise ValueError(f"unknown log fields: {unknown}")
        columns = list(data)
        placeholders = ", ".join("?" for _ in columns)
        with self._transaction() as conn:
            cur = conn.execute(
                f"INSERT INTO moderation_logs({', '.join(columns)}) VALUES({placeholders})",
                [data[col] for col in columns],
            )
            return int(cur.lastrowid)

    def update_log(self, log_id: int, **fields: Any) -> None:
        unknown = set(fields) - LOG_UPDATE_COLUMNS
        if unknown:
            raise ValueError(f"unknown log fields: {unknown}")
        if not fields:
            return
        assignments = ", ".join(f"{col}=?" for col in fields)
        with self._transaction() as conn:
            conn.execute(
                f"UPDATE moderation_logs SET {assignments} WHERE id=?",
                [*fields.values(), log_id],
            )

    def get_log(self, log_id: int) -> dict[str, Any] | None:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM moderation_logs WHERE id=?", (log_id,)).fetchone()
        return dict(row) if row else None

    def list_logs(
        self,
        *,
        page: int = 1,
        page_size: int = 25,
        search: str = "",
        category: str = "",
        source: str = "",
        chat_id: int | None = None,
        chat_ids: list[int] | set[int] | None = None,
        restored: str = "",
        date: str = "",
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append(
                "(original_text LIKE ? OR username LIKE ? OR display_name LIKE ? OR reason LIKE ? "
                "OR CAST(user_id AS TEXT) LIKE ? OR CAST(message_id AS TEXT) LIKE ?)"
            )
            params += [like, like, like, like, like, like]
        if category:
            clauses.append("category=?")
            params.append(category)
        if source:
            clauses.append("source=?")
            params.append(source)
        if chat_id is not None:
            clauses.append("chat_id=?")
            params.append(chat_id)
        if chat_ids is not None:
            clause, id_params = _id_filter("chat_id", chat_ids)
            clauses.append(clause)
            params += id_params
        if restored == "yes":
            clauses.append("restored_at IS NOT NULL")
        elif restored == "no":
            clauses.append("restored_at IS NULL")
        if date:
            clauses.append("substr(created_at, 1, 10)=?")
            params.append(date)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        page_size = min(max(page_size, 1), 100)
        page = max(page, 1)
        with self._reader() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM moderation_logs {where}", params
            ).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM moderation_logs {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return _paged([dict(row) for row in rows], total, page, page_size)

    # --------------------------------------------------------------------- restore
    def claim_restore(
        self,
        log_id: int,
        actor: str,
        *,
        now: datetime | None = None,
        ttl_seconds: int = CLAIM_TTL_SECONDS,
    ) -> str | None:
        """Atomically claim a restore before reposting/lifting; returns a release token."""
        now = now or utcnow()
        stamp = to_iso(now)
        stale_before = to_iso(now - timedelta(seconds=ttl_seconds))
        token = secrets.token_hex(12)
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO restore_claims(log_id, token, actor, claimed_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(log_id) DO UPDATE SET token=excluded.token, actor=excluded.actor, "
                "claimed_at=excluded.claimed_at WHERE restore_claims.claimed_at <= ?",
                (log_id, token, actor, stamp, stale_before),
            )
            return token if cur.rowcount == 1 else None

    def release_restore_claim(self, log_id: int, token: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "DELETE FROM restore_claims WHERE log_id=? AND token=?",
                (log_id, token),
            )

    def mark_restored(
        self,
        log_id: int,
        *,
        actor: str,
        restored_message_id: int | None,
        feedback_text: str,
        note: str = "",
    ) -> dict[str, Any] | None:
        """Atomically record a restore + rollback strike/pool counts + feed the false-positive bank.

        Returns the updated log, or None when it was already restored or is missing.
        """
        now = to_iso(utcnow())
        with self._transaction() as conn:
            log = conn.execute("SELECT * FROM moderation_logs WHERE id=?", (log_id,)).fetchone()
            if not log or log["restored_at"]:
                return None
            conn.execute(
                "UPDATE moderation_logs SET restored_at=?, restored_by=?, restored_message_id=?, feedback_recorded=1 WHERE id=?",
                (now, actor, restored_message_id, log_id),
            )
            conn.execute(
                "INSERT OR IGNORE INTO feedback_samples(log_id, chat_id, user_id, text, note, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (log_id, log["chat_id"], log["user_id"], feedback_text, note[:300], now),
            )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (now, actor, "log.restore", str(log_id), truncate(feedback_text, 120)),
            )
            if log["strike_applied"]:
                member = conn.execute(
                    "SELECT strikes FROM members WHERE chat_id=? AND user_id=?",
                    (log["chat_id"], log["user_id"]),
                ).fetchone()
                if member:
                    conn.execute(
                        "UPDATE members SET strikes=MAX(0, strikes-1) WHERE chat_id=? AND user_id=?",
                        (log["chat_id"], log["user_id"]),
                    )
            if log["source"] in {"text", "image", "text+image", "profile_bio", "profile_avatar"}:
                pool = conn.execute(
                    "SELECT 1 FROM account_pool WHERE user_id=?", (log["user_id"],)
                ).fetchone()
                if pool:
                    conn.execute(
                        "UPDATE account_pool SET strikes=MAX(0, strikes-1), sample_count=MAX(0, sample_count-1), "
                        "updated_at=? WHERE user_id=?",
                        (now, log["user_id"]),
                    )
                conn.execute("UPDATE ad_samples SET is_false_positive=1 WHERE log_id=?", (log_id,))
            elif log["source"] in {"account_pool", "account_pool_join", "account_pool_join_request"}:
                # A pool hit did not add a pool strike; restoring it is an administrator's
                # signal that the account was falsely matched. Compensate the pool so the
                # same member is not instantly hit again on the next message or join.
                conn.execute(
                    "UPDATE account_pool SET strikes=MAX(0, strikes-1), updated_at=? WHERE user_id=?",
                    (now, log["user_id"]),
                )
            updated = conn.execute("SELECT * FROM moderation_logs WHERE id=?", (log_id,)).fetchone()
        return dict(updated)

    def recent_feedback(self, chat_id: int, limit: int = 5) -> list[str]:
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT text FROM feedback_samples WHERE (chat_id=? OR chat_id IS NULL) "
                "AND text <> '' ORDER BY id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        return [str(row["text"])[:500] for row in rows]

    # ---------------------------------------------------------------------- cache
    def get_ai_cache(self, kind: str, key: str, model: str, now: datetime | None = None) -> dict[str, Any] | None:
        now = now or utcnow()
        now_iso = to_iso(now)
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT result_json FROM ai_cache WHERE cache_key=? AND kind=? AND model=? AND expires_at > ?",
                (key, kind, model, now_iso),
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE ai_cache SET hits=hits+1 WHERE cache_key=?", (key,))
        try:
            value = json.loads(row["result_json"])
        except (TypeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def set_ai_cache(
        self,
        *,
        kind: str,
        key: str,
        model: str,
        result: dict[str, Any],
        expires_at: datetime,
        now: datetime | None = None,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO ai_cache(cache_key, kind, model, result_json, created_at, expires_at, hits) "
                "VALUES(?, ?, ?, ?, ?, ?, 0) ON CONFLICT(cache_key) DO UPDATE SET kind=excluded.kind, "
                "model=excluded.model, result_json=excluded.result_json, created_at=excluded.created_at, "
                "expires_at=excluded.expires_at, hits=0",
                (key, kind, model, json.dumps(result, ensure_ascii=False), to_iso(now or utcnow()), to_iso(expires_at)),
            )

    # -------------------------------------------------------------------- metrics
    def bump_metric(self, day: str, chat_id: int, field: str, amount: int = 1) -> None:
        if field not in METRIC_FIELDS:
            raise ValueError(f"unknown metric: {field}")
        with self._transaction() as conn:
            conn.execute(
                f"INSERT INTO metrics_daily(day, chat_id, {field}) VALUES(?, ?, ?) "
                f"ON CONFLICT(day, chat_id) DO UPDATE SET {field}={field}+excluded.{field}",
                (day, chat_id, amount),
            )

    def stats_overview(
        self, days: list[str], today: str, *, chat_id: int | None = None, tz: ZoneInfo | None = None
    ) -> dict[str, Any]:
        tz = tz or ZoneInfo("UTC")
        range_start = date.fromisoformat(days[0] if days else today)
        range_end = date.fromisoformat(today)
        start_utc, _ = local_day_bounds(range_start, tz)
        _, end_utc = local_day_bounds(range_end, tz)
        clauses = ["day=?"]
        params: list[Any] = [today]
        if chat_id is not None:
            clauses.append("chat_id=?")
            params.append(chat_id)
        where = " AND ".join(clauses)
        with self._reader() as conn:
            row = conn.execute(
                f"SELECT COALESCE(SUM(total_messages),0) AS total_messages, "
                f"COALESCE(SUM(prefilter_skipped),0) AS prefilter_skipped, "
                f"COALESCE(SUM(model_calls),0) AS model_calls, "
                f"COALESCE(SUM(cache_hits),0) AS cache_hits, "
                f"COALESCE(SUM(ai_failures),0) AS ai_failures, "
                f"COALESCE(SUM(ads_detected),0) AS ads_detected, "
                f"COALESCE(SUM(deleted),0) AS deleted, "
                f"COALESCE(SUM(muted),0) AS muted, "
                f"COALESCE(SUM(banned),0) AS banned, "
                f"COALESCE(SUM(pool_restricted),0) AS pool_restricted, "
                f"COALESCE(SUM(restored),0) AS restored, "
                f"COALESCE(SUM(alerts_sent),0) AS alerts_sent FROM metrics_daily WHERE {where}",
                params,
            ).fetchone()
            today_stats = {key: int(row[key]) for key in row.keys()}
            trend: list[dict[str, Any]] = []
            for day in days:
                trend_row = conn.execute(
                    "SELECT COALESCE(SUM(total_messages),0) AS total_messages, "
                    "COALESCE(SUM(ads_detected),0) AS ads_detected, "
                    "COALESCE(SUM(model_calls),0) AS model_calls, "
                    "COALESCE(SUM(prefilter_skipped),0) AS prefilter_skipped, "
                    "COALESCE(SUM(deleted),0) AS deleted, COALESCE(SUM(restored),0) AS restored "
                    f"FROM metrics_daily WHERE day=? {'AND chat_id=?' if chat_id is not None else ''}",
                    [day, chat_id] if chat_id is not None else [day],
                ).fetchone()
                trend.append({"day": day, **{k: int(trend_row[k]) for k in trend_row.keys()}})
            category_params: list[Any] = [to_iso(start_utc), to_iso(end_utc)]
            category_sql = (
                "SELECT category, COUNT(*) AS count FROM moderation_logs "
                "WHERE created_at >= ? AND created_at < ?"
            )
            if chat_id is not None:
                category_sql += " AND chat_id=?"
                category_params.append(chat_id)
            category_sql += " GROUP BY category ORDER BY count DESC"
            category_rows = conn.execute(category_sql, category_params).fetchall()
        return {
            "today": today_stats,
            "trend": trend,
            "categories": [dict(cat) for cat in category_rows],
        }

    # ------------------------------------------------------------- delegated admins
    def upsert_group_admin(
        self,
        *,
        chat_id: int,
        user_id: int,
        username: str | None,
        display_name: str | None,
        permissions: list[str] | tuple[str, ...],
        created_by: str,
        role: str = "manager",
        expires_at: datetime | None = None,
        now: datetime | None = None,
    ) -> int:
        now = now or utcnow()
        stamp = to_iso(now)
        perms_json = json.dumps(sorted(set(str(p) for p in permissions)), ensure_ascii=False)
        expires = to_iso(expires_at) if expires_at else None
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO group_admins(chat_id, user_id, username, display_name, role, permissions, "
                "active, created_by, created_at, updated_at, expires_at) VALUES(?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id) DO UPDATE SET username=excluded.username, "
                "display_name=excluded.display_name, role=excluded.role, permissions=excluded.permissions, "
                "active=1, updated_at=excluded.updated_at, expires_at=excluded.expires_at",
                (chat_id, user_id, username, display_name, role, perms_json, created_by, stamp, stamp, expires),
            )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (stamp, created_by, "group_admin.grant", f"{chat_id}:{user_id}", ",".join(permissions)),
            )
            row = conn.execute(
                "SELECT id FROM group_admins WHERE chat_id=? AND user_id=?", (chat_id, user_id)
            ).fetchone()
            return int(row["id"])

    def get_group_admin(self, chat_id: int, user_id: int, now: datetime | None = None) -> dict[str, Any] | None:
        now = now or utcnow()
        with self._reader() as conn:
            row = conn.execute(
                "SELECT * FROM group_admins WHERE chat_id=? AND user_id=? AND active=1 "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (chat_id, user_id, to_iso(now)),
            ).fetchone()
        return dict(row) if row else None

    def list_group_admins(
        self, *, chat_id: int | None = None, user_id: int | None = None, include_inactive: bool = False
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            clauses.append("chat_id=?")
            params.append(chat_id)
        if user_id is not None:
            clauses.append("user_id=?")
            params.append(user_id)
        if not include_inactive:
            clauses.append("active=1")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._reader() as conn:
            rows = conn.execute(
                f"SELECT * FROM group_admins{where} ORDER BY (expires_at IS NOT NULL), expires_at, id DESC",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def get_delegated_admin_for_user(self, user_id: int, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or utcnow()
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT * FROM group_admins WHERE user_id=? AND active=1 "
                "AND (expires_at IS NULL OR expires_at > ?) ORDER BY chat_id",
                (user_id, to_iso(now)),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_group_admin(self, chat_id: int, user_id: int, actor: str) -> bool:
        with self._transaction() as conn:
            cur = conn.execute("DELETE FROM group_admins WHERE chat_id=? AND user_id=?", (chat_id, user_id))
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (to_iso(utcnow()), actor, "group_admin.revoke", f"{chat_id}:{user_id}", ""),
                )
            return bool(cur.rowcount)

    # ------------------------------------------------------------ WebUI login codes
    def create_login_code(
        self,
        *,
        user_id: int,
        username: str | None,
        display_name: str | None,
        now: datetime | None = None,
        ttl_seconds: int = 300,
    ) -> str:
        """Create a one-time 8-char code for a verified Telegram user. Returns the plaintext code."""
        now = now or utcnow()
        stamp = to_iso(now)
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        code = "".join(secrets.choice(alphabet) for _ in range(8))
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        with self._transaction() as conn:
            conn.execute(
                "DELETE FROM webui_login_codes WHERE user_id=? AND used_at IS NULL", (user_id,)
            )
            conn.execute(
                "INSERT INTO webui_login_codes(code_hash, user_id, username, display_name, created_at, expires_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (code_hash, user_id, username, display_name, stamp, to_iso(now + timedelta(seconds=ttl_seconds))),
            )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (stamp, f"telegram:{user_id}", "webui.login_code", str(user_id), "issued"),
            )
        return code

    def consume_login_code(self, code: str, now: datetime | None = None) -> dict[str, Any] | None:
        now = now or utcnow()
        normalized = "".join(str(code or "").split()).upper()
        if not normalized:
            return None
        code_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        stamp = to_iso(now)
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM webui_login_codes WHERE code_hash=? AND used_at IS NULL AND expires_at > ?",
                (code_hash, stamp),
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE webui_login_codes SET used_at=? WHERE id=?", (stamp, row["id"]))
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (stamp, f"telegram:{row['user_id']}", "webui.login_code", str(row["user_id"]), "consumed"),
            )
        return dict(row)

    # ------------------------------------------------------------------ AI providers
    def add_ai_provider(
        self,
        *,
        name: str,
        base_url: str,
        api_key_enc: str,
        key_hint: str = "",
        timeout_seconds: float = 30.0,
        note: str = "",
        created_by: str = "",
        enabled: bool = True,
        now: datetime | None = None,
    ) -> int:
        now = now or utcnow()
        stamp = to_iso(now)
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO ai_providers(name, base_url, api_key_enc, key_hint, enabled, timeout_seconds, "
                "note, created_by, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name.strip(), base_url.strip().rstrip("/"), api_key_enc, key_hint, int(enabled),
                 float(timeout_seconds), note[:500], created_by, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (stamp, created_by or "system", "ai_provider.add", str(cur.lastrowid), name[:120]),
            )
            return int(cur.lastrowid)

    def update_ai_provider(self, provider_id: int, *, actor: str = "system", **fields: Any) -> bool:
        allowed = {"name", "base_url", "api_key_enc", "key_hint", "enabled", "timeout_seconds", "note"}
        changes = {key: value for key, value in fields.items() if key in allowed and value is not None}
        if not changes:
            return False
        if "base_url" in changes:
            changes["base_url"] = str(changes["base_url"]).strip().rstrip("/")
        if "enabled" in changes:
            changes["enabled"] = int(bool(changes["enabled"]))
        assignments = ", ".join(f"{key}=?" for key in changes)
        with self._transaction() as conn:
            cur = conn.execute(
                f"UPDATE ai_providers SET {assignments}, updated_at=? WHERE id=?",
                [*changes.values(), to_iso(utcnow()), provider_id],
            )
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (to_iso(utcnow()), actor, "ai_provider.update", str(provider_id), ",".join(sorted(changes))),
                )
            return bool(cur.rowcount)

    def delete_ai_provider(self, provider_id: int, actor: str = "system") -> bool:
        with self._transaction() as conn:
            cur = conn.execute("DELETE FROM ai_providers WHERE id=?", (provider_id,))
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (to_iso(utcnow()), actor, "ai_provider.delete", str(provider_id), ""),
                )
            return bool(cur.rowcount)

    def get_ai_provider(self, provider_id: int) -> dict[str, Any] | None:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM ai_providers WHERE id=?", (provider_id,)).fetchone()
        return dict(row) if row else None

    def list_ai_providers(self) -> list[dict[str, Any]]:
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM ai_providers ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def add_ai_route(
        self,
        *,
        provider_id: int,
        kind: str,
        model: str,
        label: str = "",
        priority: int = 100,
        enabled: bool = True,
        actor: str = "system",
    ) -> int:
        if kind not in {"text", "vision"}:
            raise ValueError("路由类型必须是 text 或 vision")
        if not model.strip():
            raise ValueError("模型名不能为空")
        now = to_iso(utcnow())
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO ai_routes(provider_id, label, kind, model, enabled, priority, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (provider_id, label[:120], kind, model.strip(), int(bool(enabled)), int(priority), now, now),
            )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (now, actor, "ai_route.add", str(cur.lastrowid), f"{kind}:{model.strip()}"[:200]),
            )
            return int(cur.lastrowid)

    def update_ai_route(self, route_id: int, *, actor: str = "system", **fields: Any) -> bool:
        allowed = {"label", "kind", "model", "enabled", "priority"}
        changes = {key: value for key, value in fields.items() if key in allowed and value is not None}
        if not changes:
            return False
        if "kind" in changes and changes["kind"] not in {"text", "vision"}:
            raise ValueError("路由类型必须是 text 或 vision")
        if "enabled" in changes:
            changes["enabled"] = int(bool(changes["enabled"]))
        assignments = ", ".join(f"{key}=?" for key in changes)
        with self._transaction() as conn:
            cur = conn.execute(
                f"UPDATE ai_routes SET {assignments}, updated_at=? WHERE id=?",
                [*changes.values(), to_iso(utcnow()), route_id],
            )
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (to_iso(utcnow()), actor, "ai_route.update", str(route_id), ",".join(sorted(changes))),
                )
            return bool(cur.rowcount)

    def delete_ai_route(self, route_id: int, actor: str = "system") -> bool:
        with self._transaction() as conn:
            cur = conn.execute("DELETE FROM ai_routes WHERE id=?", (route_id,))
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (to_iso(utcnow()), actor, "ai_route.delete", str(route_id), ""),
                )
            return bool(cur.rowcount)

    def list_ai_routes(self, *, kind: str | None = None, enabled_only: bool = False) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind is not None:
            clauses.append("r.kind=?")
            params.append(kind)
        if enabled_only:
            clauses.append("r.enabled=1")
            clauses.append("p.enabled=1")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT r.*, p.name AS provider_name, p.base_url, p.api_key_enc, p.key_hint, "
                "p.timeout_seconds, p.enabled AS provider_enabled, p.note AS provider_note "
                f"FROM ai_routes r JOIN ai_providers p ON p.id=r.provider_id{where} "
                "ORDER BY r.priority, r.id",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def get_ai_route(self, route_id: int) -> dict[str, Any] | None:
        with self._reader() as conn:
            row = conn.execute(
                "SELECT r.*, p.name AS provider_name, p.base_url, p.api_key_enc, p.key_hint, "
                "p.timeout_seconds, p.enabled AS provider_enabled FROM ai_routes r "
                "JOIN ai_providers p ON p.id=r.provider_id WHERE r.id=?",
                (route_id,),
            ).fetchone()
        return dict(row) if row else None

    # ---------------------------------------------------------------- custom rules
    def add_custom_rule(
        self,
        *,
        chat_id: int | None,
        name: str,
        pattern: str,
        match_type: str = "keyword",
        risk: int = 2,
        enabled: bool = True,
        created_by: str = "system",
        now: datetime | None = None,
    ) -> int:
        if match_type not in {"keyword", "regex"}:
            raise ValueError("匹配类型必须是 keyword 或 regex")
        pattern = pattern.strip()
        if not pattern:
            raise ValueError("规则内容不能为空")
        if match_type == "regex":
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"正则表达式无效: {exc}") from exc
        risk = max(1, min(int(risk), 10))
        stamp = to_iso(now or utcnow())
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO custom_rules(chat_id, name, pattern, match_type, risk, enabled, created_by, "
                "created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chat_id, name.strip()[:100] or "未命名规则", pattern, match_type, risk, int(bool(enabled)),
                 created_by, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (stamp, created_by, "custom_rule.add", str(cur.lastrowid), f"{match_type}:{pattern}"[:300]),
            )
            return int(cur.lastrowid)

    def update_custom_rule(self, rule_id: int, *, actor: str = "system", **fields: Any) -> bool:
        allowed = {"name", "pattern", "match_type", "risk", "enabled", "chat_id"}
        changes = {key: value for key, value in fields.items() if key in allowed}
        if not changes:
            return False
        if bool(changes.get("enabled")) and not changes.get("pattern") and not changes.get("match_type"):
            existing = self.get_custom_rule(rule_id)
            if existing and existing["match_type"] == "regex":
                try:
                    re.compile(existing["pattern"])
                except re.error as exc:
                    raise ValueError(f"正则表达式无效: {exc}") from exc
        if "match_type" in changes and changes["match_type"] not in {"keyword", "regex"}:
            raise ValueError("匹配类型必须是 keyword 或 regex")
        if "pattern" in changes:
            changes["pattern"] = str(changes["pattern"]).strip()
            if not changes["pattern"]:
                raise ValueError("规则内容不能为空")
        if changes.get("match_type") == "regex":
            pattern = changes.get("pattern", self.get_custom_rule(rule_id)["pattern"])
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"正则表达式无效: {exc}") from exc
        if "risk" in changes:
            changes["risk"] = max(1, min(int(changes["risk"]), 10))
        if "enabled" in changes:
            changes["enabled"] = int(bool(changes["enabled"]))
        assignments = ", ".join(f"{key}=?" for key in changes)
        with self._transaction() as conn:
            cur = conn.execute(
                f"UPDATE custom_rules SET {assignments}, updated_at=? WHERE id=?",
                [*changes.values(), to_iso(utcnow()), rule_id],
            )
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (to_iso(utcnow()), actor, "custom_rule.update", str(rule_id), ",".join(sorted(changes))),
                )
            return bool(cur.rowcount)

    def delete_custom_rule(self, rule_id: int, actor: str = "system") -> bool:
        with self._transaction() as conn:
            cur = conn.execute("DELETE FROM custom_rules WHERE id=?", (rule_id,))
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (to_iso(utcnow()), actor, "custom_rule.delete", str(rule_id), ""),
                )
            return bool(cur.rowcount)

    def get_custom_rule(self, rule_id: int) -> dict[str, Any] | None:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM custom_rules WHERE id=?", (rule_id,)).fetchone()
        if not row:
            return None
        rule = dict(row)
        rule["enabled"] = bool(rule["enabled"])
        return rule

    def list_custom_rules(
        self, chat_id: int | None = None, *, only_enabled: bool = False
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            clauses.append("(chat_id=? OR chat_id IS NULL)")
            params.append(chat_id)
        elif chat_id is None and only_enabled:
            clauses.append("(chat_id IS NULL OR chat_id IN (SELECT chat_id FROM groups))")
        if only_enabled:
            clauses.append("enabled=1")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._reader() as conn:
            rows = conn.execute(
                f"SELECT * FROM custom_rules{where} ORDER BY (chat_id IS NULL), id DESC", params
            ).fetchall()
        return [{**rule, "enabled": bool(rule["enabled"])} for rule in (dict(row) for row in rows)]

    # --------------------------------------------------------------------- tickets
    def create_ticket(
        self,
        *,
        user_id: int,
        username: str | None,
        display_name: str | None,
        chat_id: int | None,
        subject: str,
        body: str,
        category: str = "other",
        source: str = "web",
        related_log_id: int | None = None,
        auto_ai_review: bool = True,
        now: datetime | None = None,
    ) -> int:
        now = now or utcnow()
        stamp = to_iso(now)
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO tickets(created_at, updated_at, chat_id, user_id, username, display_name, "
                "subject, body, category, source, related_log_id, auto_ai_review) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (stamp, stamp, chat_id, user_id, username, display_name, subject.strip()[:200],
                 body.strip()[:5000], category, source, related_log_id, int(auto_ai_review)),
            )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (stamp, f"telegram:{user_id}", "ticket.create", str(cur.lastrowid), category),
            )
            return int(cur.lastrowid)

    def get_ticket(self, ticket_id: int) -> dict[str, Any] | None:
        with self._reader() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        return dict(row) if row else None

    def list_tickets(
        self,
        *,
        page: int = 1,
        page_size: int = 25,
        search: str = "",
        status: str = "",
        category: str = "",
        quality: str = "",
        user_id: int | None = None,
        chat_id: int | None = None,
        chat_ids: list[int] | set[int] | None = None,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append(
                "(subject LIKE ? OR body LIKE ? OR username LIKE ? OR display_name LIKE ? "
                "OR CAST(user_id AS TEXT) LIKE ? OR CAST(id AS TEXT) LIKE ?)"
            )
            params += [like] * 6
        if status:
            clauses.append("status=?")
            params.append(status)
        if category:
            clauses.append("category=?")
            params.append(category)
        if quality == "unreviewed":
            clauses.append("(ai_quality IS NULL OR ai_quality='')")
        elif quality:
            clauses.append("ai_quality=?")
            params.append(quality)
        if user_id is not None:
            clauses.append("user_id=?")
            params.append(user_id)
        if chat_id is not None:
            clauses.append("chat_id=?")
            params.append(chat_id)
        if chat_ids is not None:
            clause, id_params = _id_filter("chat_id", chat_ids)
            clauses.append(clause)
            params += id_params
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        page_size = min(max(page_size, 1), 100)
        page = max(page, 1)
        with self._reader() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM tickets {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM tickets {where} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return _paged([dict(row) for row in rows], total, page, page_size)

    def update_ticket(
        self, ticket_id: int, *, actor: str, **fields: Any
    ) -> dict[str, Any] | None:
        allowed = {"status", "priority", "category", "assigned_to", "subject", "body"}
        changes = {key: value for key, value in fields.items() if key in allowed and value is not None}
        now = to_iso(utcnow())
        if changes.get("status") in {"resolved", "rejected", "closed"}:
            changes["closed_at"] = now
        elif changes.get("status") in {"open", "in_progress"}:
            changes["closed_at"] = None
        with self._transaction() as conn:
            exists = conn.execute("SELECT id FROM tickets WHERE id=?", (ticket_id,)).fetchone()
            if not exists:
                return None
            if changes:
                assignments = ", ".join(f"{key}=?" for key in changes)
                conn.execute(
                    f"UPDATE tickets SET {assignments}, updated_at=? WHERE id=?",
                    [*changes.values(), now, ticket_id],
                )
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (now, actor, "ticket.update", str(ticket_id), ",".join(sorted(changes))),
                )
            row = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        return dict(row) if row else None

    def set_ticket_auto_ai_review(self, ticket_id: int, enabled: bool) -> bool:
        with self._transaction() as conn:
            cur = conn.execute(
                "UPDATE tickets SET auto_ai_review=? WHERE id=?", (int(enabled), ticket_id)
            )
            return bool(cur.rowcount)

    def notify_staff_for_ticket(
        self, ticket_id: int, *, settings: dict[str, Any], ai_quality: str = "",
    ) -> bool:
        """Atomically reserve a ticket notification; do not resend unavailable ones."""
        ticket = self.get_ticket(ticket_id)
        if not ticket or not bool(settings.get("alert_enabled", True)):
            return False
        with self._transaction() as conn:
            cur = conn.execute(
                "UPDATE tickets SET notified_at=? WHERE id=? AND notified_at IS NULL",
                (to_iso(utcnow()), ticket_id),
            )
            if not cur.rowcount:
                return False
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (to_iso(utcnow()), "system", "ticket.staff_notified", str(ticket_id), ai_quality),
            )
            return True

    def add_ticket_message(
        self,
        ticket_id: int,
        *,
        author_type: str,
        author_id: str | None,
        author_name: str | None,
        body: str,
        is_internal: bool = False,
        now: datetime | None = None,
    ) -> int:
        if author_type not in {"user", "staff", "system"}:
            raise ValueError("invalid author_type")
        now = now or utcnow()
        stamp = to_iso(now)
        with self._transaction() as conn:
            exists = conn.execute("SELECT status FROM tickets WHERE id=?", (ticket_id,)).fetchone()
            if not exists:
                raise ValueError("工单不存在")
            cur = conn.execute(
                "INSERT INTO ticket_messages(ticket_id, created_at, author_type, author_id, author_name, "
                "body, is_internal) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (ticket_id, stamp, author_type, author_id, author_name, body.strip()[:5000], int(bool(is_internal))),
            )
            next_status = exists["status"]
            if author_type == "staff" and exists["status"] == "open":
                next_status = "in_progress"
            conn.execute(
                "UPDATE tickets SET updated_at=?, last_reply_at=?, status=? WHERE id=?",
                (stamp, stamp, next_status, ticket_id),
            )
            return int(cur.lastrowid)

    def list_ticket_messages(self, ticket_id: int, *, include_internal: bool = True) -> list[dict[str, Any]]:
        where = "ticket_id=?" + ("" if include_internal else " AND is_internal=0")
        with self._reader() as conn:
            rows = conn.execute(
                f"SELECT * FROM ticket_messages WHERE {where} ORDER BY id", (ticket_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def set_ticket_ai_review(
        self,
        ticket_id: int,
        *,
        quality: str,
        score: float,
        reason: str,
        suggestion: str,
        priority: str,
        model: str,
        now: datetime | None = None,
    ) -> bool:
        now = now or utcnow()
        with self._transaction() as conn:
            cur = conn.execute(
                "UPDATE tickets SET ai_quality=?, ai_quality_score=?, ai_quality_reason=?, "
                "ai_suggestion=?, ai_priority=?, ai_model=?, ai_reviewed_at=?, updated_at=? WHERE id=?",
                (quality, float(score), reason[:1000], suggestion[:2000], priority, model,
                 to_iso(now), to_iso(now), ticket_id),
            )
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                    (to_iso(now), "ai", "ticket.ai_review", str(ticket_id), f"{quality} {score:.2f}"),
                )
            return bool(cur.rowcount)

    def ticket_counts(self, *, user_id: int | None = None, chat_ids: list[int] | set[int] | None = None) -> dict[str, int]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("user_id=?")
            params.append(user_id)
        if chat_ids is not None:
            clause, id_params = _id_filter("chat_id", chat_ids)
            clauses.append(clause)
            params += id_params
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._reader() as conn:
            rows = conn.execute(
                f"SELECT status, COUNT(*) AS count FROM tickets{where} GROUP BY status", params
            ).fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows}

    # --------------------------------------------------------------- audit & backup
    def list_audit(self, *, page: int = 1, page_size: int = 50, search: str = "") -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        clauses.append("action NOT LIKE 'ai_provider.%' AND action NOT LIKE 'ai_route.%' AND action <> 'ticket.ai_review'")
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(actor LIKE ? OR action LIKE ? OR target LIKE ? OR details LIKE ?)")
            params += [like] * 4
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        page_size = min(max(page_size, 1), 200)
        page = max(page, 1)
        with self._reader() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM audit_log{where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM audit_log{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return _paged([dict(row) for row in rows], total, page, page_size)

    def snapshot_bytes(self) -> bytes:
        """Return a consistent SQLite backup as bytes (for the WebUI download)."""
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".sqlite")
        temp_path = handle.name
        handle.close()
        try:
            with self._reader() as source:
                target = sqlite3.connect(temp_path)
                try:
                    source.backup(target)
                finally:
                    target.close()
            return Path(temp_path).read_bytes()
        finally:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _id_filter(column: str, ids: list[int] | set[int] | tuple[int, ...]) -> tuple[str, list[int]]:
    values = sorted({int(value) for value in ids})
    if not values:
        return "0", []
    return f"{column} IN ({', '.join('?' for _ in values)})", values


def _paged(items: list[dict[str, Any]], total: int, page: int, page_size: int) -> dict[str, Any]:
    page = max(page, 1)
    pages = max(1, (total + page_size - 1) // page_size)
    return {
        "items": items,
        "total": total,
        "page": min(page, pages),
        "pages": pages,
        "page_size": page_size,
    }
