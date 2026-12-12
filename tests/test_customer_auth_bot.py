from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update
from aiogram.types import User as TelegramUser
from sqlalchemy import func, select

from apps.customer_bot.main import LOGIN_INVALID, create_customer_dispatcher, format_rub
from packages.core.auth.service import AuthError, AuthService
from packages.core.config import Settings
from packages.core.database import Database
from packages.core.models import (
    AuthIdentity,
    Base,
    TelegramLoginChallenge,
    User,
    Wallet,
    utcnow,
)

BROWSER = "original-browser-session-secret-12345"
BOT_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


def telegram_message(user_id=7, text="/start", chat_type="private"):
    return Message(
        message_id=1,
        date=utcnow(),
        chat=Chat(id=user_id if chat_type == "private" else -42, type=chat_type),
        from_user=TelegramUser(id=user_id, is_bot=False, first_name="Buyer"),
        text=text,
    )


def telegram_callback(data, user_id=7, chat_id=7, chat_type="private"):
    return CallbackQuery(
        id="callback",
        from_user=TelegramUser(id=user_id, is_bot=False, first_name="Buyer"),
        chat_instance="chat-instance",
        message=telegram_message(chat_id, chat_type=chat_type),
        data=data,
    )


@pytest.fixture
async def context(monkeypatch):
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="sqlite+aiosqlite:///:memory:",
        public_site_url="https://antarctic.cfd",
    )
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    answer, edit, callback_answer = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(CallbackQuery, "answer", callback_answer)
    bot = Bot(BOT_TOKEN)
    dispatcher = create_customer_dispatcher(database=database, settings=settings)
    yield database, dispatcher, bot, answer, edit, callback_answer
    await bot.session.close()
    await database.close()


async def start_challenge(database):
    async with database.sessions() as session, session.begin():
        return await AuthService(session).start_telegram(BROWSER)


async def feed_message(context, text, user_id=7, chat_type="private"):
    _, dispatcher, bot, *_ = context
    return await dispatcher.feed_update(
        bot, Update(update_id=1, message=telegram_message(user_id, text, chat_type))
    )


async def feed_callback(context, data, user_id=7, chat_id=7, chat_type="private"):
    _, dispatcher, bot, *_ = context
    return await dispatcher.feed_update(
        bot,
        Update(
            update_id=2,
            callback_query=telegram_callback(data, user_id, chat_id, chat_type),
        ),
    )


async def test_start_login_shows_confirmation_and_does_not_authenticate(context):
    database, _, _, answer, _, _ = context
    challenge = await start_challenge(database)
    await feed_message(context, f"/start login_{challenge.token}")
    assert challenge.code in answer.call_args.args[0]
    assert "https://antarctic.cfd" in answer.call_args.args[0]
    keyboard = answer.call_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data == f"loginok_{challenge.code}_7"
    assert all(
        len(button.callback_data.encode()) <= 64
        for row in keyboard.inline_keyboard for button in row
    )
    async with database.sessions() as session:
        row = await session.get(TelegramLoginChallenge, challenge.id)
        assert row.approved_at is None
        assert await session.scalar(select(func.count()).select_from(User)) == 0


async def test_confirmation_approves_browser_bound_request_once(context):
    database, _, _, _, edit, callback_answer = context
    challenge = await start_challenge(database)
    await feed_message(context, f"/start login_{challenge.token}")
    await feed_callback(context, f"loginok_{challenge.code}_7")
    assert "подтверждён" in edit.call_args.args[0]
    async with database.sessions() as session, session.begin():
        service = AuthService(session)
        assert await service.telegram_status(challenge.id, BROWSER) == "approved"
        # The bot does not make a web session: the original browser finishes it.
        user_id = await service.finish_telegram(challenge.id, BROWSER)
        wallet = await session.get(Wallet, user_id)
        assert wallet.balance_kopecks == 0
    await feed_callback(context, f"loginok_{challenge.code}_7")
    assert callback_answer.call_args.args[0] == LOGIN_INVALID
    assert edit.await_count == 1


