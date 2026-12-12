import asyncio
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

import packages.core.auth.service as auth_module
from packages.core.auth.service import AuthError, AuthService, hash_secret
from packages.core.config import Settings
from packages.core.database import Database
from packages.core.models import (
    AuthIdentity,
    Base,
    CustomerSession,
    TelegramLoginChallenge,
    User,
    Wallet,
)

BROWSER = "browser-session-secret-" + "a" * 32
OTHER_BROWSER = "browser-session-secret-" + "b" * 32


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None, app_env="test",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'auth.db').as_posix()}",
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield db
    await db.close()


async def start(database):
    async with database.sessions() as session, session.begin():
        return await AuthService(session).start_telegram(BROWSER)


async def approve(database, challenge, telegram_id=123):
    async with database.sessions() as session, session.begin():
        await AuthService(session).approve_telegram(challenge.token, telegram_id)


async def test_full_telegram_flow_creates_one_identity_and_wallet(database):
    challenge = await start(database)
    assert len(challenge.token) == 32
    assert len(challenge.code) == 16
    assert len(f"login_{challenge.token}") <= 64
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        info = await service.inspect_telegram(challenge.token)
        assert info.code == challenge.code
        assert (await service.inspect_telegram(challenge.code.lower())).id == challenge.id
        assert await service.telegram_status(challenge.id, BROWSER) == "pending"
        row = await session.get(TelegramLoginChallenge, challenge.id)
        assert row.token_hash == hash_secret(challenge.token)
        assert row.code_hash == hash_secret(challenge.code)
        assert row.browser_hash == hash_secret(BROWSER)
        for secret in (challenge.token, challenge.code, BROWSER):
            assert secret not in repr(row.__dict__)
    await approve(database, challenge)
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        assert await service.telegram_status(challenge.id, BROWSER) == "approved"
        user_id = await service.finish_telegram(challenge.id, BROWSER)
        credentials = await service.create_session(user_id)
        assert await service.resolve_session(credentials.token) == user_id
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        assert await service.get_or_create_identity("telegram", "123") == user_id
        assert await service.get_or_create_identity("telegram", "00123") == user_id
        assert (await session.get(Wallet, user_id)).balance_kopecks == 0
        assert await session.scalar(select(func.count()).select_from(User)) == 1
        assert await session.scalar(select(func.count()).select_from(AuthIdentity)) == 1
        assert await session.scalar(select(func.count()).select_from(Wallet)) == 1
        stored = await session.scalar(select(CustomerSession))
        assert stored.token_hash != credentials.token
        assert stored.token_hash == hash_secret(credentials.token)


async def test_browser_binding_unknown_requests_and_early_finish(database):
    challenge = await start(database)
    for identifier, browser in ((challenge.id, OTHER_BROWSER), ("0" * 36, BROWSER)):
        async with database.sessions() as session, session.begin():
            with pytest.raises(AuthError, match="Invalid or expired"):
                await AuthService(session).telegram_status(identifier, browser)
    async with database.sessions() as session, session.begin():
        with pytest.raises(AuthError):
            await AuthService(session).finish_telegram(challenge.id, BROWSER)
    await approve(database, challenge)
    async with database.sessions() as session, session.begin():
        with pytest.raises(AuthError):
            await AuthService(session).finish_telegram(challenge.id, OTHER_BROWSER)
    async with database.sessions() as session, session.begin():
        assert await AuthService(session).telegram_status(challenge.id, BROWSER) == "approved"


async def test_approval_and_consumption_are_single_use(database):
    challenge = await start(database)
    await approve(database, challenge)
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        for telegram_id in (123, 456):
            with pytest.raises(AuthError):
                await service.approve_telegram(challenge.code, telegram_id)
        with pytest.raises(AuthError):
            await service.inspect_telegram(challenge.token)
    async with database.sessions() as session, session.begin():
        await AuthService(session).finish_telegram(challenge.id, BROWSER)
    async with database.sessions() as session, session.begin():
        for method in (AuthService(session).telegram_status, AuthService(session).finish_telegram):
            with pytest.raises(AuthError):
                await method(challenge.id, BROWSER)


async def test_concurrent_approvals_have_exactly_one_winner(database):
    challenge = await start(database)

    async def attempt(telegram_id):
        try:
            async with database.sessions() as session, session.begin():
                await AuthService(session).approve_telegram(challenge.token, telegram_id)
            return telegram_id
        except AuthError:
            return None

    results = await asyncio.gather(attempt(123), attempt(456))
    assert sum(value is not None for value in results) == 1
    async with database.sessions() as session:
        row = await session.get(TelegramLoginChallenge, challenge.id)
        assert row.telegram_id in results


