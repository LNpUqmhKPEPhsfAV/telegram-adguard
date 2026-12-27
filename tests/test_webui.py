from __future__ import annotations

import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import EnvConfig
from app.repository import Database
from app.settings_schema import SETTING_SPECS, default_settings
from app.utils import day_key, load_tz, to_iso, utcnow
from app.webui import create_app


CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


class WebUITest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "adguard-test.db")
        self.env = replace(
            EnvConfig.from_env(dotenv=False),
            bot_token="123456:TEST-TOKEN-NOT-REAL",
            database_path=self.db_path,
            webui_username="admin",
            webui_password="correct horse battery staple",
            webui_secret_key="unit-test-secret-key-at-least-16-chars",
            webui_session_hours=12,
            webui_cookie_secure=False,
            timezone="Asia/Shanghai",
            defaults=default_settings(),
        )
        self.app = create_app(self.env)
        self.repo: Database = self.app.state.repo
        self.client = TestClient(self.app, base_url="http://testserver")
        self.addCleanup(self.client.close)

    # ------------------------------------------------------------------ helpers
    def _csrf(self, path: str = "/login") -> str:
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, f"GET {path} failed")
        match = CSRF_RE.search(response.text)
        self.assertIsNotNone(match, "csrf token missing from page")
        return match.group(1)

    def _login(self) -> None:
        token = self._csrf("/login")
        response = self.client.post(
            "/login",
            data={
                "csrf_token": token,
                "username": "admin",
                "password": "correct horse battery staple",
                "next": "/",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/")

    def _seed_log(self, **overrides):
        now = utcnow()
        data = {
            "created_at": to_iso(now),
            "chat_id": -1001000000001,
            "chat_title": "产品交流群",
            "message_id": 101,
            "user_id": 5001,
            "username": "promo_seller",
            "display_name": "推广小号",
            "source": "text",
            "original_text": "加我 Telegram @promo 领福利，日赚三百",
            "normalized_text": "加我 telegram @promo 领福利 日赚三百",
            "is_ad": 1,
            "score": 0.95,
            "threshold": 0.75,
            "category": "promo",
            "reason": "包含站外引流话术与收益承诺",
            "model": "deepseek-chat",
            "cached": 0,
            "prefilter_reason": "keyword:加我 telegram",
            "punishment": "mute",
            "delete_ok": 1,
            "punishment_ok": 1,
            "strike_applied": 1,
        }
        data.update(overrides)
        return self.repo.create_log(data)

    def _seed_everything(self, *, with_group: bool = True) -> None:
        tz = load_tz(self.env.timezone)
        today = day_key(utcnow(), tz)
        now = to_iso(utcnow())
        self._seed_log()
        self._seed_log(
            message_id=102,
            user_id=5002,
            username="channel_promo",
            display_name="福利频道投稿",
            actor_type="channel",
            sender_chat_id=-1009999999999,
            sender_chat_title="福利频道",
            forward_origin="channel",
            source="text",
            original_text="频道福利：点击链接领取彩金",
            normalized_text="频道福利 点击链接领取彩金",
            category="gambling",
            score=0.88,
            punishment="ban_channel",
            delete_ok=1,
            punishment_ok=1,
            strike_applied=0,
            reason="博彩推广与频道马甲",
        )
        self._seed_log(
            message_id=None,
            user_id=5003,
            username="pool_lurker",
            display_name="入群小号",
            source="account_pool_join",
            original_text="",
            normalized_text="",
            is_ad=1,
            score=None,
            threshold=None,
            category="other",
            reason="账号池命中：strikes=2",
            model=None,
            prefilter_reason=None,
            punishment="ban",
            delete_ok=0,
            punishment_ok=1,
            strike_applied=0,
        )
        self._seed_log(
            message_id=103,
            user_id=5004,
            username="wronged_member",
            display_name="被误伤的常驻成员",
            source="text",
            original_text="",
            normalized_text="",
            is_ad=1,
            score=0.78,
            punishment="delete_only",
            delete_ok=1,
            punishment_ok=0,
            strike_applied=0,
            reason="待验证恢复的无文本测试记录",
            category="other",
        )
        self._seed_log(
            message_id=104,
            user_id=5005,
            username="yesterday_user",
            display_name="昨日记录",
            source="text",
            created_at=to_iso(utcnow() - timedelta(days=1)),
            original_text="昨日广告",
            normalized_text="昨日广告",
            category="promo",
            score=0.91,
            punishment="delete_only",
            delete_ok=1,
            punishment_ok=0,
            strike_applied=0,
            reason="昨日测试记录",
        )

        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                if with_group:
                    conn.execute(
                        "INSERT INTO groups(chat_id, title, username, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
                        (-1001000000001, "产品交流群", "product_group", now, now),
                    )
                conn.execute(
                    "INSERT INTO account_pool(user_id, username, display_name, strikes, sample_count, "
                    "first_seen_at, last_seen_at, expires_at, last_reason, last_category, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        5001,
                        "promo_seller",
                        "推广小号",
                        2,
                        2,
                        now,
                        now,
                        to_iso(utcnow() + timedelta(days=30)),
                        "包含站外引流话术与收益承诺",
                        "promo",
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO account_pool(user_id, username, display_name, strikes, sample_count, "
                    "first_seen_at, last_seen_at, last_reason, last_category, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (5002, "channel_promo", "福利频道投稿", 1, 1, now, now, "博彩推广与频道马甲", "gambling", now),
                )
                conn.execute(
                    "INSERT INTO ad_samples(user_id, log_id, chat_id, chat_title, text_excerpt, source, "
                    "category, score, is_false_positive, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (5001, 1, -1001000000001, "产品交流群", "加我 Telegram @promo 领福利…", "text", "promo", 0.95, now),
                )
                conn.execute(
                    "INSERT INTO whitelist(chat_id, user_id, username, reason, added_by, created_at, expires_at) "
                    "VALUES(NULL, 7001, 'trusted_member', '人工复核为正常成员', 'web:admin', ?, ?)",
                    (now, to_iso(utcnow() + timedelta(days=30))),
                )
                conn.execute(
                    "INSERT INTO whitelist(chat_id, user_id, username, reason, added_by, created_at, expires_at) "
                    "VALUES(?, 7002, 'expired_member', '已过期示例', 'web:admin', ?, ?)",
                    (-1001000000001, now, to_iso(utcnow() - timedelta(days=1))),
                )

        # Metrics for today and the six days before it, spread across two chats.
        for age in range(7):
            day = day_key(utcnow() - timedelta(days=age), tz)
            for chat_id, base in ((-1001000000001, 5 - age), (-1001000000002, 2)):
                factor = max(base, 1)
                values = {
                    "total_messages": factor * 2,
                    "prefilter_skipped": factor,
                    "model_calls": factor,
                    "cache_hits": max(factor - 1, 0),
                    "ai_failures": 1 if age in (0, 2) and chat_id == -1001000000001 else 0,
                    "ads_detected": factor,
                    "deleted": factor,
                    "muted": 1 if age in (0, 1) else 0,
                    "banned": 1 if age in (0, 3) else 0,
                    "pool_restricted": 1 if age == 0 else 0,
                    "restored": 0,
                }
                for field, amount in values.items():
                    if amount:
                        self.repo.bump_metric(day, chat_id, field, amount)

    # ------------------------------------------------------------------ tests
    def test_login_required_login_logout_and_csrf(self) -> None:
        anonymous = self.client.get("/", follow_redirects=False)
        self.assertEqual(anonymous.status_code, 303)
        self.assertTrue(anonymous.headers["location"].startswith("/login"))

        # When a bot token is configured, /health reports the bot lifecycle.
        self.app.state.service_status.ready = True
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")

        login_page = self.client.get("/login")
        self.assertEqual(login_page.status_code, 200)
        self.assertIn("AdGuard 控制台", login_page.text)

        # Missing CSRF token is rejected.
        no_csrf = self.client.post(
            "/login",
            data={"username": "admin", "password": "correct horse battery staple", "next": "/"},
            follow_redirects=False,
        )
        self.assertEqual(no_csrf.status_code, 403)

        token = self._csrf("/login")
        wrong = self.client.post(
            "/login",
            data={
                "csrf_token": token,
                "username": "admin",
                "password": "wrong-password",
                "next": "/",
            },
            follow_redirects=False,
        )
        self.assertEqual(wrong.status_code, 401)
        self.assertIn("账号或密码不正确", wrong.text)

        self._login()

        for path, marker in (
            ("/", "运行概览"),
            ("/logs", "拦截日志"),
            ("/pool", "广告账号池"),
            ("/whitelist", "白名单"),
            ("/settings", "阈值与开关"),
        ):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, f"GET {path}")
            self.assertIn(marker, response.text)
            self.assertIn("default-src 'self'", response.headers.get("content-security-policy", ""))
            self.assertEqual(response.headers.get("x-frame-options"), "DENY")

        # An authenticated visit to /login goes straight to the app.
        redirect = self.client.get("/login", follow_redirects=False)
        self.assertEqual(redirect.status_code, 303)
        self.assertEqual(redirect.headers["location"], "/")

        # Mutations require a CSRF token.
        no_csrf_add = self.client.post(
            "/whitelist/add",
            data={"user_id": "8888", "days": "0", "reason": "x", "chat_id": ""},
            follow_redirects=False,
        )
        self.assertEqual(no_csrf_add.status_code, 403)
        self.assertEqual(self.repo.list_whitelist(search="8888")["total"], 0)

        logout = self.client.post("/logout", data={"csrf_token": self._csrf("/")}, follow_redirects=False)
        self.assertEqual(logout.status_code, 303)
        self.assertEqual(logout.headers["location"], "/login")
        after_logout = self.client.get("/", follow_redirects=False)
        self.assertEqual(after_logout.status_code, 303)

    def test_pages_and_log_filters_render_with_seeded_data(self) -> None:
        self._seed_everything()
        self._login()

        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("产品交流群", dashboard.text)
        self.assertIn("推广小号", dashboard.text)
        self.assertIn("近 7 日广告判定", dashboard.text)
        self.assertIn("分类占比", dashboard.text)
        self.assertIn("引流推广", dashboard.text)
        self.assertIn("AI 失败", dashboard.text)
        self.assertIn("次模型调用失败", dashboard.text)
        self.assertIn("今日拦截判定", dashboard.text)

        logs = self.client.get("/logs")
        self.assertEqual(logs.status_code, 200)
        self.assertIn("共 5 条记录", logs.text)
        self.assertIn("加我 Telegram @promo", logs.text)
        self.assertIn("频道马甲", logs.text)
        self.assertIn("福利频道", logs.text)
        self.assertIn("账号池·入群", logs.text)
        self.assertIn("一键恢复", logs.text)

        filtered = self.client.get("/logs", params={"q": "promo_seller"})
        self.assertEqual(filtered.status_code, 200)
        self.assertIn("共 1 条记录", filtered.text)
        self.assertNotIn("昨日记录", filtered.text)

        category = self.client.get("/logs", params={"category": "gambling"})
        self.assertIn("共 1 条记录", category.text)
        self.assertIn("福利频道投稿", category.text)

        un_restored = self.client.get("/logs", params={"restored": "no"})
        self.assertIn("共 5 条记录", un_restored.text)

        empty = self.client.get("/logs", params={"q": "绝对不存在的关键词abcxyz"})
        self.assertEqual(empty.status_code, 200)
        self.assertIn("没有符合条件的日志", empty.text)

        # Out-of-range pages / malformed filters must not 500.
        weird = self.client.get(
            "/logs",
            params={
                "page": "999999",
                "chat_id": "not-an-int",
                "category": "bogus",
                "source": "bogus",
                "date": "2026-99-99",
                "restored": "bogus",
            },
        )
        self.assertEqual(weird.status_code, 200)
        self.assertIn("共 5 条记录", weird.text)

        yesterday_utc = (utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
        by_date = self.client.get("/logs", params={"date": yesterday_utc})
        self.assertEqual(by_date.status_code, 200)
        self.assertIn("昨日记录", by_date.text)

        pool = self.client.get("/pool")
        self.assertEqual(pool.status_code, 200)
        self.assertIn("推广小号", pool.text)
        self.assertIn("strikes 2", pool.text)
        self.assertIn("申诉解封", pool.text)
        self.assertIn("加我 Telegram @promo", pool.text)

        whitelist = self.client.get("/whitelist")
        self.assertEqual(whitelist.status_code, 200)
        self.assertIn("trusted_member", whitelist.text)
        self.assertIn("已过期", whitelist.text)
        self.assertIn("7001", whitelist.text)

        settings = self.client.get("/settings")
        self.assertEqual(settings.status_code, 200)
        self.assertIn('name="threshold"', settings.text)
        self.assertIn("0.75", settings.text)
        self.assertIn("新成员观察期", settings.text)

        static_css = self.client.get("/static/app.css")
        self.assertEqual(static_css.status_code, 200)
        self.assertIn("--accent", static_css.text)
        static_js = self.client.get("/static/app.js")
        self.assertEqual(static_js.status_code, 200)
        self.assertIn("data-confirm", static_js.text)

    def test_restore_release_whitelist_and_settings_actions(self) -> None:
        self._seed_everything(with_group=False)
        self._login()
        token = self._csrf("/")

        # One-click restore of the safe no-text delete_only test record (no Telegram network call).
        log = self.repo.list_logs(search="待验证恢复", page_size=10)["items"][0]
        self.assertIsNone(log["restored_at"])
        restored = self.client.post(
            f"/logs/{log['id']}/restore",
            data={"csrf_token": token, "next": "/logs?restored=no"},
            follow_redirects=False,
        )
        self.assertEqual(restored.status_code, 303)
        self.assertEqual(restored.headers["location"], "/logs?restored=no")
        saved = self.repo.get_log(log["id"])
        self.assertIsNotNone(saved["restored_at"])
        self.assertEqual(saved["restored_by"], "web:admin")
        self.assertEqual(saved["feedback_recorded"], 1)
        with closing(sqlite3.connect(self.db_path)) as conn:
            feedback = conn.execute("SELECT text FROM feedback_samples WHERE log_id=?", (log["id"],)).fetchone()
            self.assertIsNotNone(feedback)
        following = self.client.get("/logs", params={"restored": "yes"})
        self.assertIn("共 1 条记录", following.text)
        self.assertIn("已恢复", following.text)

        # Posting the same restore again is a friendly flash error, not a 500.
        again = self.client.post(
            f"/logs/{log['id']}/restore",
            data={"csrf_token": token, "next": "/logs"},
            follow_redirects=True,
        )
        self.assertEqual(again.status_code, 200)
        self.assertIn("已经恢复过了", again.text)

        # Appeals: release an account, clear its pool record, add a global 7-day whitelist.
        released = self.client.post(
            "/pool/5001/release",
            data={"csrf_token": token, "days": "7", "next": "/pool"},
            follow_redirects=False,
        )
        self.assertEqual(released.status_code, 303)
        self.assertEqual(released.headers["location"], "/pool")
        self.assertIsNone(self.repo.get_pool_record(5001))
        wl_rows = self.repo.list_whitelist(search="promo_seller")["items"]
        self.assertEqual(len(wl_rows), 1)
        self.assertIsNone(wl_rows[0]["chat_id"])
        pool_after = self.client.get("/pool")
        self.assertNotIn("推广小号", pool_after.text)
        self.assertIn("5002", pool_after.text)

        # Manual whitelist add + remove through the WebUI.
        added = self.client.post(
            "/whitelist/add",
            data={
                "csrf_token": token,
                "user_id": "7007",
                "chat_id": "",
                "days": "3",
                "reason": "人工复核加白",
            },
            follow_redirects=False,
        )
        self.assertEqual(added.status_code, 303)
        new_rows = self.repo.list_whitelist(search="7007")["items"]
        self.assertEqual(len(new_rows), 1)
        new_id = new_rows[0]["id"]
        listed = self.client.get("/whitelist", params={"q": "7007"})
        self.assertIn("人工复核加白", listed.text)
        removed = self.client.post(
            f"/whitelist/{new_id}/delete",
            data={"csrf_token": token, "next": "/whitelist"},
            follow_redirects=False,
        )
        self.assertEqual(removed.status_code, 303)
        self.assertEqual(self.repo.list_whitelist(search="7007")["total"], 0)

        # Valid settings update persists and the settings page reflects it.
        current = self.repo.get_settings()
        form = {"csrf_token": token}
        for spec in SETTING_SPECS:
            if spec.kind == "bool":
                if current[spec.key]:
                    form[spec.key] = "on"
            else:
                form[spec.key] = str(current[spec.key])
        form["threshold"] = "0.83"
        updated = self.client.post("/settings", data=form, follow_redirects=False)
        self.assertEqual(updated.status_code, 303)
        self.assertAlmostEqual(self.repo.get_settings()["threshold"], 0.83)
        after = self.client.get("/settings")
        self.assertIn('value="0.83"', after.text)

        # Invalid combination is rejected with a flash error and nothing is saved.
        bad_form = dict(form)
        bad_form["threshold"] = "0.83"
        bad_form["mute_after_strikes"] = "9"
        bad_form["ban_after_strikes"] = "3"
        rejected = self.client.post("/settings", data=bad_form, follow_redirects=True)
        self.assertEqual(rejected.status_code, 200)
        self.assertIn("设置未保存", rejected.text)
        self.assertEqual(self.repo.get_settings()["mute_after_strikes"], current["mute_after_strikes"])
        self.assertEqual(self.repo.get_settings()["ban_after_strikes"], current["ban_after_strikes"])

    def test_login_code_rate_limit_and_proxy_real_ip(self) -> None:
        fresh_client = TestClient(self.app, client=("127.0.0.1", 50000))
        login_page = fresh_client.get("/login")
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.text).group(1)

        # Repeated invalid login codes from the same client IP trigger 429.
        for _ in range(8):
            resp = fresh_client.post(
                "/login/code",
                data={"csrf_token": csrf, "code": "BADCODE1"},
                headers={"X-Real-IP": "198.51.100.10"},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 401)
        blocked = fresh_client.post(
            "/login/code",
            data={"csrf_token": csrf, "code": "BADCODE1"},
            headers={"X-Real-IP": "198.51.100.10"},
            follow_redirects=False,
        )
        self.assertEqual(blocked.status_code, 429)

        # A different X-Real-IP behind loopback proxy is not blocked.
        code = self.repo.create_login_code(user_id=1001, username="boss", display_name="Boss")
        ok = fresh_client.post(
            "/login/code",
            data={"csrf_token": csrf, "code": code},
            headers={"X-Real-IP": "198.51.100.11"},
            follow_redirects=False,
        )
        self.assertEqual(ok.status_code, 303)


if __name__ == "__main__":
    unittest.main()
