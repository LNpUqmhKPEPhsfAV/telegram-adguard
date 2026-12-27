from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from ..utils import to_iso, truncate, utcnow
from .base import _normalize_page, _paged


class PoolMixin:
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
            page = _normalize_page(page, total, page_size)
            rows = conn.execute(
                f"SELECT * FROM account_pool {where} ORDER BY strikes DESC, last_seen_at DESC LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return _paged([dict(row) for row in rows], total, page, page_size)

    def get_samples(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT * FROM ad_samples WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)
            ).fetchall()
        return [dict(row) for row in rows]