async def test_expired_challenge_never_approves_or_consumes(database, monkeypatch):
    challenge = await start(database)
    monkeypatch.setattr(auth_module, "utcnow", lambda: challenge.expires_at + timedelta(seconds=1))
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        assert await service.telegram_status(challenge.id, BROWSER) == "expired"
        for action in (service.inspect_telegram(challenge.token), service.approve_telegram(challenge.code, 123)):
            with pytest.raises(AuthError):
                await action
        with pytest.raises(AuthError):
            await service.finish_telegram(challenge.id, BROWSER)


async def test_cancelled_challenge_cannot_finish_or_reapprove(database):
    challenge = await start(database)
    async with database.sessions() as session, session.begin():
        await AuthService(session).cancel_telegram(challenge.code)
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        with pytest.raises(AuthError):
            await service.inspect_telegram(challenge.token)
        with pytest.raises(AuthError):
            await service.approve_telegram(challenge.code, 123)
        with pytest.raises(AuthError):
            await service.telegram_status(challenge.id, BROWSER)


async def test_session_expiry_revocation_and_disabled_user(database, monkeypatch):
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        user_id = await service.get_or_create_identity("google", "google-sub-1")
        credentials = await service.create_session(user_id)
        independent = await service.create_session(user_id)
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        assert await service.resolve_session(credentials.token) == user_id
        await service.revoke_session(credentials.token)
        assert await service.resolve_session(credentials.token) is None
        assert await service.resolve_session(independent.token) == user_id
        assert await service.resolve_session("invalid") is None
    async with database.sessions() as session, session.begin():
        user = await session.get(User, user_id)
        user.disabled = True
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        assert await service.resolve_session(independent.token) is None
        with pytest.raises(AuthError):
            await service.create_session(user_id)
        with pytest.raises(AuthError):
            await service.get_or_create_identity("google", "google-sub-1")
        user = await session.get(User, user_id)
        user.disabled = False
    monkeypatch.setattr(auth_module, "utcnow", lambda: credentials.expires_at + timedelta(seconds=1))
    async with database.sessions() as session, session.begin():
        assert await AuthService(session).resolve_session(independent.token) is None


async def test_identity_creation_rolls_back_and_does_not_merge_providers(database):
    async with database.sessions() as session:
        async with session.begin():
            await AuthService(session).get_or_create_identity("google", "cancelled-signup")
            await session.rollback()
    async with database.sessions() as session, session.begin():
        assert await session.scalar(select(func.count()).select_from(User)) == 0
        assert await session.scalar(select(func.count()).select_from(AuthIdentity)) == 0
        assert await session.scalar(select(func.count()).select_from(Wallet)) == 0
        service = AuthService(session)
        telegram_user = await service.get_or_create_identity("telegram", "123")
        google_user = await service.get_or_create_identity("google", "123")
        assert google_user != telegram_user


async def test_finish_rolls_back_consumption_on_application_conflict(database):
    challenge = await start(database)
    await approve(database, challenge)
    async with database.sessions() as session:
        with pytest.raises(RuntimeError, match="existing user conflict"):
            async with session.begin():
                await AuthService(session).finish_telegram(challenge.id, BROWSER)
                raise RuntimeError("existing user conflict")
    async with database.sessions() as session, session.begin():
        assert await AuthService(session).telegram_status(challenge.id, BROWSER) == "approved"
        assert await session.scalar(select(func.count()).select_from(User)) == 0


async def test_auth_migration_upgrade_and_downgrade(tmp_path):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'migration.db').as_posix()}"
    env = {**os.environ, "APP_ENV": "test", "DATABASE_URL": url}
    for command in ("upgrade", "downgrade", "upgrade"):
        target = "0001_foundation" if command == "downgrade" else "head"
        result = subprocess.run(
            [sys.executable, "-m", "alembic", command, target],
            cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
    db = Database(Settings(_env_file=None, app_env="test", database_url=url))
    try:
        await db.check_schema()
        async with db.engine.connect() as connection:
            assert (await connection.execute(text("SELECT COUNT(*) FROM telegram_login_challenges"))).scalar_one() == 0
            assert (await connection.execute(text("SELECT COUNT(*) FROM customer_sessions"))).scalar_one() == 0
    finally:
        await db.close()
