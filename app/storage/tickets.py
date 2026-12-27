from __future__ import annotations

from datetime import datetime
from typing import Any

from ..utils import to_iso, utcnow
from .base import _id_filter, _normalize_page, _paged


class TicketMixin:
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
            page = _normalize_page(page, total, page_size)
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
