from __future__ import annotations

import asyncio
import signal
import socket
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.bot import build_application
from app.config import EnvConfig
from app.crypto import secret_hint
from app.repository import Database
from app.runtime import ServiceStatus, run_managed_services, run_services
from app.webui import _standalone_app, create_app


class FakeBot:
    non_blocking = False

    def __init__(self, calls: list[str], *, ready: asyncio.Event) -> None:
        self.calls, self.ready = calls, ready

    async def initialize(self) -> None:
        self.calls.append("bot.initialize")

    async def get_me(self) -> None:
        pass

    async def set_my_commands(self, commands: object) -> None:
        self.calls.append("bot.commands")

    async def shutdown(self) -> None:
        self.calls.append("bot.shutdown")

    async def get_updates(self, offset=None, limit=None, timeout=0, allowed_updates=None, **kw) -> list[object]:
        self.calls.append("bot.poll")
        self.ready.set()
        if self.non_blocking:
            await asyncio.sleep(0)
            raise RuntimeError("test poller interrupted")
        await asyncio.Event().wait()
        return []

    async def delete_webhook(self, *args, **kwargs) -> bool:
        return True


class FakeUpdater:
    def __init__(self, bot: FakeBot, calls: list[str]) -> None:
        self.bot, self.calls = bot, calls
        self.running = False

    def __getattr__(self, name: str) -> object:
        return getattr(self.bot, name)

    async def initialize(self) -> None:
        await self.bot.initialize()
        self.calls.append("updater.initialize")

    async def start_polling(self, **kwargs: object) -> None:
        self.running = True
        self.calls.append("poll.start")
        if self.bot.non_blocking:
            self.running = False
            raise RuntimeError("test poller interrupted")
        self._poll_task = asyncio.create_task(self.bot.get_updates())

    async def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        self._poll_task.cancel()
        await asyncio.gather(self._poll_task, return_exceptions=True)
        self.calls.append("poll.stop")

    async def shutdown(self) -> None:
        await self.bot.shutdown()
        self.calls.append("updater.shutdown")


class DummyApplication:
    def __init__(self, bot: FakeBot, updater: FakeUpdater) -> None:
        self.bot, self.updater = bot, updater
        self.running = self._initialized = False
        self.post_init = self.post_shutdown = None

    async def initialize(self) -> None:
        await self.updater.initialize()
        self._initialized = True

    async def start(self) -> None:
        self.running = True

    async def stop(self) -> None:
        assert self.running
        self.running = False
        self.bot.calls.append("app.stop")

    async def shutdown(self) -> None:
        await self.updater.shutdown()
        self._initialized = False

    def create_task(self, coro):
        return asyncio.create_task(coro)


class UnifiedRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Database(Path(self.temp.name) / "runtime.db")
        self.web_app = FastAPI()
        self.web_app.state.service_status = ServiceStatus()
        self.web_app.state.repo = self.repo
        self.port = self._free_port()
        self.calls: list[str] = []

        @self.web_app.get("/health")
        async def health():
            if not self.web_app.state.service_status.ready:
                return JSONResponse({"status": "starting"}, status_code=503)
            return {"status": "ok"}

        self.polling = asyncio.Event()
        self.bot = FakeBot(self.calls, ready=self.polling)
        self.updater = FakeUpdater(self.bot, self.calls)
        self.application = DummyApplication(self.bot, self.updater)

    @staticmethod
    def _free_port() -> int:
        with closing(socket.socket()) as listener:
            listener.bind(("127.0.0.1", 0))
            return listener.getsockname()[1]

    async def test_both_services_ready_then_shared_repo_and_ordered_shutdown(self) -> None:
        task = asyncio.create_task(run_services(self.application, self.web_app, host="127.0.0.1", port=self.port))
        try:
            await asyncio.wait_for(self.polling.wait(), 5)
            await asyncio.sleep(0)
            status = self.web_app.state.service_status
            self.assertTrue(status.ready)
            response = await asyncio.to_thread(
                lambda: TestClient(self.web_app, base_url="http://testserver").get("/health")
            )
            self.assertEqual(response.json(), {"status": "ok"})
            repo = self.web_app.state.repo
            self.assertIsInstance(repo, Database)
            repo.update_settings({"threshold": 0.82}, "operator")
            self.assertEqual(self.repo.get_settings()["threshold"], 0.82)
            self.assertIn("poll.start", self.calls)
            self.assertNotIn("poll.stop", self.calls)
        finally:
            task.cancel()
            await asyncio.wait_for(task, 5)
        self.assertTrue(status.stopped)
        self.assertFalse(status.ready)
        self.assertLess(self.calls.index("poll.stop"), self.calls.index("app.stop"))
        self.assertLess(self.calls.index("app.stop"), self.calls.index("bot.shutdown"))
        self.assertLess(self.calls.index("bot.shutdown"), self.calls.index("updater.shutdown"))

    async def test_bot_startup_failure_propagates_and_stops_webui(self) -> None:
        async def refuse(**kwargs): raise RuntimeError("poll failed")
        with mock.patch.object(self.updater, "start_polling", refuse):
            with self.assertRaisesRegex(RuntimeError, "poll failed"):
                await asyncio.wait_for(
                    run_services(self.application, self.web_app, host="127.0.0.1", port=self.port), 5
                )
        self.assertTrue(self.web_app.state.service_status.stopped)
        self.assertIn("app.stop", self.calls)
        self.assertIn("bot.shutdown", self.calls)
        self.assertNotIn("poll.stop", self.calls)

    async def test_partial_initialization_failure_still_shuts_down_bot(self) -> None:
        class PartialApplication(DummyApplication):
            async def initialize(self) -> None:
                await self.updater.initialize()
                raise RuntimeError("partial initialize")

        application = PartialApplication(self.bot, self.updater)
        self.assertFalse(application._initialized)
        with self.assertRaisesRegex(RuntimeError, "partial initialize"):
            await asyncio.wait_for(
                run_services(application, self.web_app, host="127.0.0.1", port=self.port), 5
            )
        self.assertIn("bot.shutdown", self.calls)
        self.assertNotIn("app.stop", self.calls)
        self.assertTrue(self.web_app.state.service_status.stopped)

    async def test_webui_bind_failure_stops_polling(self) -> None:
        with closing(socket.socket()) as occupied:
            occupied.bind(("127.0.0.1", self.port))
            occupied.listen(1)
            with self.assertRaisesRegex(RuntimeError, "WebUI failed to start"):
                await asyncio.wait_for(
                    run_services(self.application, self.web_app, host="127.0.0.1", port=self.port), 5
                )
        self.assertTrue(self.web_app.state.service_status.stopped)
        self.assertFalse(self.updater.running)
        self.assertFalse(self.application.running)

    async def test_webui_exit_stops_polling_and_cleans_application(self) -> None:
        async def failed_web_app(*args, **kwargs):
            await asyncio.wait_for(self.polling.wait(), 5)
            raise RuntimeError("WebUI ended")

        with mock.patch("app.runtime._serve", failed_web_app):
            with self.assertRaisesRegex(RuntimeError, "WebUI ended"):
                await asyncio.wait_for(
                    run_services(self.application, self.web_app, host="127.0.0.1", port=self.port), 5
                )
        self.assertIn("poll.stop", self.calls)
        self.assertIn("bot.shutdown", self.calls)
        self.assertIn("updater.shutdown", self.calls)
        self.assertFalse(self.application.running)
        self.assertFalse(self.application._initialized)

    async def test_sigterm_stops_service_and_restores_handlers(self) -> None:
        originals = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        with mock.patch("app.runtime.signal.signal", wraps=signal.signal) as patched:
            task = asyncio.create_task(run_services(
                self.application, self.web_app, host="127.0.0.1", port=self.port
            ))
            await asyncio.wait_for(self.polling.wait(), 5)
            await asyncio.sleep(0)
            self.assertTrue(self.web_app.state.service_status.ready)
            # Simulate SIGTERM without sending a real signal to the test runner.
            patched.call_args_list[-1].args[1](signal.SIGTERM, None)
            await asyncio.wait_for(task, 5)
            self.assertEqual(patched.call_count, 4)
            for sig in (signal.SIGINT, signal.SIGTERM):
                self.assertEqual(signal.getsignal(sig), originals[sig])
        self.assertFalse(self.web_app.state.service_status.ready)
        self.assertTrue(self.web_app.state.service_status.stopped)
        self.assertIn("poll.stop", self.calls)
        self.assertIn("app.stop", self.calls)
        self.assertIn("bot.shutdown", self.calls)

    async def test_webui_health_is_not_ok_before_telegram_ready(self) -> None:
        from dataclasses import replace

        env = replace(
                EnvConfig.from_env(dotenv=False),
                bot_token="123456:Aa",
                webui_password="test-admin-password",
                webui_secret_key="test-secret-at-least-sixteen-characters",
                database_path=str(Path(self.temp.name) / "app.db"),
        )
        web_app = create_app(env)
        application = build_application(env)
        self.assertEqual(application.bot._request[0].read_timeout, 10)
        self.assertEqual(application.bot._request[1].read_timeout, 5)
        with TestClient(web_app, raise_server_exceptions=False) as client:
            self.assertEqual(client.get("/health").status_code, 503)
            web_app.state.service_status.ready = True
            self.assertEqual(client.get("/health").json(), {"status": "ok", "service": "adguard"})
            web_app.state.service_status.stopped = True
            self.assertEqual(client.get("/health").status_code, 503)
        standalone = _standalone_app(env)
        with TestClient(standalone, raise_server_exceptions=False) as client:
            self.assertEqual(client.get("/health").json(), {"status": "ok", "service": "adguard"})

    async def test_real_ptb_polling_and_transport_shutdown(self) -> None:
        import httpx

        from tests.test_core import build_env

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/getMe"):
                return httpx.Response(200, json={"ok": True, "result": {
                    "id": 1, "is_bot": True, "first_name": "Test", "username": "test_bot",
                }})
            if request.url.path.endswith("/getUpdates"):
                await asyncio.sleep(0.02)
                return httpx.Response(200, json={"ok": True, "result": []})
            if request.url.path.endswith("/deleteWebhook"):
                return httpx.Response(200, json={"ok": True, "result": True})
            return httpx.Response(400, json={"ok": False, "error_code": 400,
                "description": "Bad Request: test stub: only polling endpoints are allowed"})

        env = build_env(BOT_TOKEN="123456:Aa", DATABASE_PATH=str(Path(self.temp.name) / "bot.db"))
        application = build_application(env)
        original_update_request = application.bot._request[0]
        self.assertEqual(original_update_request.read_timeout, 10)
        count = 0

        async def read(response):
            nonlocal count
            count += int(response.request.url.path.endswith("/getUpdates"))
            return response

        for req in application.bot._request:
            req._client_kwargs["transport"] = httpx.MockTransport(handler)
            req._client_kwargs["event_hooks"] = {"response": [read]}
            req._client = req._build_client()
        task = asyncio.create_task(run_services(application, self.web_app, host="127.0.0.1", port=self.port))
        try:
            for _ in range(50):
                if self.web_app.state.service_status.ready:
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(self.web_app.state.service_status.ready)
            for _ in range(50):
                if count:
                    break
                await asyncio.sleep(0.05)
            self.assertGreater(count, 0)
        finally:
            task.cancel()
            await asyncio.wait_for(task, 5)
        self.assertFalse(application.running)
        self.assertFalse(application.updater.running)
        self.assertFalse(application._initialized)
        for req in application.bot._request:
            self.assertTrue(req._client.is_closed)


