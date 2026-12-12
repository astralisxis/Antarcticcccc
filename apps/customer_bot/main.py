"""Customer Telegram transport: explicit login approval and a shared RUB wallet."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.exc import SQLAlchemyError

from packages.core.auth.service import AuthError, AuthService
from packages.core.config import Settings
from packages.core.database import Database
from packages.core.models import Wallet

LOGIN_UNAVAILABLE = (
    "Вход через Telegram временно недоступен. Запрос не подтверждён. "
    "Вернитесь на сайт и попробуйте позже."
)
LOGIN_INVALID = "Запрос входа недействителен или истёк. Начните вход заново на сайте."
logger = logging.getLogger(__name__)


def format_rub(kopecks: int) -> str:
    """Format the integer ledger unit without converting money through float."""
    sign = "−" if kopecks < 0 else ""
    rubles, remainder = divmod(abs(kopecks), 100)
    grouped = f"{rubles:,}".replace(",", " ")
    return f"{sign}{grouped},{remainder:02d} ₽"


def create_customer_dispatcher(
    database: Database | None = None, settings: Settings | None = None
) -> Dispatcher:
    dispatcher = Dispatcher()
    router = Router(name="customer")
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")
    enabled = database is not None and settings is not None

    async def show_login(message: Message, token_or_code: str) -> None:
        if not enabled or message.from_user is None:
            await message.answer(LOGIN_UNAVAILABLE)
            return
        assert database is not None and settings is not None
        # A displayed code requests approval; /start alone never authenticates.
        try:
            async with database.sessions() as session, session.begin():
                request = await AuthService(session).inspect_telegram(token_or_code)
        except AuthError:
            await message.answer(LOGIN_INVALID)
            return
        except SQLAlchemyError as error:
            logger.warning("Customer login unavailable (%s)", type(error).__name__)
            await message.answer(LOGIN_UNAVAILABLE)
            return
        telegram_id = message.from_user.id
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(
                    text="Подтвердить вход",
                    callback_data=f"loginok_{request.code}_{telegram_id}",
                )],
                [InlineKeyboardButton(
                    text="Отменить",
                    callback_data=f"loginno_{request.code}_{telegram_id}",
                )],
            ]
        )
        await message.answer(
            f"Вход в Antarctic на {settings.public_site_url}\n\n"
            f"Код запроса: {request.code}\n"
            "Сверьте код с кодом в исходной вкладке сайта. "
            "Подтверждайте, только если вы сами начали этот вход.\n\n"
            "После подтверждения вернитесь в ту же вкладку сайта.",
            reply_markup=keyboard,
        )

    async def create_account(telegram_id: int) -> str:
        assert database is not None
        async with database.sessions() as session, session.begin():
            return await AuthService(session).get_or_create_identity("telegram", str(telegram_id))

    @router.message(CommandStart())
    async def start(message: Message, command: CommandObject) -> None:
        if command.args and command.args.startswith("login_"):
            await show_login(message, command.args.removeprefix("login_"))
            return
        if not enabled or message.from_user is None:
            await message.answer(
                "Antarctic готовится к открытию. Каталог, покупки и пополнение пока недоступны."
            )
            return
        try:
            await create_account(message.from_user.id)
        except AuthError:
            await message.answer("Кабинет недоступен. Обратитесь в поддержку.")
            return
        except SQLAlchemyError as error:
            logger.warning("Customer account unavailable (%s)", type(error).__name__)
            await message.answer("Кабинет временно недоступен. Попробуйте позже.")
            return
        await message.answer(
            "Добро пожаловать в Antarctic. Ваш кабинет готов.\n"
            "/balance — рублёвый баланс\n/help — помощь\n\n"
            "Каталог, покупки и пополнение пока недоступны."
        )

    @router.message(Command("login"))
    async def login(message: Message, command: CommandObject) -> None:
        if not command.args or len(command.args.split()) != 1:
            await message.answer("Отправьте /login КОД, используя код из исходной вкладки сайта.")
            return
        await show_login(message, command.args.strip())

    @router.callback_query(F.data.startswith("loginok_") | F.data.startswith("loginno_"))
    async def login_decision(callback: CallbackQuery) -> None:
        message = callback.message
        if not isinstance(message, Message) or callback.data is None:
            await callback.answer("Откройте запрос входа в личном чате с ботом.", show_alert=True)
            return
        parts = callback.data.split("_")
        if (
            len(parts) != 3
            or not parts[2].isascii()
            or not parts[2].isdecimal()
            or int(parts[2]) != callback.from_user.id
            or message.chat.id != callback.from_user.id
        ):
            await callback.answer("Этот запрос предназначен другому пользователю.", show_alert=True)
            return
        if not enabled:
            await callback.answer("Вход временно недоступен.", show_alert=True)
            return
        assert database is not None
        approved = parts[0] == "loginok"
        try:
            async with database.sessions() as session, session.begin():
                service = AuthService(session)
                if approved:
                    await service.approve_telegram(parts[1], callback.from_user.id)
                else:
                    await service.cancel_telegram(parts[1])
        except AuthError:
            await callback.answer(LOGIN_INVALID, show_alert=True)
            return
        except SQLAlchemyError as error:
            logger.warning("Customer login unavailable (%s)", type(error).__name__)
            await callback.answer("Вход временно недоступен. Попробуйте позже.", show_alert=True)
            return
        await callback.answer("Вход подтверждён." if approved else "Запрос отменён.")
        await message.edit_text(
            "Вход в Antarctic подтверждён. Вернитесь в исходную вкладку сайта."
            if approved
            else "Вход в Antarctic отменён. Если потребуется, начните новый вход на сайте."
        )

    @router.message(Command("balance"))
    async def balance(message: Message) -> None:
        if not enabled or message.from_user is None:
            await message.answer("Баланс временно недоступен. Попробуйте позже.")
            return
        assert database is not None
        try:
            user_id = await create_account(message.from_user.id)
            async with database.sessions() as session:
                wallet = await session.get(Wallet, user_id)
                if wallet is None:
                    raise AuthError()
                available = wallet.balance_kopecks - wallet.reserved_kopecks
                reserved = wallet.reserved_kopecks
        except AuthError:
            await message.answer("Кабинет недоступен. Обратитесь в поддержку.")
            return
        except SQLAlchemyError as error:
            logger.warning("Customer balance unavailable (%s)", type(error).__name__)
            await message.answer("Баланс временно недоступен. Попробуйте позже.")
            return
        await message.answer(
            f"Доступно: {format_rub(available)}\nВ резерве: {format_rub(reserved)}\n\n"
            "Пополнение и покупки пока недоступны."
        )

    @router.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(
            "Antarctic — магазин Telegram-аккаунтов.\n"
            "/balance — баланс\n/login КОД — вход на сайте по коду\n/support — поддержка\n\n"
            "Каталог, покупки и пополнение пока недоступны."
        )

    @router.message(Command("support", "paysupport"))
    async def support(message: Message) -> None:
        await message.answer(
            "Приём обращений пока не открыт. Покупки и платежи ещё не принимаются."
        )

    dispatcher.include_router(router)
    return dispatcher


async def run_customer_bot(settings: Settings) -> None:
    if not settings.customer_bot_token:
        return
    database = Database(settings)
    bot = Bot(token=settings.customer_bot_token.get_secret_value())
    dispatcher = create_customer_dispatcher(database=database, settings=settings)
    polling = asyncio.create_task(
        dispatcher.start_polling(
            bot,
            handle_signals=False,
            close_bot_session=False,
            tasks_shutdown_timeout=5,
            allowed_updates=dispatcher.resolve_used_update_types(),
        )
    )
    try:
        await asyncio.shield(polling)
    finally:
        if not polling.done():
            # start_polling's own shutdown path cancels its internal poll tasks.
            with contextlib.suppress(RuntimeError, TimeoutError):
                await asyncio.wait_for(dispatcher.stop_polling(), timeout=10)
            if not polling.done():
                polling.cancel()
            await asyncio.gather(polling, return_exceptions=True)
        await bot.session.close()
        await database.close()
