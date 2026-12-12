"""Administrative API served on a separate origin and protected at the server."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.resources import configure_app, db_session, lifecycle
from apps.api.security import AccessVerifier, AdminPrincipal, require_admin
from packages.core.config import Settings, get_settings
from packages.core.operations.service import StateConflict, get_sales_state, set_sales_paused


class SalesStateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    paused: bool
    reason: str
    revision: int
    updated_at: datetime


class SalesStateChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    paused: bool
    reason: str = Field(min_length=1, max_length=500)
    expected_revision: int = Field(ge=0)


def create_admin_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(
        title="Antarctic Admin API", version="0.1.0", docs_url=None,
        redoc_url=None, openapi_url=None, lifespan=lifecycle(settings),
    )
    app.state.access_verifier = AccessVerifier(settings)
    configure_app(app, settings, admin=True)
    router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])

    @router.get("/status", response_model=SalesStateResponse)
    async def status(session: AsyncSession = Depends(db_session)):
        return await get_sales_state(session)

    @router.put("/sales-state", response_model=SalesStateResponse)
    async def change_sales_state(
        change: SalesStateChange,
        principal: Annotated[AdminPrincipal, Depends(require_admin)],
        session: AsyncSession = Depends(db_session),
    ):
        try:
            state = await set_sales_paused(
                session, paused=change.paused, actor=f"access:{principal.email}",
                reason=change.reason, expected_revision=change.expected_revision,
            )
            await session.commit()
            return state
        except StateConflict:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Sales state changed; reload and try again") from None

    app.include_router(router)
    return app
