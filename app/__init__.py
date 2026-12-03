from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from app.api import router
from app.boss.db import init_schema
from app.boss.services.scheduler import BossScheduler
from app.chat_log import init_chat_log_schema
from app.config import settings
from app.dependencies import boss_repo
from app.services.health_monitor import HealthMonitor
from app.services.watchers import FeatureWatcher
from app.services.iris_service import IrisClient, run_outbox_sender, seed_room_map_from_env


# Paths that may be reached from the internet through the Cloudflare tunnel.
# Everything else (/chat, /iris, /bot/outbox, /debug ...) is for the local bridge only.
PUBLIC_PATH_PREFIXES = ("/s/", "/maple/key/", "/site/")
PUBLIC_EXACT_PATHS = ("/", "/commands", "/notices", "/privacy",  # website (app/services/site.py)
                      "/robots.txt", "/sitemap.xml")
# Cloudflare sets these on every proxied request; a client cannot remove them.
_TUNNEL_HEADERS = ("cf-ray", "cf-connecting-ip")


def is_tunnel_request_allowed(path: str, headers) -> bool:
    if not any(h in headers for h in _TUNNEL_HEADERS):
        return True  # local call (Iris, health checks)
    return path in PUBLIC_EXACT_PATHS or path.startswith(PUBLIC_PATH_PREFIXES)


def create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def public_path_guard(request: Request, call_next):
        # Second lock behind the tunnel's own ingress rules: even if the tunnel
        # forwarded everything, internet traffic only reaches the public pages.
        if not is_tunnel_request_allowed(request.url.path, request.headers):
            return PlainTextResponse("Not found", status_code=404)
        return await call_next(request)

    scheduler = BossScheduler(boss_repo)
    health_monitor = HealthMonitor(boss_repo)
    watcher = FeatureWatcher()

    @app.on_event("startup")
    async def on_startup():
        init_schema()
        init_chat_log_schema()
        seed_room_map_from_env()
        from app.services.room_access import load_approved_rooms

        load_approved_rooms()
        import asyncio

        app.state.scheduler_task = asyncio.create_task(scheduler.run_forever())
        if settings.enable_iris_sender:
            app.state.iris_sender_task = asyncio.create_task(
                run_outbox_sender(boss_repo, IrisClient())
            )
        if settings.enable_health_monitor:
            app.state.health_task = asyncio.create_task(health_monitor.run_forever())
        if settings.enable_feature_watcher:
            app.state.watcher_task = asyncio.create_task(watcher.run_forever())

    @app.on_event("shutdown")
    async def on_shutdown():
        scheduler.stop()
        health_monitor.stop()
        watcher.stop()
        for attr in ("scheduler_task", "iris_sender_task", "health_task", "watcher_task"):
            task = getattr(app.state, attr, None)
            if task:
                task.cancel()

    return app
