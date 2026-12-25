from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from app.config import (
    EnvConfig,
    is_placeholder_secret,
    validate_ai_api_key,
    validate_bot_token,
)
from app.crypto import decrypt_secret, encrypt_secret, secret_hint
from app.repository import Database
from app.service_config import connection_state, load_effective_env
from app.webui import create_app
from tests.test_core import build_env


CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


class ConnectionConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Database(Path(self.temp.name) / "connections.db")
        self.base = build_env(
            BOT_TOKEN="111111:env-token-value",
            AI_API_KEY="env-ai-key-value",
            AI_BASE_URL="https://env.example.test/v1",
            AI_MODEL="env-text-model",
        )

    def test_placeholders_are_not_live_credentials_and_webui_bootstrap_passes(self) -> None:
        env = build_env(
            BOT_TOKEN="123456789:REPLACE_WITH_BOTFATHER_TOKEN",
            AI_API_KEY="replace_with_your_ai_api_key",
        )
        self.assertFalse(env.bot_configured)
        self.assertFalse(env.ai_configured)
        self.assertFalse(env.vision_configured)
        env.validate_for_web()  # WEBUI credentials are still the only hard requirement.

        for value in ("", "你的bot token", "replace_with_your_ai_api_key", "CHANGE_ME"):
            self.assertTrue(is_placeholder_secret(value))
        for value in ("", "123", "123:bad token", ":secret", "abc:secret"):
            with self.assertRaises(ValueError):
                validate_bot_token(value)
        self.assertEqual(validate_bot_token("  123456789:AA_valid-token  "), "123456789:AA_valid-token")
        with self.assertRaises(ValueError):
            validate_ai_api_key("replace_with_your_ai_api_key")
        with self.assertRaises(ValueError):
            validate_ai_api_key("sk-bad key")
        self.assertEqual(validate_ai_api_key("  sk-valid-key  "), "sk-valid-key")

    def test_overlay_replaces_text_connection_and_follows_shared_vision_fallback(self) -> None:
        encrypted_bot = encrypt_secret("222222:webui-bot-value", self.base.webui_secret_key)
        encrypted_ai = encrypt_secret("webui-ai-key-value", self.base.webui_secret_key)
        row = self.repo.update_service_config(
            "web:admin",
            bot_token_enc=encrypted_bot,
            bot_token_hint=secret_hint("222222:webui-bot-value"),
            ai_api_key_enc=encrypted_ai,
            ai_api_key_hint=secret_hint("webui-ai-key-value"),
            ai_base_url="https://saved.example.test/v1/",
            ai_model="saved-text-model",
        )
        effective = load_effective_env(self.base, self.repo)
        self.assertEqual(effective.bot_token, "222222:webui-bot-value")
        self.assertEqual(effective.ai_api_key, "webui-ai-key-value")
        self.assertEqual(effective.ai_base_url, "https://saved.example.test/v1")
        self.assertEqual(effective.ai_model, "saved-text-model")
        # The original vision values resolved to the text values, so the saved
        # text connection must carry them along.
        self.assertEqual(effective.vision_api_key, "webui-ai-key-value")
        self.assertEqual(effective.vision_base_url, "https://saved.example.test/v1")
        self.assertEqual(effective.vision_model, "test-vision")
        self.assertTrue(effective.bot_configured and effective.ai_configured and effective.vision_configured)

        state = connection_state(effective, row)
        self.assertEqual(state["bot_source"], "webui")
        self.assertEqual(state["bot_hint"], secret_hint("222222:webui-bot-value"))
        self.assertEqual(state["ai_source"], "webui")
        self.assertNotIn("222222:webui-bot-value", str(state))
        self.assertNotIn("webui-ai-key-value", str(state))

        separate = replace(
            self.base,
            vision_api_key="separate-vision-key",
            vision_base_url="https://vision.example.test/v1",
        )
        effective_vision = load_effective_env(separate, self.repo)
        self.assertEqual(effective_vision.vision_api_key, "separate-vision-key")
        self.assertEqual(effective_vision.vision_base_url, "https://vision.example.test/v1")
        self.assertEqual(effective_vision.ai_api_key, "webui-ai-key-value")

    def test_wrong_webui_secret_falls_back_to_env_and_reports_env_source(self) -> None:
        other_secret = "some-different-webui-secret-that-is-long-enough"
        self.repo.update_service_config(
            "web:admin",
            bot_token_enc=encrypt_secret("333333:unreadable", other_secret),
            bot_token_hint=secret_hint("333333:unreadable"),
            ai_api_key_enc=encrypt_secret("unreadable-ai-key", other_secret),
            ai_api_key_hint=secret_hint("unreadable-ai-key"),
        )
        effective = load_effective_env(self.base, self.repo)
        self.assertEqual(effective.bot_token, self.base.bot_token)
        self.assertEqual(effective.ai_api_key, self.base.ai_api_key)
        state = connection_state(effective, self.repo.get_service_config())
        self.assertEqual(state["bot_source"], "env")
        self.assertEqual(state["ai_source"], "env")
        self.assertEqual(state["bot_hint"], secret_hint(self.base.bot_token))
        self.assertEqual(state["ai_hint"], secret_hint(self.base.ai_api_key))


class ConnectionWebUITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = str(Path(self.temp.name) / "web-connections.db")
        self.env = replace(
            build_env(),
            bot_token="",
            ai_api_key="",
            vision_api_key="",
            database_path=self.db_path,
        )
        self.env.validate_for_web()
        self.app = create_app(self.env)
        self.repo: Database = self.app.state.repo
        self.client = TestClient(self.app, base_url="http://testserver")
        self.addCleanup(self.client.close)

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
                "password": self.env.webui_password,
                "next": "/",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/")

    def test_page_and_health_work_without_bot_or_ai_credentials(self) -> None:
        self.app.state.managed_bot = True
        self.app.state.service_status.bot_state = "unconfigured"
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json(), {"status": "ok", "service": "adguard", "bot": "unconfigured"})

        anonymous = self.client.get("/connections", follow_redirects=False)
        self.assertEqual(anonymous.status_code, 303)
        self.assertTrue(anonymous.headers["location"].startswith("/login"))

        self._login()
        page = self.client.get("/connections")
        self.assertEqual(page.status_code, 200)
        for marker in ("接口与模型", "Bot 尚未启动", "等待 BOT_TOKEN", "BOT_TOKEN", "AI_API_KEY"):
            self.assertIn(marker, page.text)
        # Both secret inputs must be blank on GET; only their masked stored/effective values are shown.
        self.assertNotRegex(page.text, r'name="bot_token"[^>]*value="[^"]+"')
        self.assertNotRegex(page.text, r'name="ai_api_key"[^>]*value="[^"]+"')

    def test_save_encrypts_secrets_persists_and_wakes_runtime(self) -> None:
        self._login()
        token = self._csrf("/connections")
        bot_value = "123456789:AA_unit_secret_token_9876"
        ai_value = "sk-unit-secret-ai-key-5555"
        old_env = self.app.state.env
        runtime = SimpleNamespace(env=old_env, ai=SimpleNamespace(env=old_env))
        self.app.state.runtime = runtime
        reload_event = asyncio.Event()
        self.app.state.bot_reload = reload_event
        self.app.state.service_status.bot_state = "unconfigured"

        response = self.client.post(
            "/connections",
            data={
                "csrf_token": token,
                "bot_token": bot_value,
                "ai_api_key": ai_value,
                "ai_base_url": "https://saved.example.test/v1/",
                "ai_model": "saved-model",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/connections")
        saved = self.repo.get_service_config()
        self.assertEqual(decrypt_secret(saved["bot_token_enc"], self.env.webui_secret_key), bot_value)
        self.assertEqual(decrypt_secret(saved["ai_api_key_enc"], self.env.webui_secret_key), ai_value)
        self.assertEqual(saved["bot_token_hint"], "…9876")
        self.assertEqual(saved["ai_api_key_hint"], "…5555")
        self.assertNotIn(bot_value, str(saved))
        self.assertNotIn(ai_value, str(saved))
        audit = self.repo.recent_audit(1)[0]
        self.assertEqual(audit["action"], "service_config.update")
        self.assertNotIn(bot_value, audit["details"])
        self.assertNotIn(ai_value, audit["details"])

        effective = self.app.state.env
        self.assertEqual(effective.bot_token, bot_value)
        self.assertEqual(effective.ai_api_key, ai_value)
        self.assertEqual(effective.vision_api_key, ai_value)
        self.assertEqual(effective.ai_base_url, "https://saved.example.test/v1")
        self.assertEqual(effective.vision_base_url, "https://saved.example.test/v1")
        self.assertEqual(effective.ai_model, "saved-model")
        self.assertIs(runtime.env, effective)
        self.assertIs(runtime.ai.env, effective)
        self.assertTrue(reload_event.is_set())

        page = self.client.get("/connections")
        self.assertEqual(page.status_code, 200)
        self.assertIn("WebUI 已保存", page.text)
        self.assertIn("…9876", page.text)
        self.assertIn("…5555", page.text)
        self.assertNotIn(bot_value, page.text)
        self.assertNotIn(ai_value, page.text)

        # A new app/process reading the same DB and skeleton env gets the saved values.
        reopened = create_app(self.env)
        self.assertEqual(reopened.state.env.bot_token, bot_value)
        self.assertEqual(reopened.state.env.ai_api_key, ai_value)
        self.assertEqual(reopened.state.env.ai_model, "saved-model")
        self.assertEqual(reopened.state.base_env.bot_token, "")

        # Blank secret inputs preserve stored secrets; an already-running bot
        # only needs a restart when the token (or a failed/missing bot) changes.
        reload_event.clear()
        self.app.state.service_status.bot_state = "running"
        second = self.client.post(
            "/connections",
            data={
                "csrf_token": token,
                "bot_token": "",
                "ai_api_key": "",
                "ai_base_url": "https://saved.example.test/v1",
                "ai_model": "saved-model-2",
            },
            follow_redirects=False,
        )
        self.assertEqual(second.status_code, 303)
        saved_again = self.repo.get_service_config()
        self.assertEqual(saved_again["bot_token_enc"], saved["bot_token_enc"])
        self.assertEqual(saved_again["ai_api_key_enc"], saved["ai_api_key_enc"])
        self.assertEqual(decrypt_secret(saved_again["bot_token_enc"], self.env.webui_secret_key), bot_value)
        self.assertEqual(self.app.state.env.ai_model, "saved-model-2")
        self.assertFalse(reload_event.is_set())

    def test_invalid_values_are_rejected_without_overwriting_saved_config(self) -> None:
        self._login()
        token = self._csrf("/connections")
        # Missing CSRF is rejected before parsing any fields.
        self.assertEqual(
            self.client.post("/connections", data={"bot_token": "1:abc"}, follow_redirects=False).status_code,
            403,
        )
        placeholder = self.client.post(
            "/connections",
            data={"csrf_token": token, "bot_token": "你的bot token", "ai_api_key": "", "ai_base_url": "", "ai_model": ""},
            follow_redirects=True,
        )
        self.assertEqual(placeholder.status_code, 200)
        self.assertIn("占位符", placeholder.text)
        self.assertEqual(self.repo.get_service_config()["bot_token_enc"], "")

        bad_url = self.client.post(
            "/connections",
            data={"csrf_token": token, "bot_token": "", "ai_api_key": "sk-valid-key", "ai_base_url": "ftp://bad", "ai_model": ""},
            follow_redirects=True,
        )
        self.assertEqual(bad_url.status_code, 200)
        self.assertIn("必须以 http", bad_url.text)
        self.assertFalse(self.app.state.env.bot_configured)
        self.assertEqual(self.repo.get_service_config()["ai_base_url"], "")

    def test_malformed_url_is_rejected_without_server_error(self) -> None:
        self._login()
        token = self._csrf("/connections")
        response = self.client.post(
            "/connections",
            data={
                "csrf_token": token,
                "bot_token": "",
                "ai_api_key": "",
                "ai_base_url": "http://[",
                "ai_model": "",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/connections")
        page = self.client.get("/connections")
        self.assertEqual(page.status_code, 200)
        self.assertIn("AI_BASE_URL 必须以 http", page.text)
        self.assertEqual(self.repo.get_service_config()["ai_base_url"], "")


if __name__ == "__main__":
    unittest.main()
