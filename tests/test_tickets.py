from __future__ import annotations

import asyncio
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.ai import TicketQuality
from app.config import EnvConfig
from app.prefilter import evaluate_prefilter
from app.repository import Database
from app.ticket_alerts import alert_ticket
from app.tickets import DELEGATE_PERMISSIONS, assess_ticket_with_ai
from app.crypto import decrypt_secret
from app.utils import utcnow
from app.webui import create_app
from tests.test_core import build_env
from tests.test_webui import CSRF_RE


class TicketWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Database(Path(tmp.name) / "t.sqlite")
        self.env = replace(build_env(), alert_chat_ids=(777,),
                           bot_token="123456:TEST-TOKEN-NOT-REAL",
                           database_path=str(Path(tmp.name) / "t.sqlite"),
                           webui_password="correct horse battery staple",
                           webui_secret_key="ticket-test-secret-key-for-authentication-only_1",
                           webui_cookie_secure=False)
        self.repo.create_ticket(user_id=1, username="u", display_name="U", chat_id=None,
                                subject="误删", body="请求复核", category="false_positive")
        self.staff = SimpleNamespace(id=3001)
        self.repo.upsert_group_admin(chat_id=-1001, user_id=3001, username="staff",
                                    display_name="管理员", permissions=list(DELEGATE_PERMISSIONS),
                                    created_by="test")

    def test_ai_quality_never_overwrites_staff_priority_or_visibility(self) -> None:
        async def run():
            async def result(**kwargs):
                return SimpleNamespace(result=TicketQuality(quality="genuine", score=.82,
                    reason="描述具体", suggestion="核对日志", priority="urgent"), model="stub-model")
            ai = SimpleNamespace(assess_ticket=result)
            self.assertIsNotNone(await assess_ticket_with_ai(self.repo, ai, 1))
            ticket = self.repo.get_ticket(1)
            self.assertEqual(ticket["priority"], "normal")
            self.assertEqual(ticket["ai_priority"], "urgent")
            self.assertEqual(ticket["ai_quality"], "genuine")
            async def fail(**kwargs):
                raise RuntimeError("no provider")
            self.assertIsNone(await assess_ticket_with_ai(self.repo, SimpleNamespace(assess_ticket=fail), 1))
            self.assertEqual(self.repo.get_ticket(1)["ai_quality"], "genuine")
        asyncio.run(run())

    def test_notification_once_and_skip_disabled(self) -> None:
        async def run():
            bot = SimpleNamespace(sent=[], fail=False)
            async def send(**kwargs):
                if bot.fail:
                    raise RuntimeError("offline")
                bot.sent.append(kwargs)
            bot.send_message = send
            settings = self.repo.get_settings()
            disabled = dict(settings, alert_enabled=False)
            self.assertEqual(await alert_ticket(bot, self.repo, ticket_id=1, settings=disabled, alert_chat_ids=(777,)), 0)
            self.assertIsNone(self.repo.get_ticket(1)["notified_at"])
            self.assertEqual(await alert_ticket(bot, self.repo, ticket_id=1, settings=settings, alert_chat_ids=(777,), ai_quality="genuine"), 1)
            self.assertEqual(await alert_ticket(bot, self.repo, ticket_id=1, settings=settings, alert_chat_ids=(777,)), 0)
            self.assertEqual(len(bot.sent), 1)
            self.assertIn("误杀反馈", bot.sent[0]["text"])
            self.assertNotIn("核对日志", bot.sent[0]["text"])
        asyncio.run(run())

    def test_authorized_staff_scopes_and_user_cannot_read_internal(self) -> None:
        app = create_app(self.env)
        repo = app.state.repo
        repo.register_group(-1001, "A", None)
        repo.create_ticket(user_id=2, username="v", display_name="V", chat_id=-1001,
                           subject="另一个", body="申诉", category="appeal")
        with TestClient(app, base_url="http://testserver") as client:
            client.get("/login")
            token = CSRF_RE.search(client.get("/login").text).group(1)
            self.assertEqual(client.post("/login", data={"csrf_token": token, "username": "admin",
                        "password": "correct horse battery staple", "next": "/tickets"}, follow_redirects=False).status_code, 303)
            content = client.get("/tickets").text
            self.assertIn("误删", content)
            self.assertIn("申诉", content)
            self.assertEqual(client.get("/tickets/1").status_code, 200)
        # An unrelated delegate only sees explicitly granted tickets.
        from urllib.parse import quote

        def browser_form(br, url, pairs, *, add_csrf=True):
            page = br.get(url).text
            fields = ([("csrf_token", CSRF_RE.search(page).group(1))] if add_csrf else []) + list(pairs)
            body = "&".join(quote(str(key), safe="") + "=" + quote(str(value), safe="") for key, value in fields)
            return br.post(url, content=body, headers={"content-type": "application/x-www-form-urlencoded"}, follow_redirects=False)

        code = repo.create_login_code(user_id=3001, username="staff", display_name="管理员")
        with TestClient(app, base_url="http://testserver", follow_redirects=False) as browser_client:
            csrf = CSRF_RE.search(client.get("/login").text).group(1)
            self.assertEqual(client.post("/login/code", data={"csrf_token": CSRF_RE.search(client.get("/login").text).group(1), "code": code}, follow_redirects=False).status_code, 303)
            content = client.get("/tickets").text
            self.assertIn("另一个", content)
            self.assertNotIn("误删", content)
            self.assertEqual(client.get("/tickets/1").status_code, 403)
            self.assertEqual(client.get("/settings").status_code, 200)
            self.assertIn('id="set-alert_enabled" name="alert_enabled" type="checkbox" checked', client.get("/settings?chat_id=-1001").text)
            self.assertEqual(client.get("/ai").status_code, 403)
            self.assertEqual(client.get("/tickets/2").status_code, 200)
            # Keep the explicit marker plus the browser-submitted value pairs.
            for payload, enabled in [({"hidden": True, "value": "on"}, True), ({"hidden": True}, False)]:
                control = {"explicit__alert_enabled": "1"} if payload.get("hidden") else {}
                if "value" in payload:
                    control["alert_enabled"] = payload["value"]
                response = client.post("/settings", data={"csrf_token": CSRF_RE.search(client.get("/settings?chat_id=-1001").text).group(1),
                    "chat_id": "-1001", "threshold": "0.82", **control}, follow_redirects=False)
                self.assertEqual(response.status_code, 303, response.text)
                self.assertIs(repo.get_group_overrides(-1001)["alert_enabled"], enabled)
                token = CSRF_RE.search(client.get("/settings?chat_id=-1001").text).group(1)
            unset = client.post("/settings", data={"csrf_token": token, "chat_id": "-1001",
                "threshold": "0.82", "explicit__alert_enabled": "1"}, follow_redirects=False)
            self.assertEqual(unset.status_code, 303)
            # Already explicit false; a later rendered submit sends the checked pair only.
            token = CSRF_RE.search(client.get("/settings?chat_id=-1001").text).group(1)
            self.assertFalse(self.repo.get_group_overrides(-1001)["alert_enabled"])
            self.assertEqual(client.post("/settings", data={"csrf_token": token, "chat_id": "-1001",
                "threshold": "0.82", "alert_enabled": "on", "explicit__alert_enabled": "1"}, follow_redirects=False).status_code, 303)
            self.assertTrue(self.repo.get_group_overrides(-1001)["alert_enabled"])
            token = CSRF_RE.search(client.get("/settings?chat_id=-1001").text).group(1)
            # Duplicate hidden scope selections (e.g. ten unselected groups) must not fail.
            response = client.post("/settings", content="csrf_token=" + token + "&chat_id=-1001&chat_id=-1001&threshold=0.83",
                headers={"content-type": "application/x-www-form-urlencoded"}, follow_redirects=False)
            self.assertEqual(response.status_code, 303)

    def test_rules_are_scoped_and_flagged_off_are_not_sent(self) -> None:
        self.repo.register_group(-1001, "A", None)
        self.repo.add_custom_rule(chat_id=None, name="全局", pattern="秘密折扣", risk=3)
        self.repo.add_custom_rule(chat_id=-1002, name="仅B", pattern="内部活动", risk=3)
        self.repo.add_custom_rule(chat_id=-1001, name="停用", pattern="停用也词", risk=3, enabled=False)
        enabled = self.repo.list_custom_rules(-1001, only_enabled=True)
        self.assertEqual({x["name"] for x in enabled}, {"全局"})
        self.assertTrue(evaluate_prefilter("这是一个秘密折扣", custom_rules=enabled).suspicious)
        self.assertFalse(evaluate_prefilter("你好，周末去爬山吗", custom_rules=enabled).suspicious)
        self.assertFalse(evaluate_prefilter("这是停用也词", custom_rules=[self.repo.get_custom_rule(3)]).suspicious)

    def test_web_ticket_ai_auto_switch(self) -> None:
        self.repo.update_settings({"ticket_auto_ai_review": False}, "test")
        app = create_app(self.env)
        with TestClient(app, base_url="http://testserver") as client:
            token = CSRF_RE.search(client.get("/login").text).group(1)
            client.post("/login", data={"csrf_token": token, "username": "admin",
                        "password": "correct horse battery staple", "next": "/tickets"})
            token = CSRF_RE.search(client.get("/tickets").text).group(1)
            with patch("app.webui.assess_ticket_with_ai") as mock_assess:
                response = client.post("/tickets", data={"csrf_token": token, "subject": "测试",
                    "body": "关闭自动初筛的正文", "category": "other"}, follow_redirects=False)
                self.assertEqual(response.status_code, 303, response.text)
                mock_assess.assert_not_awaited()

    def test_web_ticket_ai_auto_review_uses_patchable_assessor(self) -> None:
        self.repo.update_settings({"ticket_auto_ai_review": True}, "test")
        app = create_app(self.env)
        with TestClient(app, base_url="http://testserver") as client:
            token = CSRF_RE.search(client.get("/login").text).group(1)
            client.post("/login", data={"csrf_token": token, "username": "admin",
                        "password": "correct horse battery staple", "next": "/tickets"})
            token = CSRF_RE.search(client.get("/tickets").text).group(1)
            with patch("app.webui.assess_ticket_with_ai", new_callable=AsyncMock,
                       return_value="genuine") as mock_assess:
                response = client.post("/tickets", data={"csrf_token": token, "subject": "测试",
                    "body": "开启自动初筛的正文", "category": "other"}, follow_redirects=False)
                self.assertEqual(response.status_code, 303, response.text)
                mock_assess.assert_awaited_once()

    def test_group_settings_do_not_flatten_unchecked_inherited_switches(self) -> None:
        app = create_app(self.env)
        repo = app.state.repo
        repo.register_group(-1001, "A", None)
        repo.upsert_group_admin(chat_id=-1001, user_id=3001, username="staff", display_name="管理员", permissions=["settings"], created_by="test")
        self.assertEqual(repo.get_group_overrides(-1001), {})
        with TestClient(app, base_url="http://testserver") as client:
            client.follow_redirects = False
            token = CSRF_RE.search(client.get("/login").text).group(1)
            code = app.state.repo.create_login_code(user_id=3001, username="staff", display_name="管理员")
            self.assertEqual(client.post("/login/code", data={"csrf_token": token, "code": code}).status_code, 303)
            self.assertEqual(client.get("/settings").status_code, 200)
            self.assertNotIn('-1002', client.get("/settings").text)
            token = CSRF_RE.search(client.get("/settings?chat_id=-1001").text).group(1)
            # A partial form must leave unsent boolean controls inherited.
            saved = client.post("/settings", data={
                "csrf_token": token, "chat_id": "-1001", "threshold": "0.82",
            }, follow_redirects=False)
            self.assertEqual(saved.status_code, 303, saved.text)
            self.assertEqual(set(self.repo.get_group_overrides(-1001)), {"threshold"})
            # Explicit unchecked controls win over any inherited true default.
            # Browser real submission pair: hidden marker precedes the enabled check.
            # This TestClient encodes FormData from a dict; keep both externally visible controls.
            # Repeatedly round-trip the rendered form with the alert switch.
            for enabled in (True, False):
                pairs = [("csrf_token", token), ("chat_id", "-1001"), ("threshold", "0.82")]
                for name in ("alert_enabled", "ai_enabled", "prefilter_enabled", "profile_check_enabled"):
                    pairs.append(("explicit__" + name, "1"))
                    if enabled and name == "alert_enabled":
                        pairs.append((name, "1"))
                response = client.post("/settings", content="&".join("{}={}".format(k, v) for k, v in pairs), headers={"content-type": "application/x-www-form-urlencoded"}, follow_redirects=False)
                self.assertEqual(response.status_code, 303)
                self.assertIs(self.repo.get_group_overrides(-1001)["alert_enabled"], enabled)
                self.assertIs(self.repo.get_group_overrides(-1001)["ai_enabled"], False)
                self.assertIs(self.repo.get_group_overrides(-1001)["prefilter_enabled"], False)
                self.assertIs(self.repo.get_group_overrides(-1001)["profile_check_enabled"], False)
                token = CSRF_RE.search(client.get("/settings?chat_id=-1001").text).group(1)
            for enabled, refreshed in ((True, True), (False, False), (True, True), (False, False)):
                token = CSRF_RE.search(client.get("/settings?chat_id=-1001").text).group(1)
                response = client.post("/settings", data={"csrf_token": token, "chat_id": "-1001", "threshold": "0.82",
                    "alert_enabled": "on", "explicit__alert_enabled": "1", "explicit__ai_enabled": "1",
                    "explicit__prefilter_enabled": "1", "explicit__profile_check_enabled": "1",
                    "ai_enabled": "1", "prefilter_enabled": "1", "profile_check_enabled": "1"} if enabled else {
                    "csrf_token": token, "chat_id": "-1001", "threshold": "0.82", "explicit__alert_enabled": "1",
                    "explicit__ai_enabled": "1", "explicit__prefilter_enabled": "1", "explicit__profile_check_enabled": "1",
                    "ai_enabled": "1", "prefilter_enabled": "1", "profile_check_enabled": "1"})
                self.assertEqual(response.status_code, 303)
                self.assertIs(self.repo.get_group_overrides(-1001)["alert_enabled"], enabled)
                refreshed = 'id="set-alert_enabled" name="alert_enabled" type="checkbox" checked' in client.get("/settings?chat_id=-1001").text
                self.assertIs(refreshed, enabled)
            self.assertTrue(self.repo.get_settings(chat_id=-1001)["ticket_auto_ai_review"])
            self.assertTrue(self.repo.get_settings()["alert_enabled"])
            # Enabled alert and disabled AI must render differently.
            later = client.get("/settings?chat_id=-1001").text
            self.assertNotIn('id="set-alert_enabled" name="alert_enabled" type="checkbox" checked', later)
            self.assertNotIn('name="alert_enabled" value="1"', later)
            self.assertIn('id="set-ai_enabled" name="ai_enabled" type="checkbox" checked', later)
            self.assertIn('name="ai_enabled" value="1"', later)
            self.assertEqual(client.post("/settings", data={"csrf_token": token, "chat_id": "-1001", "threshold": "0.82",
                "explicit__alert_enabled": "1", "explicit__ai_enabled": "1", "explicit__prefilter_enabled": "1",
                "explicit__profile_check_enabled": "1", "alert_enabled": "1", "ai_enabled": "1",
                "prefilter_enabled": "1", "profile_check_enabled": "1"}, follow_redirects=False).status_code, 303)
            self.assertIn('id="set-alert_enabled" name="alert_enabled" type="checkbox" checked', client.get("/settings?chat_id=-1001").text)
            reset = client.post("/settings/reset", data={"csrf_token": token, "chat_id": "-1001"})
            self.assertEqual(reset.status_code, 303)
            self.assertEqual(self.repo.get_group_overrides(-1001), {})
            self.assertIn("群组设置", client.get("/settings").text)

    def test_ai_provider_routes_encrypt_key_and_enforce_role_and_empty_enable(self) -> None:
        self.repo.upsert_group_admin(chat_id=-1001, user_id=3001, username="staff",
                                    display_name="管理员", permissions=[], created_by="test")
        app = create_app(self.env)
        repo = app.state.repo
        with TestClient(app, base_url="http://testserver") as client:
            client.follow_redirects = False
            token = CSRF_RE.search(client.get("/login").text).group(1)
            client.post("/login", data={"csrf_token": token, "username": "admin",
                        "password": "correct horse battery staple", "next": "/"})
            token = CSRF_RE.search(client.get("/ai").text).group(1)
            response = client.post("/ai/providers", data={"csrf_token": token, "name": "示例",
                "base_url": "https://example.com/v1", "api_key": "demo-only-key", "timeout_seconds": "10"})
            self.assertEqual(response.status_code, 303, response.text)
            page = client.get("/ai").text
            self.assertNotIn("demo-only-key", page)
            provider = repo.list_ai_providers()[0]
            self.assertNotEqual(provider["api_key_enc"], "demo-only-key")
            self.assertEqual(decrypt_secret(provider["api_key_enc"], self.env.webui_secret_key), "demo-only-key")
            route = client.post("/ai/routes", data={"csrf_token": token, "provider_id": str(provider["id"]),
                "kind": "text", "model": "demo-model", "label": "文本主路由", "priority": "3",
                "explicit__enabled": "1"})
            self.assertEqual(route.status_code, 303, route.text)
            token = CSRF_RE.search(client.get("/ai").text).group(1)
            row = repo.list_ai_routes()[0]
            self.assertFalse(row["enabled"])
            self.assertIn("demo-model", client.get("/ai").text)
            self.assertNotIn("demo-only-key", client.get("/ai").text)
            # A delegate cannot alter the global provider list.
            client.cookies.clear()
            code = repo.create_login_code(user_id=3001, username="staff", display_name="管理员")
            with TestClient(app, base_url="http://testserver") as browser:
                browser.follow_redirects = False
                anonymous = CSRF_RE.search(browser.get("/login").text).group(1)
                self.assertEqual(browser.post("/login/code", data={"csrf_token": anonymous, "code": code}).status_code, 303)
                delegate = CSRF_RE.search(browser.get("/tickets").text).group(1)
                self.assertEqual(browser.post("/ai/providers", data={"csrf_token": delegate}).status_code, 403)

    def test_rules_simulation_and_rule_permission_validations(self) -> None:
        app = create_app(self.env)
        repo = app.state.repo
        repo.register_group(-1001, "A", None)
        repo.register_group(-1002, "B", None)
        self.repo_id = repo.add_custom_rule(chat_id=-1001, name="一次规则", pattern="不该重复", risk=2, enabled=False)
        # A browser finishes the login redirect before submitting the rules form.
        # The client follows the login redirect before collecting a form token.
        with TestClient(app, base_url="http://testserver", follow_redirects=False) as client:
            client.follow_redirects = False
            token = CSRF_RE.search(client.get("/login").text).group(1)
            login = client.post("/login", data={"csrf_token": token, "username": "admin",
                        "password": "correct horse battery staple", "next": "/"})
            self.assertEqual(login.status_code, 303)
            self.assertEqual(client.get(login.headers["location"]).status_code, 200)

            def post_form(br, url, data):
                page = br.get(url if url in {"/rules", "/simulate"} else "/rules").text
                data = dict(data, csrf_token=CSRF_RE.search(page).group(1))
                return br.post(url, data=data, follow_redirects=False)

            # Browser payload has a hidden marker/checkbox pair for enabled.
            for scope_page, has_checkbox in [(False, False), (False, True), (True, False), (True, True)]:
                form = {"name": "禁用", "match_type": "keyword", "risk": "2",
                        "pattern": "glob_" + str(has_checkbox) if not scope_page else "local_" + str(has_checkbox),
                        "explicit__enabled": "1"}
                if has_checkbox:
                    form["enabled"] = "1"
                if scope_page:
                    form["chat_id"] = "-1001"
                self.assertEqual(post_form(client, "/rules?chat_id=-1001" if scope_page else "/rules", form).status_code, 303)
                rule = next(r for r in repo.list_custom_rules(only_enabled=False)
                            if r["pattern"] == form["pattern"])
                self.assertEqual(has_checkbox, bool(rule["enabled"]))
                self.assertEqual(rule["chat_id"], -1001 if scope_page else None)
            created = next(r for r in repo.list_custom_rules(only_enabled=False)
                           if r["pattern"] == "glob_True")
            self.assertEqual(post_form(client, f"/rules/{created['id']}/delete",
                {}).status_code, 303)
            self.assertEqual(len(repo.list_custom_rules(chat_id=-1001, only_enabled=False)), 4)
            self.assertEqual(sum(r.get("chat_id") == -1002 for r in repo.list_custom_rules(chat_id=-1002, only_enabled=True)), 0)
            post_form(client, "/rules", {"name": "无效", "pattern": "[[", "match_type": "regex", "risk": "2"})
            self.assertIn("规则未保存", client.get("/rules").text)
            # Re-enabling verifies the other matcher doesn't retain an invalid regex.
            self.assertEqual(post_form(client, f"/rules/{self.repo_id}/toggle",
                {"match_type": "regex"}).status_code, 303)
            self.assertEqual(repo.get_custom_rule(self.repo_id)["match_type"], "regex")
            self.assertTrue(repo.get_custom_rule(self.repo_id)["enabled"])
            self.assertEqual(post_form(client, f"/rules/{self.repo_id}/toggle", {}).status_code, 303)
            self.assertFalse(repo.get_custom_rule(self.repo_id)["enabled"])
            for hidden, checked, expected in [(False, False, False), (True, False, False), (True, True, True)]:
                form = {"chat_id": "-1001", "text": "希望有机会周一来"}
                if hidden:
                    form["explicit__strict"] = "1"
                if checked:
                    form["strict"] = "1"
                simulated = post_form(client, "/simulate", form)
                self.assertEqual(simulated.status_code, 200)
                self.assertIn("新成员严格" if expected else "普通", simulated.text)
            simulated = post_form(client, "/simulate", {"chat_id": "-1001", "text": "这是不该重复的内容"})
            self.assertEqual(simulated.status_code, 200)
            self.assertIn("不该重复", simulated.text)
            bad_id = post_form(client, "/simulate", {"text": "测试", "chat_id": "not-a-number"})
            self.assertEqual(bad_id.status_code, 303)
            self.assertIn("群组 ID 必须是整数", client.get("/rules").text)
            # A delegate without the rules permission cannot flip global rules.
            repo.upsert_group_admin(chat_id=-1001, user_id=3001, username="staff",
                                    display_name="staff", permissions=[], created_by="test")
            delegate = repo.create_login_code(user_id=3001, username="staff", display_name="staff")
            with TestClient(app, base_url="http://testserver") as br:
                br.follow_redirects = False
                token = CSRF_RE.search(br.get("/login").text).group(1)
                self.assertEqual(br.post("/login/code", data={"csrf_token": token, "code": delegate}).status_code, 303)
                token = CSRF_RE.search(br.get("/tickets").text).group(1)
                self.assertEqual(br.post(f"/rules/{self.repo_id}/toggle", data={"csrf_token": token}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
