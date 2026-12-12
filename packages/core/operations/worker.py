"""Background scheduling and durable low-balance alert episodes.

The scheduler never purchases, pays out or creates account sessions. A renewable
Redis lease keeps one active scheduler; PostgreSQL holds delivery progress.
Authentication maintenance deletes only expired or revoked temporary credentials
after their retention periods, leaving users and financial history intact.
Telegram delivery is at least once: a crash after send and before commit can
repeat a notice. It never results in a financial transaction.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
from aiogram import Bot
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.auth.maintenance import AUTH_CLEANUP_BATCH_SIZE, cleanup_auth_records
from packages.core.config import Settings
from packages.core.database import Database
from packages.core.integrations.market import MarketBalanceClient
from packages.core.models import SystemAlert

logger = logging.getLogger(__name__)

LEASE_KEY = "antarctic:worker:lease"
HEARTBEAT_KEY = "antarctic:worker:heartbeat"
LEASE_SECONDS = 45
RENEW_SECONDS = 10
AUTH_CLEANUP_INTERVAL_SECONDS = 3600
AUTH_CLEANUP_BACKLOG_SECONDS = 60
AUTH_CLEANUP_TIMEOUT_SECONDS = 10

RENEW_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""
RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


class LeaseLost(RuntimeError):
    pass


class WorkerLease:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self.token = uuid4().hex

    async def acquire(self) -> bool:
        return bool(await self.redis.set(LEASE_KEY, self.token, nx=True, ex=LEASE_SECONDS))

    async def renew(self) -> None:
        renewed = await self.redis.eval(
            RENEW_SCRIPT, 1, LEASE_KEY, self.token, str(LEASE_SECONDS)
        )
        if not renewed:
            raise LeaseLost("Background scheduler ownership was lost")

    async def release(self) -> None:
        await self.redis.eval(RELEASE_SCRIPT, 1, LEASE_KEY, self.token)


class BalanceMonitor:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        market: MarketBalanceClient,
        threshold_rub: Decimal,
        admin_ids: set[int],
        send: Callable[[int, str], Awaitable[None]] | None,
    ) -> None:
        self.sessions = sessions
        self.market = market
        self.threshold_rub = threshold_rub
        self.admin_ids = frozenset(admin_ids)
        self.send = send

    async def check(self) -> None:
        # Never interpret a timeout, 401, bad response or wrong currency as zero.
        balance = await self.market.get_balance_rub()
        async with self.sessions() as session:
            alerts = list(
                (
                    await session.scalars(
                        select(SystemAlert)
                        .where(
                            SystemAlert.kind == "lzt_low_balance",
                            SystemAlert.resolved_at.is_(None),
                        )
                        .with_for_update()
                    )
                ).all()
            )
            if balance < self.threshold_rub:
                if not alerts:
                    session.add(
                        SystemAlert(
                            kind="lzt_low_balance",
                            # Unique active key also protects a brief lease overlap.
                            dedup_key="lzt_low_balance:active",
                            payload={
                                "balance_rub": str(balance),
                                "threshold_rub": str(self.threshold_rub),
                            },
                            delivered_to=[],
                        )
                    )
            else:
                for alert in alerts:
                    alert.resolved_at = datetime.now(timezone.utc)
                    alert.dedup_key = f"lzt_low_balance:resolved:{alert.id}"
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                # A second scheduler may have won creation just before losing its lease.
                existing = await session.scalar(
                    select(SystemAlert).where(SystemAlert.dedup_key == "lzt_low_balance:active")
                )
                if balance >= self.threshold_rub or existing is None:
                    raise
        await self.deliver_pending()

    async def deliver_pending(self) -> None:
        if self.send is None or not self.admin_ids:
            return
        async with self.sessions() as session:
            alerts = list(
                (
                    await session.scalars(
                        select(SystemAlert).where(
                            SystemAlert.kind == "lzt_low_balance",
                            SystemAlert.resolved_at.is_(None),
                        )
                    )
                ).all()
            )
            for alert in alerts:
                recipients = set(alert.delivered_to or [])
                text = (
                    "Низкий баланс Lolz Market.\n"
                    f"Баланс: {alert.payload['balance_rub']} ₽.\n"
                    f"Порог: {alert.payload['threshold_rub']} ₽.\n"
                    "Пополните закупочный счёт."
                )
                for recipient in sorted(self.admin_ids - recipients):
                    try:
                        await self.send(recipient, text)
                    except Exception as error:
                        # No exception text: Telegram exceptions can contain request data.
                        logger.warning("Admin notice delivery failed (%s)", type(error).__name__)
                        continue
                    recipients.add(recipient)
                    alert.delivered_to = sorted(recipients)
                    await session.commit()
                if self.admin_ids.issubset(recipients) and alert.delivered_at is None:
                    alert.delivered_at = datetime.now(timezone.utc)
                    await session.commit()


async def _renew_lease(redis: Redis, lease: WorkerLease) -> None:
    while True:
        await lease.renew()
        await redis.set(HEARTBEAT_KEY, str(int(time.time())), ex=LEASE_SECONDS)
        await asyncio.sleep(RENEW_SECONDS)


async def _schedule(monitor: BalanceMonitor | None, interval: int) -> None:
    next_check = 0.0
    while True:
        if monitor is not None:
            try:
                if time.monotonic() >= next_check:
                    # A failed provider call is retried at the configured interval.
                    next_check = time.monotonic() + interval
                    await monitor.check()
                else:
                    await monitor.deliver_pending()
            except Exception as error:
                logger.warning("LZT balance monitor failed (%s)", type(error).__name__)
        await asyncio.sleep(RENEW_SECONDS)


async def _auth_maintenance(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Run one bounded UTC retention batch per hour, or per minute for a backlog."""
    while True:
        interval = AUTH_CLEANUP_INTERVAL_SECONDS
        try:
            async with asyncio.timeout(AUTH_CLEANUP_TIMEOUT_SECONDS):
                async with sessions() as session, session.begin():
                    removed = await cleanup_auth_records(session)
            if sum(removed.values()) == AUTH_CLEANUP_BATCH_SIZE:
                interval = AUTH_CLEANUP_BACKLOG_SECONDS
        except Exception as error:
            # Exception text may contain database parameters or credentials.
            logger.warning("Authentication maintenance failed (%s)", type(error).__name__)
            interval = AUTH_CLEANUP_BACKLOG_SECONDS
        await asyncio.sleep(interval)


