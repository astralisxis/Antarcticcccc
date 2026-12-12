import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from packages.core.integrations.market import MarketBalanceClient, MarketBalanceError
from packages.core.models import Base, SystemAlert
from packages.core.operations.worker import BalanceMonitor, LeaseLost, WorkerLease


async def test_market_balance_is_read_only_and_decimal_exact():
    def response(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.lzt.market/me"
        assert request.headers["Authorization"] == "Bearer private-token"
        return httpx.Response(200, content=b'{"user":{"currency":"rub","balance":123.4567}}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        balance = await MarketBalanceClient("private-token", client).get_balance_rub()
    assert balance == Decimal("123.4567")


@pytest.mark.parametrize(
    "payload",
    [
        {"user": {"currency": "usd", "balance": "100"}},
        {"user": {"currency": "rub", "balance": "NaN"}},
        {"user": {"currency": "rub", "balance": "-1"}},
        {"user": {"currency": "rub", "balance": True}},
        {"user": {"currency": "rub"}},
    ],
)
async def test_bad_market_response_never_becomes_zero_balance(payload):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        with pytest.raises(MarketBalanceError):
            await MarketBalanceClient("private-token", client).get_balance_rub()


async def test_market_errors_do_not_expose_response_secrets():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(401, text="private-token personal-data")
        )
    ) as client:
        with pytest.raises(MarketBalanceError) as failure:
            await MarketBalanceClient("private-token", client).get_balance_rub()
    assert "private-token" not in str(failure.value)
    assert "personal-data" not in str(failure.value)


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_low_balance_episode_is_durable_and_rearms_after_recovery(sessions):
    market = AsyncMock()
    market.get_balance_rub.side_effect = [Decimal("10"), Decimal("8"), Decimal("100"), Decimal("9")]
    send = AsyncMock()
    monitor = BalanceMonitor(sessions, market, Decimal("50"), {7}, send)
    await monitor.check()
    # Simulate a new scheduler instance with the same database.
    monitor = BalanceMonitor(sessions, market, Decimal("50"), {7}, send)
    await monitor.check()
    assert send.await_count == 1
    await monitor.check()
    await monitor.check()
    assert send.await_count == 2
    async with sessions() as session:
        alerts = list((await session.scalars(select(SystemAlert))).all())
    assert len(alerts) == 2
    assert sum(alert.resolved_at is None for alert in alerts) == 1


async def test_failed_delivery_retries_only_undelivered_administrators(sessions):
    market = AsyncMock()
    market.get_balance_rub.return_value = Decimal("10")
    calls = []

    async def send(recipient, text):
        calls.append(recipient)
        if recipient == 8 and calls.count(8) == 1:
            raise RuntimeError("Temporary Telegram failure")

    monitor = BalanceMonitor(sessions, market, Decimal("50"), {7, 8}, send)
    await monitor.check()
    await monitor.deliver_pending()
    assert calls == [7, 8, 8]
    async with sessions() as session:
        alert = await session.scalar(select(SystemAlert))
    assert alert.delivered_to == [7, 8]
    assert alert.delivered_at is not None


async def test_provider_failure_does_not_resolve_or_create_alert(sessions):
    market = AsyncMock()
    market.get_balance_rub.side_effect = MarketBalanceError("Unavailable")
    monitor = BalanceMonitor(sessions, market, Decimal("50"), {7}, AsyncMock())
    with pytest.raises(MarketBalanceError):
        await monitor.check()
    async with sessions() as session:
        assert await session.scalar(select(SystemAlert)) is None


class FakeRedis:
    def __init__(self):
        self.owner = None

    async def set(self, key, value, nx=False, ex=None):
        if nx and self.owner is not None:
            return None
        self.owner = value
        return True

    async def eval(self, script, count, key, token, *args):
        if self.owner != token:
            return 0
        if "'del'" in script:
            self.owner = None
        return 1


async def test_scheduler_lease_is_exclusive_and_cannot_delete_new_owner():
    redis = FakeRedis()
    first, second = WorkerLease(redis), WorkerLease(redis)
    assert await first.acquire()
    assert not await second.acquire()
    await first.renew()
    # TTL expired and another instance acquired the lease.
    redis.owner = second.token
    with pytest.raises(LeaseLost):
        await first.renew()
    await first.release()
    assert redis.owner == second.token


async def test_worker_shutdown_cancels_scheduler_and_closes_resources(monkeypatch):
    from packages.core.operations import worker

    started, stopped = asyncio.Event(), asyncio.Event()
    database = SimpleNamespace(sessions=None, close=AsyncMock())
    redis = SimpleNamespace(
        set=AsyncMock(return_value=True),
        eval=AsyncMock(return_value=1),
        aclose=AsyncMock(),
    )
    client = SimpleNamespace(aclose=AsyncMock())

    async def schedule(monitor, interval):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(worker, "Database", lambda settings: database)
    monkeypatch.setattr(worker.Redis, "from_url", lambda *args, **kwargs: redis)
    monkeypatch.setattr(worker.httpx, "AsyncClient", lambda: client)
    monkeypatch.setattr(worker, "_schedule", schedule)
    settings = SimpleNamespace(
        admin_bot_token=None,
        lzt_api_token=None,
        redis_url="redis://localhost/0",
        lzt_balance_check_interval_seconds=300,
    )
    task = asyncio.create_task(worker.run_worker(settings))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert stopped.is_set()
    client.aclose.assert_awaited_once()
    redis.aclose.assert_awaited_once()
    database.close.assert_awaited_once()
