from __future__ import annotations

import secrets
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from ..utils import to_iso, truncate, utcnow
from .base import (
    CLAIM_TTL_SECONDS,
    LOG_COLUMNS,
    LOG_UPDATE_COLUMNS,
    _id_filter,
    _normalize_page,
    _paged,
)


class ModerationMixin:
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
            page = _normalize_page(page, total, page_size)
            rows = conn.execute(
                f"SELECT * FROM moderation_logs {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return _paged([dict(row) for row in rows], total, page, page_size)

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