async def run_worker(settings: Settings) -> None:
    database = Database(settings)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    bot = Bot(settings.admin_bot_token.get_secret_value()) if settings.admin_bot_token else None
    client = httpx.AsyncClient()
    monitor: BalanceMonitor | None = None
    if settings.lzt_api_token:
        market = MarketBalanceClient(settings.lzt_api_token.get_secret_value(), client)

        async def send(recipient: int, message: str) -> None:
            assert bot is not None
            await bot.send_message(recipient, message)

        monitor = BalanceMonitor(
            database.sessions,
            market,
            settings.lzt_low_balance_threshold_rub,
            settings.admin_telegram_ids_set,
            send if bot else None,
        )
    else:
        logger.info("LZT balance monitoring disabled: LZT_API_TOKEN is not configured")

    try:
        while True:
            lease = WorkerLease(redis)
            tasks: list[asyncio.Task[None]] = []
            try:
                if not await lease.acquire():
                    await asyncio.sleep(RENEW_SECONDS)
                    continue
                tasks = [
                    asyncio.create_task(_renew_lease(redis, lease), name="worker-lease"),
                    asyncio.create_task(_auth_maintenance(database.sessions), name="auth-maintenance"),
                    asyncio.create_task(
                        _schedule(monitor, settings.lzt_balance_check_interval_seconds),
                        name="worker-scheduler",
                    ),
                ]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("Background scheduler interrupted (%s)", type(error).__name__)
            finally:
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                with contextlib.suppress(Exception):
                    await lease.release()
            await asyncio.sleep(RENEW_SECONDS)
    finally:
        await client.aclose()
        await redis.aclose()
        await database.close()
        if bot:
            await bot.session.close()
