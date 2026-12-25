from __future__ import annotations

import asyncio
import logging
import signal
import threading
from dataclasses import dataclass
from typing import Any, Callable

import uvicorn
from telegram import Update

from .crypto import secret_hint

logger = logging.getLogger(__name__)
_BOT_RETRY_SECONDS = 10.0


@dataclass
class ServiceStatus:
    """Readiness changes only while the single process owns both services."""

    ready: bool = False
    stopped: bool = False
    bot_state: str = ""
    bot_error: str = ""


async def _serve(
    web_app: Any,
    *,
    host: str,
    port: int,
    log_level: str,
    server_ref: dict[str, Any] | None = None,
) -> None:
    # Let the parent own the signals: Uvicorn's capture_signals() raises the
    # captured signal again after shutdown, which would start a second shutdown.
    server = uvicorn.Server(
        uvicorn.Config(
            web_app,
            host=host,
            port=port,
            log_level=log_level.lower(),
            lifespan="on",
            workers=1,
            timeout_graceful_shutdown=10,
        )
    )
    if server_ref is not None:
        server_ref["server"] = server
    try:
        await server._serve()
    except SystemExit as exc:
        # Uvicorn calls sys.exit on startup errors. Re-raise as a normal
        # exception so the other task can be cleaned up before the process exits.
        raise RuntimeError("WebUI failed to start") from exc


def _polling_config(application: Any) -> dict[str, Any]:
    """Use the public async polling entry, with run_polling's filter/error handling."""
    try:
        allowed = [item.value for item in Update.ALL_TYPES]

        def on_error(error: Exception) -> None:
            application.create_task(application.process_error(error=error, update=None))

        return {"allowed_updates": allowed, "error_callback": on_error}
    except Exception as exc:
        raise RuntimeError("Unsupported PTB request interface") from exc


async def _rollback(application: Any) -> None:
    """Continue rolling back a partly initialized PTB even if cancellation was delivered."""
    current = asyncio.current_task()
    if current:
        current.uncancel()
    try:
        try:
            if application.updater and application.updater.running:
                await application.updater.stop()
            if application.running:
                await application.stop()
                if getattr(application, "post_stop", None):
                    await application.post_stop(application)
        finally:
            if application._initialized:
                await application.shutdown()
                if getattr(application, "post_shutdown", None):
                    await application.post_shutdown(application)
            elif application.bot is not None:
                # Bot.initialize opens both HTTP request pools before
                # Application.initialize marks the application initialized.
                # Its shutdown would return early in that partial state, so
                # close the pools directly on the bot.
                await application.bot.shutdown()
    except Exception:
        logger.exception("Telegram cleanup failed")


async def run_services(
    application: Any,
    web_app: Any,
    *,
    host: str,
    port: int,
    log_level: str = "INFO",
) -> None:
    """Run FastAPI and PTB in this loop. Either service ending stops the other.

    Startup failures propagate after rollback. SIGINT/SIGTERM drain work in
    order, including the cleanup registered by the bot's post_shutdown hook.
    """
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    status = web_app.state.service_status
    if not isinstance(status, ServiceStatus):
        # An isolated WebUI-only app still has to manage its own readiness.
        status = web_app.state.service_status = ServiceStatus()
    status.ready, status.stopped = False, False
    startup_failed = False
    server_ref: dict[str, Any] = {}
    serve = startup = stop_task = None
    try:
        serve = asyncio.create_task(
            _serve(
                web_app, host=host, port=port, log_level=log_level, server_ref=server_ref
            ),
            name="webui",
        )
        stop_task = asyncio.create_task(stop.wait(), name="stop")

        async def start_telegram() -> None:
            try:
                async with asyncio.timeout(30):
                    await application.initialize()
                    if application.post_init:
                        await application.post_init(application)
                    await application.start()
                    await application.updater.start_polling(**_polling_config(application))
                if status.stopped:
                    return
                status.ready = True
                logger.info("Telegram polling and WebUI ready on %s:%s", host, port)
            except asyncio.CancelledError:
                raise
            except Exception:
                nonlocal startup_failed
                startup_failed = True
                logger.exception("Telegram startup failed")
                stop.set()
                raise

        startup = asyncio.create_task(start_telegram(), name="telegram-start")
        while not stop.is_set():
            watched = (serve, stop_task) if startup.done() else (serve, startup, stop_task)
            done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
            if startup in done:
                # Startup returning normally means polling is running in the
                # background. A failed startup raises here.
                startup.result()
            if serve in done:
                serve.result()
                stop.set()
        if stop.is_set() and not startup_failed and not startup.done():
            # Let a polling request that was already starting finish registering
            # its cleanup, so shutdown stops the proper request task and pool.
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
        if startup.done() and not startup.cancelled() and startup.exception() is not None:
            startup.result()
    except asyncio.CancelledError:
        pass
    finally:
        status.ready = False
        status.stopped = True
        if stop_task is not None:
            stop_task.cancel()
        try:
            # Application.initialize may raise after Bot initialized but before
            # Application._initialized becomes true. PTB's shutdown can release
            # the request pools in that partial state, if the pool exists.
            if startup_failed or application._initialized:
                await _rollback(application)
        finally:
            if serve is not None and not serve.done():
                server = server_ref.get("server")
                if server is not None:
                    # Ask Uvicorn to close its listener, drain requests, and run
                    # lifespan shutdown. Cancelling it directly aborts lifespan.
                    server.should_exit = True
                    try:
                        await asyncio.wait_for(serve, 15)
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.exception("WebUI cleanup failed")
                else:
                    serve.cancel()
            pending = [t for t in (startup, stop_task) if t is not None]
            if serve is not None:
                pending.append(serve)
            if pending:
                for task in pending:
                    if not task.done():
                        task.cancel()
                # Deliver cancellation, then let Uvicorn close its listener and
                # lifespan, including when Application.start has partly started.
                await asyncio.gather(*pending, return_exceptions=True)
            for sig, handler in previous.items():
                signal.signal(sig, handler)


