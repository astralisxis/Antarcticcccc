import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from packages.core.config import Settings
from packages.core.database import Database, SchemaNotReady
from packages.core.models import (
    AuthIdentity,
    IncomingPayment,
    LedgerEntry,
    PaymentAttempt,
    RuntimeState,
    TopUpIntent,
    User,
    Wallet,
    utcnow,
)


def migrate(url, *revision):
    env = {**os.environ, "APP_ENV": "test", "DATABASE_URL": url}
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", *revision],
        cwd=Path(__file__).resolve().parents[1], env=env, check=True, capture_output=True, text=True,
    )


@pytest.fixture
def migrated_url(tmp_path):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}"
    migrate(url, "head")
    return url


@pytest.mark.asyncio
async def test_migration_is_repeatable_and_seeds_closed_sales(migrated_url):
    migrate(migrated_url, "head")
    database = Database(Settings(_env_file=None, app_env="test", database_url=migrated_url))
    try:
        await database.check_schema()
        async with database.sessions() as session:
            state = await session.get(RuntimeState, 1)
            assert state.paused is True
            assert state.revision == 0
        async with database.engine.connect() as connection:
            tables = await connection.run_sync(lambda conn: inspect(conn).get_table_names())
            assert {"users", "wallets", "promo_codes", "incoming_payments", "audit_logs"} <= set(tables)
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_unmigrated_database_is_not_ready(tmp_path):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'empty.db').as_posix()}"
    database = Database(Settings(_env_file=None, app_env="test", database_url=url))
    try:
        await database.ping()
        with pytest.raises(SchemaNotReady):
            await database.check_schema()
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_identities_and_wallet_reserves_enforce_constraints(migrated_url):
    database = Database(Settings(_env_file=None, app_env="test", database_url=migrated_url))
    try:
        async with database.sessions() as session:
            session.add(User(id="u1"))
            session.add(User(id="u2"))
            await session.flush()
            session.add(AuthIdentity(user_id="u1", provider="telegram", subject="1234"))
            await session.commit()
            session.add(AuthIdentity(user_id="u2", provider="telegram", subject="1234"))
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
            session.add(Wallet(user_id="u1", balance_kopecks=100, reserved_kopecks=101))
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_distinct_real_payments_survive_but_duplicate_transaction_fails(migrated_url):
    database = Database(Settings(_env_file=None, app_env="test", database_url=migrated_url))
    try:
        async with database.sessions() as session:
            session.add(User(id="payer"))
            await session.flush()
            session.add(TopUpIntent(id="intent", user_id="payer", credit_kopecks=10000))
            await session.flush()
            session.add(PaymentAttempt(
                id="attempt", intent_id="intent", provider="crypto_pay", asset="USDT",
                expected_amount=Decimal("1.5"), credit_kopecks=10000, expires_at=utcnow(),
            ))
            await session.flush()
            for external_id in ("tx1", "tx2"):
                session.add(IncomingPayment(
                    attempt_id="attempt", provider="crypto_pay", external_id=external_id,
                    asset="USDT", amount=Decimal("1.5"),
                ))
            await session.commit()
            payments = (await session.execute(select(IncomingPayment))).scalars().all()
            assert len(payments) == 2
            session.add(IncomingPayment(
                attempt_id="attempt", provider="crypto_pay", external_id="tx1",
                asset="USDT", amount=Decimal("1.5"),
            ))
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_ledger_is_append_only_at_database_boundary(migrated_url):
    database = Database(Settings(_env_file=None, app_env="test", database_url=migrated_url))
    try:
        async with database.sessions() as session:
            session.add(User(id="payer"))
            await session.flush()
            session.add(LedgerEntry(id="entry", user_id="payer", amount_kopecks=100, kind="topup", operation_key="pay:1"))
            await session.commit()
            for query in (
                "UPDATE ledger_entries SET amount_kopecks = 999 WHERE id = 'entry'",
                "DELETE FROM ledger_entries WHERE id = 'entry'",
            ):
                with pytest.raises(IntegrityError):
                    await session.execute(text(query))
                await session.rollback()
            assert (await session.get(LedgerEntry, "entry")).amount_kopecks == 100
    finally:
        await database.close()
