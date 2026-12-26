from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..utils import local_day_bounds, to_iso, utcnow
from .base import METRIC_FIELDS


class MetricsMixin:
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
                f"COALESCE(SUM(restored),0) AS restored, "
                f"COALESCE(SUM(alerts_sent),0) AS alerts_sent FROM metrics_daily WHERE {where}",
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