async def _wait_for_reload(reload: asyncio.Event, timeout: float | None) -> bool:
    """Wait for the WebUI to request a bot restart; True means reload, False timeout."""
    try:
        await asyncio.wait_for(reload.wait(), timeout)
    except TimeoutError:
        return False
    reload.clear()
    return True


async def _supervise_bot(
    web_app: Any,
    application_factory: Callable[[Any], Any],
    reload: asyncio.Event,
    status: ServiceStatus,
) -> None:
    """Build and run Telegram from the current WebUI/env config; rebuild on reload."""
    while True:
        env = web_app.state.env
        if not env.bot_configured:
            status.ready = False
            status.bot_state = "unconfigured"
            status.bot_error = ""
            await reload.wait()
            reload.clear()
            continue
        status.ready = False
        status.bot_state = "starting"
        status.bot_error = ""
        application = None
        failed = False
        try:
            try:
                application = application_factory(env)
                web_app.state.notify_bot = application.bot
                async with asyncio.timeout(30):
                    await application.initialize()
                    if application.post_init:
                        await application.post_init(application)
                    await application.start()
                    await application.updater.start_polling(**_polling_config(application))
                status.ready = True
                status.bot_state = "running"
                logger.info("Telegram polling ready (managed by WebUI)")
                # start_polling() is non-blocking in PTB. Keep the application
                # alive here until the WebUI asks for a restart or we are shut
                # down; otherwise the finally block below would immediately
                # roll back a perfectly healthy bot.
                await reload.wait()
                reload.clear()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed = True
                status.bot_state = "error"
                error = str(exc) or type(exc).__name__
                # PTB's InvalidToken message includes the submitted token. Mask
                # it before saving the status so rotating the token cannot make
                # an older error reveal the previous credential in the WebUI.
                if env.bot_token:
                    error = error.replace(env.bot_token, secret_hint(env.bot_token))
                status.bot_error = error[:500]
                logger.exception("Telegram startup failed; waiting for a settings change or retry")
        finally:
            status.ready = False
            if application is not None:
                await _rollback(application)
            web_app.state.notify_bot = None
        if failed:
            # A bad token / network outage is visible on /connections and /health.
            # Retry periodically, and immediately after the operator saves again.
            await _wait_for_reload(reload, _BOT_RETRY_SECONDS)


async def run_managed_services(
    web_app: Any,
    application_factory: Callable[[Any], Any],
    *,
    host: str,
    port: int,
    log_level: str = "INFO",
) -> None:
    """Run WebUI first, then supervise Telegram using the DB-overlaid config.

    The WebUI stays available when BOT_TOKEN is missing or invalid. Saving a new
    connection config sets ``app.state.bot_reload``; the old bot is rolled back
    and the new one starts without restarting the container.
    """
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    status = web_app.state.service_status
    if not isinstance(status, ServiceStatus):
        status = web_app.state.service_status = ServiceStatus()
    status.ready, status.stopped = False, False
    status.bot_state, status.bot_error = "starting", ""
    web_app.state.managed_bot = True
    reload = asyncio.Event()
    web_app.state.bot_reload = reload
    server_ref: dict[str, Any] = {}
    serve = supervisor = stop_task = None
    try:
        serve = asyncio.create_task(
            _serve(web_app, host=host, port=port, log_level=log_level, server_ref=server_ref),
            name="webui",
        )
        stop_task = asyncio.create_task(stop.wait(), name="stop")
        supervisor = asyncio.create_task(
            _supervise_bot(web_app, application_factory, reload, status),
            name="telegram-supervisor",
        )
        while not stop.is_set():
            done, _ = await asyncio.wait(
                (serve, stop_task, supervisor), return_when=asyncio.FIRST_COMPLETED
            )
            if supervisor in done:
                supervisor.result()
                stop.set()
            if serve in done:
                serve.result()
                stop.set()
        if supervisor.done() and not supervisor.cancelled() and supervisor.exception() is not None:
            supervisor.result()
    except asyncio.CancelledError:
        pass
    finally:
        status.ready = False
        if stop_task is not None:
            stop_task.cancel()
        if supervisor is not None and not supervisor.done():
            supervisor.cancel()
        if supervisor is not None:
            await asyncio.gather(supervisor, return_exceptions=True)
        try:
            if serve is not None and not serve.done():
                server = server_ref.get("server")
                if server is not None:
                    server.should_exit = True
                    try:
                        await asyncio.wait_for(serve, 15)
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.exception("WebUI cleanup failed")
                else:
                    serve.cancel()
            pending = [t for t in (serve, stop_task) if t is not None and not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            status.stopped = True
            status.bot_state = "stopped"
            for sig, handler in previous.items():
                signal.signal(sig, handler)
