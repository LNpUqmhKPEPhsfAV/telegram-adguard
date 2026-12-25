from __future__ import annotations

import asyncio
import logging
from .ai import AIJudge
from .bot import Runtime, build_application
from .config import EnvConfig
from .repository import Database
from .runtime import run_managed_services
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
    # WebUI 凭据仍来自环境变量。Telegram 与模型密钥可先留空/用示例占位符，
    # WebUI 启动后由 /connections 写入 SQLite，并立即唤醒 Telegram 主管。
    env.validate_for_web()
    repo = Database(env.database_path, defaults=env.defaults)
    from .webui import create_app

    web_app = create_app(env, repo=repo)
    effective_env = web_app.state.env
    runtime = Runtime(
        env=effective_env, repo=repo, ai=AIJudge(effective_env, repo),
        tz=load_tz(effective_env.timezone),
    )
    web_app.state.runtime = runtime
    try:
        removed = repo.cleanup_expired()
        logger.info("startup cleanup: %s", removed)
    except Exception:
        logger.exception("startup cleanup failed")
    def application_factory(current_env: EnvConfig):
        runtime.env = current_env
        runtime.ai.env = current_env
        return build_application(current_env, runtime)

    host = effective_env.webui_host or "0.0.0.0"
    logger.info("starting AdGuard WebUI; Telegram supervisor uses model=%s", effective_env.ai_model)
    asyncio.run(run_managed_services(
        web_app, application_factory,
        host=host, port=effective_env.webui_port, log_level=effective_env.log_level,
    ))


if __name__ == "__main__":
    main()
