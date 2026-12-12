import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import select

from apps.admin_bot.main import AdminAllowlistMiddleware, create_admin_dispatcher
from apps.customer_bot.main import create_customer_dispatcher
from packages.core.config import Settings
from packages.core.database import Database
from packages.core.models import AuditLog, Base, RuntimeState


def message(user_id: int, chat_type: str = "private", text: str = "/status") -> Message:
    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=user_id if chat_type == "private" else -42, type=chat_type),
        from_user=User(id=user_id, is_bot=False, first_name="Test"),
        text=text,
    )


@pytest.mark.parametrize("user_id,chat_type", [(99, "private"), (7, "group"), (7, "supergroup")])
async def test_admin_rejects_unlisted_users_and_groups(user_id, chat_type):
    handler = AsyncMock()
    update = Update(update_id=1, message=message(user_id, chat_type))
    await AdminAllowlistMiddleware({7})(handler, update, {})
    handler.assert_not_awaited()


async def test_admin_accepts_allowlisted_private_user():
    handler = AsyncMock(return_value="accepted")
    update = Update(update_id=1, message=message(7))
    assert await AdminAllowlistMiddleware({7})(handler, update, {}) == "accepted"
    handler.assert_awaited_once()


async def test_admin_callback_cannot_use_group_or_inline_context():
    handler = AsyncMock()
    user = User(id=7, is_bot=False, first_name="Admin")
    for callback in [
        CallbackQuery(id="a", from_user=user, chat_instance="x", inline_message_id="inline"),
        CallbackQuery(id="b", from_user=user, chat_instance="x", message=message(7, "group")),
    ]:
        await AdminAllowlistMiddleware({7})(
            handler, Update(update_id=1, callback_query=callback), {}
        )
    handler.assert_not_awaited()


async def test_unconfigured_customer_bot_does_not_complete_login(monkeypatch):
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    bot = Bot("123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    update = Update(
        update_id=1,
        message=message(7, text="/start login_secret"),
    )
    try:
        await create_customer_dispatcher().feed_update(bot, update)
    finally:
        await bot.session.close()
    answer.assert_awaited_once()
    assert "Запрос не подтверждён" in answer.call_args.args[0]


async def test_admin_commands_persist_pause_and_do_not_allow_unknown_users(monkeypatch):
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        admin_telegram_ids="7",
    )
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with database.sessions() as session:
        session.add(RuntimeState(id=1, paused=True))
        await session.commit()
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    bot = Bot("123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    dispatcher = create_admin_dispatcher(settings, database)
    try:
        await dispatcher.feed_update(bot, Update(update_id=1, message=message(99, text="/resume")))
        answer.assert_not_awaited()
        await dispatcher.feed_update(bot, Update(update_id=2, message=message(7, text="/resume")))
        await dispatcher.feed_update(bot, Update(update_id=3, message=message(7, text="/pause")))
        await dispatcher.feed_update(bot, Update(update_id=4, message=message(7, text="/pause")))
        async with database.sessions() as session:
            state = await session.get(RuntimeState, 1)
            audits = list((await session.scalars(select(AuditLog))).all())
        assert state.paused is True
        assert state.revision == 2
        assert len(audits) == 2
        assert {entry.actor for entry in audits} == {"telegram:7"}
    finally:
        await bot.session.close()
        await database.close()


async def test_customer_shutdown_stops_aiogram_internal_polling(monkeypatch):
    from apps.customer_bot import main

    settings = Settings(
        _env_file=None,
        app_env="test",
        customer_bot_token="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
    )
    dispatcher = create_customer_dispatcher()
    started, stopped = asyncio.Event(), asyncio.Event()
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))

    async def inner_polling(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(dispatcher, "_polling", inner_polling)
    database = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(main, "Database", lambda settings: database)
    monkeypatch.setattr(main, "create_customer_dispatcher", lambda **kwargs: dispatcher)
    monkeypatch.setattr(main, "Bot", lambda token: bot)
    task = asyncio.create_task(main.run_customer_bot(settings))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert stopped.is_set()
    bot.session.close.assert_awaited_once()
    database.close.assert_awaited_once()
