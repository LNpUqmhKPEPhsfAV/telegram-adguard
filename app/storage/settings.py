from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..settings_schema import SETTING_BY_KEY, merge_stored_settings, validate_settings_patch
from ..utils import to_iso, utcnow


class SettingsMixin:
    SERVICE_CONFIG_COLUMNS = {
        "bot_token_enc", "bot_token_hint", "ai_api_key_enc", "ai_api_key_hint",
        "ai_base_url", "ai_model",
    }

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