class ManagedBotTests(unittest.IsolatedAsyncioTestCase):
    """The WebUI-owned supervisor starts/restarts polling from saved config."""

    def setUp(self) -> None:
        from tests.test_core import build_env

        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Database(Path(self.temp.name) / "managed.db")
        self.web_app = FastAPI()
        self.web_app.state.service_status = ServiceStatus()
        self.web_app.state.env = replace(
            build_env(BOT_TOKEN=""),
            database_path=str(Path(self.temp.name) / "managed.db"),
        )
        self.port = UnifiedRuntimeTests._free_port()
        self.apps: list[dict[str, object]] = []

    def _factory(self, env: EnvConfig) -> DummyApplication:
        calls: list[str] = []
        ready = asyncio.Event()
        bot = FakeBot(calls, ready=ready)
        updater = FakeUpdater(bot, calls)
        application = DummyApplication(bot, updater)
        self.apps.append({
            "token": env.bot_token, "app": application, "updater": updater,
            "calls": calls, "ready": ready,
        })
        return application

    async def _wait(self, predicate, timeout: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                self.fail(f"timed out waiting; apps={len(self.apps)} state={self.web_app.state.service_status}")
            await asyncio.sleep(0.01)

    async def _cancel(self, task: asyncio.Task) -> None:
        task.cancel()
        await asyncio.wait_for(task, 5)

    async def test_missing_token_waits_then_save_starts_bot_and_token_change_restarts_it(self) -> None:
        status = self.web_app.state.service_status
        task = asyncio.create_task(run_managed_services(
            self.web_app, self._factory, host="127.0.0.1", port=self.port,
        ))
        try:
            await self._wait(lambda: status.bot_state == "unconfigured")
            self.assertFalse(status.ready)
            self.assertEqual(len(self.apps), 0)
            self.assertTrue(self.web_app.state.managed_bot)
            reload_event = self.web_app.state.bot_reload
            self.assertIsInstance(reload_event, asyncio.Event)

            self.web_app.state.env = replace(self.web_app.state.env, bot_token="111111:first-token")
            reload_event.set()
            await self._wait(lambda: status.bot_state == "running" and len(self.apps) == 1)
            first = self.apps[0]
            await asyncio.wait_for(first["ready"].wait(), 2)
            # start_polling is non-blocking. The supervisor must keep this
            # application alive rather than immediately rolling it back.
            await asyncio.sleep(0.05)
            self.assertTrue(status.ready)
            self.assertTrue(first["app"].running)
            self.assertTrue(first["app"]._initialized)
            self.assertTrue(first["updater"].running)
            self.assertIn("poll.start", first["calls"])

            self.web_app.state.env = replace(self.web_app.state.env, bot_token="222222:second-token")
            reload_event.set()
            await self._wait(lambda: status.bot_state == "running" and len(self.apps) == 2)
            second = self.apps[1]
            await asyncio.wait_for(second["ready"].wait(), 2)
            self.assertEqual(first["token"], "111111:first-token")
            self.assertEqual(second["token"], "222222:second-token")
            self.assertFalse(first["app"].running)
            self.assertFalse(first["app"]._initialized)
            self.assertFalse(first["updater"].running)
            self.assertIn("poll.stop", first["calls"])
            self.assertIn("bot.shutdown", first["calls"])
            self.assertTrue(status.ready)
            self.assertTrue(second["app"].running)
            self.assertTrue(second["updater"].running)
        finally:
            await self._cancel(task)
        self.assertTrue(status.stopped)
        self.assertFalse(status.ready)
        self.assertEqual(status.bot_state, "stopped")
        self.assertFalse(self.apps[-1]["app"].running)
        self.assertFalse(self.apps[-1]["app"]._initialized)
        self.assertIsNone(self.web_app.state.notify_bot)

    async def test_startup_error_is_visible_retries_and_save_wakes_it_immediately(self) -> None:
        status = self.web_app.state.service_status
        self.web_app.state.env = replace(self.web_app.state.env, bot_token="333333:bad-token")
        factory = self._factory

        def flaky_factory(env: EnvConfig) -> DummyApplication:
            application = factory(env)
            if len(self.apps) == 1:
                async def refuse(**kwargs: object) -> None:
                    self.apps[0]["calls"].append("poll.refused")
                    raise RuntimeError("Unauthorized: invalid token 333333:bad-token")
                application.updater.start_polling = refuse
            return application

        with mock.patch("app.runtime._BOT_RETRY_SECONDS", 0.2):
            task = asyncio.create_task(run_managed_services(
                self.web_app, flaky_factory, host="127.0.0.1", port=self.port,
            ))
            try:
                await self._wait(lambda: status.bot_state == "error")
                self.assertFalse(status.ready)
                self.assertIn("Unauthorized: invalid token", status.bot_error)
                self.assertIn(secret_hint("333333:bad-token"), status.bot_error)
                self.assertNotIn("333333:bad-token", status.bot_error)
                self.assertIn("bot.shutdown", self.apps[0]["calls"])
                self.assertIsNone(self.web_app.state.notify_bot)

                # The periodic retry tries again without killing the WebUI task.
                await self._wait(lambda: len(self.apps) >= 2 and status.bot_state == "running")
                second = self.apps[1]
                await asyncio.wait_for(second["ready"].wait(), 2)
                self.assertEqual(second["token"], "333333:bad-token")
                self.assertEqual(status.bot_error, "")

                # A corrected token saved in the WebUI wakes the supervisor now.
                self.web_app.state.env = replace(self.web_app.state.env, bot_token="444444:fixed-token")
                self.web_app.state.bot_reload.set()
                await self._wait(lambda: len(self.apps) >= 3 and status.bot_state == "running")
                third = self.apps[2]
                await asyncio.wait_for(third["ready"].wait(), 2)
                self.assertEqual(third["token"], "444444:fixed-token")
                self.assertFalse(second["app"].running)
                self.assertTrue(third["app"].running)
            finally:
                await self._cancel(task)
        self.assertTrue(status.stopped)
