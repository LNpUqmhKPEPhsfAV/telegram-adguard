from __future__ import annotations

import asyncio
import logging
from .ai import AIJudge
from .bot import Runtime, build_application
from .config import EnvConfig
from .repository import Database
from .runtime import run_services
from .utils import load_tz

logger = logging.getLogger(__name__)


def main() -> None:
    env = EnvConfig.from_env()
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        level=getattr(logging, env.log_level, logging.INFO),
    )
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # 单容器必须有 Telegram 和 WebUI 两项配置，不进入仅 Bot 回退。
    env.validate_for_bot()
    env.validate_for_web()
    repo = Database(env.database_path, defaults=env.defaults)
    runtime = Runtime(env=env, repo=repo, ai=AIJudge(env, repo), tz=load_tz(env.timezone))
    try:
        removed = repo.cleanup_expired()
        logger.info("startup cleanup: %s", removed)
    except Exception:
        logger.exception("startup cleanup failed")
    application = build_application(env, runtime)
    from .webui import create_app

    web_app = create_app(env, repo=runtime.repo)
    web_app.state.notify_bot = application.bot
    host = env.webui_host or "0.0.0.0"
    logger.info("starting AdGuard Telegram + WebUI (model=%s)", env.ai_model)
    asyncio.run(run_services(application, web_app, host=host, port=env.webui_port, log_level=env.log_level))


if __name__ == "__main__":
    main()
