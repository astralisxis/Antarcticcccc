import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from packages.core.auth.maintenance import AUTH_CLEANUP_BATCH_SIZE, cleanup_auth_records
from packages.core.config import Settings
from packages.core.database import Database
from packages.core.models import (
    AuthIdentity,
    Base,
    CustomerSession,
    LedgerEntry,
    TelegramLoginChallenge,
    User,
    Wallet,
)
from packages.core.operations import worker

NOW = datetime(2026, 12, 12, 18, tzinfo=timezone.utc)


@pytest.fixture
async def sessions(tmp_path):
    database = Database(Settings(
        _env_file=None, app_env="test",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'maintenance.db').as_posix()}",
    ))
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield database.sessions
    await database.close()


def challenge(identifier, expires_at, **kwargs):
    return TelegramLoginChallenge(
        id=identifier, token_hash=f"token-{identifier}", code_hash=f"code-{identifier}",
        browser_hash="test-browser-hash", expires_at=expires_at, **kwargs,
    )


def customer_session(identifier, expires_at, revoked_at=None):
    return CustomerSession(
        id=identifier, user_id="user", token_hash=f"token-{identifier}",
        expires_at=expires_at, revoked_at=revoked_at,
    )


async def test_cleanup_retains_recent_credentials_and_all_account_and_financial_data(sessions):
    async with sessions() as session, session.begin():
        session.add(User(id="user"))
        await session.flush()
        session.add_all([
            AuthIdentity(user_id="user", provider="google", subject="stable-subject"),
            Wallet(user_id="user", balance_kopecks=12345, reserved_kopecks=67),
            LedgerEntry(user_id="user", amount_kopecks=12345, kind="test", operation_key="test"),
            challenge("old-pending", NOW - timedelta(days=2)),
            challenge("old-approved", NOW - timedelta(days=2),
                      approved_at=NOW - timedelta(days=3), telegram_id=7),
            challenge("old-consumed", NOW - timedelta(days=2),
                      consumed_at=NOW - timedelta(days=3)),
            challenge("old-cancelled", NOW - timedelta(days=2),
                      cancelled_at=NOW - timedelta(days=3)),
            challenge("challenge-boundary", NOW - timedelta(hours=24)),
            challenge("recent-expired", NOW - timedelta(hours=1)),
            challenge("active-challenge", NOW + timedelta(minutes=5)),
            customer_session("old-expired", NOW - timedelta(days=8)),
            customer_session("old-revoked", NOW + timedelta(days=1), NOW - timedelta(days=8)),
            customer_session("expiry-boundary", NOW - timedelta(days=7)),
            customer_session("revoked-boundary", NOW + timedelta(days=1), NOW - timedelta(days=7)),
            customer_session("recent-expired", NOW - timedelta(days=1)),
            customer_session("recent-revoked", NOW + timedelta(days=1), NOW - timedelta(days=1)),
            customer_session("active-session", NOW + timedelta(days=1)),
        ])
    async with sessions() as session, session.begin():
        # The same instant in another timezone must produce identical UTC cutoffs.
        removed = await cleanup_auth_records(session, NOW.astimezone(timezone(timedelta(hours=-5))))
        assert removed == {"challenges": 4, "sessions": 2}
    async with sessions() as session, session.begin():
        assert set(await session.scalars(select(TelegramLoginChallenge.id))) == {
            "challenge-boundary", "recent-expired", "active-challenge",
        }
        assert set(await session.scalars(select(CustomerSession.id))) == {
            "expiry-boundary", "revoked-boundary", "recent-expired", "recent-revoked", "active-session",
        }
        assert await session.scalar(select(func.count()).select_from(User)) == 1
        assert await session.scalar(select(func.count()).select_from(AuthIdentity)) == 1
        wallet = await session.get(Wallet, "user")
        assert (wallet.balance_kopecks, wallet.reserved_kopecks) == (12345, 67)
        assert await session.scalar(select(LedgerEntry.amount_kopecks)) == 12345
        assert await cleanup_auth_records(session, NOW) == {"challenges": 0, "sessions": 0}


async def test_cleanup_bounds_each_batch_across_both_tables_and_drains_backlog(sessions):
    async with sessions() as session, session.begin():
        session.add(User(id="user"))
        await session.flush()
        session.add_all([
            challenge(str(index), NOW - timedelta(days=2))
            for index in range(AUTH_CLEANUP_BATCH_SIZE + 1)
        ])
        session.add_all([
            customer_session(str(index), NOW - timedelta(days=8)) for index in range(2)
        ])
    async with sessions() as session, session.begin():
        assert await cleanup_auth_records(session, NOW) == {
            "challenges": AUTH_CLEANUP_BATCH_SIZE, "sessions": 0,
        }
    async with sessions() as session, session.begin():
        assert await cleanup_auth_records(session, NOW) == {"challenges": 1, "sessions": 2}
    async with sessions() as session, session.begin():
        assert await cleanup_auth_records(session, NOW) == {"challenges": 0, "sessions": 0}


async def test_cleanup_caller_rollback_preserves_rows_and_naive_time_is_rejected(sessions):
    async with sessions() as session, session.begin():
        session.add(challenge("old", NOW - timedelta(days=2)))
    async with sessions() as session:
        with pytest.raises(RuntimeError):
            async with session.begin():
                assert await cleanup_auth_records(session, NOW) == {"challenges": 1, "sessions": 0}
                raise RuntimeError("rollback batch")
    async with sessions() as session, session.begin():
        assert await session.get(TelegramLoginChallenge, "old") is not None
        with pytest.raises(ValueError, match="timezone-aware"):
            await cleanup_auth_records(session, NOW.replace(tzinfo=None))


@pytest.mark.parametrize("batch_count,interval", [
    (0, worker.AUTH_CLEANUP_INTERVAL_SECONDS),
    (AUTH_CLEANUP_BATCH_SIZE, worker.AUTH_CLEANUP_BACKLOG_SECONDS),
])
async def test_worker_schedules_one_batch_then_waits(sessions, monkeypatch, batch_count, interval):
    cleanup = AsyncMock(return_value={"challenges": batch_count, "sessions": 0})
    pause = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(worker, "cleanup_auth_records", cleanup)
    monkeypatch.setattr(worker.asyncio, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await worker._auth_maintenance(sessions)
    cleanup.assert_awaited_once()
    pause.assert_awaited_once_with(interval)


async def test_worker_failed_cleanup_rolls_back_and_logs_only_exception_type(
    sessions, monkeypatch, caplog,
):
    async with sessions() as session, session.begin():
        session.add(challenge("old", NOW - timedelta(days=2)))

    async def fail_after_delete(session):
        await cleanup_auth_records(session, NOW)
        raise TimeoutError("private-session-token")

    pause = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(worker, "cleanup_auth_records", fail_after_delete)
    monkeypatch.setattr(worker.asyncio, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await worker._auth_maintenance(sessions)
    async with sessions() as session:
        assert await session.get(TelegramLoginChallenge, "old") is not None
    pause.assert_awaited_once_with(worker.AUTH_CLEANUP_BACKLOG_SECONDS)
    assert "TimeoutError" in caplog.text
    assert "private-session-token" not in caplog.text
