"""Persisted sales pause shared by API, bots, and future order services."""

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models import AuditLog, RuntimeState, utcnow


class StateConflict(RuntimeError):
    pass


class SalesPaused(RuntimeError):
    pass


async def get_sales_state(session: AsyncSession) -> RuntimeState:
    state = await session.get(RuntimeState, 1, populate_existing=True)
    if state is None:
        raise RuntimeError("Runtime state is missing; run migrations")
    return state


async def set_sales_paused(
    session: AsyncSession,
    paused: bool,
    actor: str,
    reason: str,
    expected_revision: int | None = None,
) -> RuntimeState:
    if not actor.strip() or len(actor) > 255:
        raise ValueError("An administrative actor is required")
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise ValueError("Reason must contain 1 to 500 characters")
    state = await get_sales_state(session)
    revision = state.revision
    if expected_revision is not None and revision != expected_revision:
        raise StateConflict("Sales state changed; reload before applying")
    if state.paused == paused:
        return state
    result = await session.execute(
        update(RuntimeState)
        .where(RuntimeState.id == 1, RuntimeState.revision == revision)
        .values(paused=paused, reason=reason, revision=revision + 1, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        raise StateConflict("Sales state changed; reload before applying")
    session.add(AuditLog(
        actor=actor, action="sales.paused" if paused else "sales.resumed",
        details={"paused": paused, "reason": reason, "revision": revision + 1},
    ))
    await session.flush()
    return await get_sales_state(session)


async def ensure_sales_open(session: AsyncSession) -> None:
    if (await get_sales_state(session)).paused:
        raise SalesPaused("Sales are paused")