async def test_manual_code_uses_the_same_confirmation_flow(context):
    database, _, _, answer, *_ = context
    challenge = await start_challenge(database)
    await feed_message(context, f"/login {challenge.code.lower()}")
    keyboard = answer.call_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data == f"loginok_{challenge.code}_7"
    async with database.sessions() as session:
        row = await session.get(TelegramLoginChallenge, challenge.id)
        assert row.approved_at is None


@pytest.mark.parametrize("user_id,chat_id", [(8, 7), (7, 8)])
async def test_another_telegram_identity_cannot_press_confirmation(context, user_id, chat_id):
    database, _, _, _, edit, callback_answer = context
    challenge = await start_challenge(database)
    await feed_callback(context, f"loginok_{challenge.code}_7", user_id=user_id, chat_id=chat_id)
    assert "другому пользователю" in callback_answer.call_args.args[0]
    edit.assert_not_awaited()
    async with database.sessions() as session:
        row = await session.get(TelegramLoginChallenge, challenge.id)
        assert row.approved_at is None


async def test_cancel_invalidates_pending_login(context):
    database, _, _, _, edit, _ = context
    challenge = await start_challenge(database)
    await feed_callback(context, f"loginno_{challenge.code}_7")
    assert "отменён" in edit.call_args.args[0]
    async with database.sessions() as session, session.begin():
        with pytest.raises(AuthError):
            await AuthService(session).approve_telegram(challenge.code, 7)


async def test_expired_challenge_does_not_show_confirmation(context):
    database, _, _, answer, *_ = context
    challenge = await start_challenge(database)
    async with database.sessions() as session, session.begin():
        row = await session.get(TelegramLoginChallenge, challenge.id)
        row.expires_at = utcnow() - timedelta(seconds=1)
    await feed_message(context, f"/start login_{challenge.token}")
    assert answer.call_args.args[0] == LOGIN_INVALID
    assert "reply_markup" not in answer.call_args.kwargs


async def test_start_creates_one_account_and_wallet_and_balance_is_exact(context):
    database, _, _, answer, *_ = context
    await feed_message(context, "/start")
    await feed_message(context, "/start")
    async with database.sessions() as session, session.begin():
        assert await session.scalar(select(func.count()).select_from(User)) == 1
        assert await session.scalar(select(func.count()).select_from(AuthIdentity)) == 1
        assert await session.scalar(select(func.count()).select_from(Wallet)) == 1
        wallet = await session.scalar(select(Wallet))
        wallet.balance_kopecks = 12345678901234567
        wallet.reserved_kopecks = 101
    await feed_message(context, "/balance")
    response = answer.call_args.args[0]
    assert "Доступно: 123 456 789 012 344,66 ₽" in response
    assert "В резерве: 1,01 ₽" in response


async def test_disabled_account_cannot_use_bot_balance(context):
    database, _, _, answer, *_ = context
    await feed_message(context, "/start")
    async with database.sessions() as session, session.begin():
        user = await session.scalar(select(User))
        user.disabled = True
    await feed_message(context, "/balance")
    assert answer.call_args.args[0] == "Кабинет недоступен. Обратитесь в поддержку."


async def test_group_commands_do_not_create_account_or_confirm_login(context):
    database, _, _, answer, edit, callback_answer = context
    challenge = await start_challenge(database)
    await feed_message(context, "/start", chat_type="group")
    await feed_message(context, f"/login {challenge.code}", chat_type="group")
    await feed_callback(context, f"loginok_{challenge.code}_7", chat_type="group")
    answer.assert_not_awaited()
    edit.assert_not_awaited()
    callback_answer.assert_not_awaited()
    async with database.sessions() as session:
        row = await session.get(TelegramLoginChallenge, challenge.id)
        assert row.approved_at is None
        assert await session.scalar(select(func.count()).select_from(User)) == 0


@pytest.mark.parametrize("amount,expected", [(0, "0,00 ₽"), (1, "0,01 ₽"), (100001, "1 000,01 ₽")])
def test_ruble_format_never_uses_float(amount, expected):
    assert format_rub(amount) == expected
