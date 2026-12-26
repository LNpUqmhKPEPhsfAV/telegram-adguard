from __future__ import annotations

from datetime import datetime
from typing import Any

from ..utils import to_iso, utcnow


class AIConfigMixin:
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
