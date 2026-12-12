"""Small functional shell served by the same Python process as the public API."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

STATIC = Path(__file__).parent / "static"


def configure_site(app: FastAPI) -> None:
    app.mount("/assets", StaticFiles(directory=STATIC), name="site-assets")

    @app.get("/", include_in_schema=False)
    @app.get("/login", include_in_schema=False)
    @app.get("/account", include_in_schema=False)
    async def site_shell():
        return FileResponse(STATIC / "index.html", media_type="text/html")

    @app.middleware("http")
    async def browser_policy(request, call_next):
        response = await call_next(request)
        if request.url.path in {"/", "/login", "/account"} or request.url.path.startswith("/assets/"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            )
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        return response
