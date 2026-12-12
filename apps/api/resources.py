"""HTTP lifecycle and dependencies shared by the two isolated applications."""

import asyncio
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import from_url
from starlette.middleware.trustedhost import TrustedHostMiddleware

from packages.core.config import Settings
from packages.core.database import Database


def lifecycle(settings: Settings):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.database = Database(settings)
        app.state.redis = from_url(
            settings.redis_url, socket_connect_timeout=3, socket_timeout=3, decode_responses=True
        )
        try:
            yield
        finally:
            await app.state.redis.aclose()
            await app.state.database.close()
    return lifespan


def configure_app(app: FastAPI, settings: Settings, *, admin: bool) -> None:
    if settings.app_env == "production":
        origin = settings.admin_site_url if admin else settings.public_site_url
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(origin or "").hostname])

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/health/live", include_in_schema=False)
    async def liveness():
        return {"status": "alive"}

    @app.get("/health/ready", include_in_schema=False)
    async def readiness(request: Request):
        async def check_schema():
            await request.app.state.database.check_schema()

        async def check_redis():
            if not await request.app.state.redis.ping():
                raise RuntimeError("Redis unavailable")

        try:
            async with asyncio.timeout(5):
                checks = await asyncio.gather(check_schema(), check_redis(), return_exceptions=True)
                healthy = not any(isinstance(result, BaseException) for result in checks)
        except TimeoutError:
            healthy = False
        # Intentionally no exception strings, URLs, or configuration values.
        return JSONResponse(
            {"status": "ready" if healthy else "not_ready"},
            status_code=200 if healthy else 503,
        )


async def db_session(request: Request):
    async with request.app.state.database.sessions() as session:
        yield session
