"""Customer API. Administrative routes are never registered here."""

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.customer_auth import configure_customer_auth
from apps.api.resources import configure_app, db_session, lifecycle
from apps.site.routes import configure_site
from packages.core.config import Settings, get_settings
from packages.core.operations.service import get_sales_state


def create_public_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(
        title="Antarctic Public API", version="0.1.0",
        docs_url="/docs" if settings.app_env != "production" else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.app_env != "production" else None,
        lifespan=lifecycle(settings),
    )
    configure_app(app, settings, admin=False)
    configure_customer_auth(app, settings)
    configure_site(app)

    @app.get("/api/v1/status")
    async def status(session: AsyncSession = Depends(db_session)):
        try:
            state = await get_sales_state(session)
        except Exception:
            raise HTTPException(status_code=503, detail="Service is not ready") from None
        return {"sales_paused": state.paused}

    return app
