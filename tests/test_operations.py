import pytest
from sqlalchemy import select

from packages.core.config import Settings
from packages.core.database import Database
from packages.core.models import AuditLog, Base, RuntimeState
from packages.core.operations.service import (
    SalesPaused,
    StateConflict,
    ensure_sales_open,
    get_sales_state,
    set_sales_paused,
)


@pytest.fixture
async def database(tmp_path):
    settings = Settings(_env_file=None, app_env="test", database_url=f"sqlite+aiosqlite:///{(tmp_path / 'state.db').as_posix()}")
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with database.sessions() as session:
        session.add(RuntimeState(id=1))
        await session.commit()
    yield database
    await database.close()


async def test_pause_is_persistent_audited_and_repeat_safe(database):
    async with database.sessions() as session:
        with pytest.raises(SalesPaused):
            await ensure_sales_open(session)
        state = await set_sales_paused(session, False, "telegram:123", "Начало работы", expected_revision=0)
        assert state.revision == 1
        await session.commit()
    async with database.sessions() as session:
        await ensure_sales_open(session)
        repeated = await set_sales_paused(session, False, "telegram:123", "Повтор", expected_revision=1)
        assert repeated.revision == 1
        await session.commit()
        audit = (await session.execute(select(AuditLog))).scalars().all()
        assert len(audit) == 1
        assert audit[0].actor == "telegram:123"
        assert audit[0].details["paused"] is False


async def test_stale_action_cannot_override_newer_admin_decision(database):
    async with database.sessions() as session:
        await set_sales_paused(session, False, "access:owner@example.org", "Открыть", expected_revision=0)
        await session.commit()
    async with database.sessions() as session:
        with pytest.raises(StateConflict):
            await set_sales_paused(session, True, "telegram:123", "Устаревшая кнопка", expected_revision=0)
        await session.rollback()
        assert (await get_sales_state(session)).paused is False


async def test_uncommitted_change_rolls_back_with_audit(database):
    async with database.sessions() as session:
        await set_sales_paused(session, False, "telegram:123", "Не подтверждено")
        await session.rollback()
    async with database.sessions() as session:
        assert (await get_sales_state(session)).paused is True
        assert (await session.execute(select(AuditLog))).scalars().all() == []
