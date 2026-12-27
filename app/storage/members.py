from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from ..utils import to_iso, utcnow
from .base import _id_filter, _normalize_page, _paged


class MembersMixin:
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
            page = _normalize_page(page, total, page_size)
            rows = conn.execute(
                f"SELECT * FROM whitelist {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (page - 1) * page_size],
            ).fetchall()
        return _paged([dict(row) for row in rows], total, page, page_size)
