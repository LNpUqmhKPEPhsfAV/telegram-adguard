from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from ..utils import to_iso, utcnow
from .base import _normalize_page, _paged


class AuditMixin:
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
            page = _normalize_page(page, total, page_size)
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
