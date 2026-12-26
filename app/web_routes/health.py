"""health。"""
from __future__ import annotations

from fastapi.responses import JSONResponse


def register_health_routes(app, deps):
    env = deps.env

    @app.get("/health")
    async def health():
        if getattr(app.state, "managed_bot", False):
            current = app.state.service_status
            if current.stopped:
                return JSONResponse({"status": "stopped"}, status_code=503)
            # WebUI is alive even when the Bot is unconfigured, retrying or down.
            return JSONResponse(
                {"status": "ok", "service": "adguard", "bot": current.bot_state or "starting"}
            )
        if env.bot_token and (app.state.service_status.stopped or not app.state.service_status.ready):
            status = "stopped" if app.state.service_status.stopped else "starting"
            return JSONResponse({"status": status}, status_code=503)
        return JSONResponse({"status": "ok", "service": "adguard"})
