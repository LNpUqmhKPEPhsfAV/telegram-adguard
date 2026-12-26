from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ..utils import to_iso, utcnow


class RulesMixin:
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
