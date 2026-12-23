from __future__ import annotations

import json
import secrets
import sqlite3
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
    "pool_restricted", "restored",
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
            conn.execute("PRAGMA user_version=1")
            now = to_iso(utcnow())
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
    def get_settings(self, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        if conn is not None:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        else:
            with self._reader() as reader:
                rows = reader.execute("SELECT key, value FROM settings").fetchall()
        return merge_stored_settings(self.defaults, {row["key"]: row["value"] for row in rows})

    def update_settings(self, patch: dict[str, Any], actor: str) -> dict[str, Any]:
        with self._transaction() as conn:
            current = self.get_settings(conn)
            merged = validate_settings_patch(patch, current)
            now = to_iso(utcnow())
            for key, value in patch.items():
                validated = merged[key]
                conn.execute(
                    "INSERT INTO settings(key, value, updated_at, updated_by) VALUES(?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                    (key, json.dumps(validated), now, actor),
                )
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (now, actor, "settings.update", ",".join(sorted(patch)), json.dumps({k: merged[k] for k in patch}, ensure_ascii=False)),
            )
            return merged

    def add_audit(self, actor: str, action: str, target: str | None = None, details: str = "") -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO audit_log(created_at, actor, action, target, details) VALUES(?, ?, ?, ?, ?)",
                (to_iso(utcnow()), actor, action, target, details),
            )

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

    def list_groups(self) -> list[dict[str, Any]]:
        with self._reader() as conn:
            rows = conn.execute("SELECT * FROM groups ORDER BY updated_at DESC").fetchall()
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

    def list_whitelist(self, page: int = 1, page_size: int = 25, search: str = "") -> dict[str, Any]:
        where = ""
        params: list[Any] = []
        if search.strip():
            like = f"%{search.strip()}%"
            where = "WHERE username LIKE ? OR reason LIKE ? OR CAST(user_id AS TEXT) LIKE ?"
            params = [like, like, like]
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
                f"COALESCE(SUM(restored),0) AS restored FROM metrics_daily WHERE {where}",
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
