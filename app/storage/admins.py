from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta
from typing import Any

from ..utils import to_iso, utcnow


class AdminsMixin:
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
