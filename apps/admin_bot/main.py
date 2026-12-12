"""Private administrative bot with a numerical ID allowlist."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message, TelegramObject, Update

from packages.core.config import Settings
from packages.core.database import Database
from packages.core.operations.service import StateConflict, get_sales_state, set_sales_paused


class AdminAllowlistMiddleware(BaseMiddleware):
    """Reject unknown identities, groups and unsupported updates before routing."""

    def __init__(self, allowed_ids: set[int]) -> None:
        self.allowed_ids = frozenset(allowed_ids)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not isinstance(event, Update):
            return None
        content: Message | CallbackQuery | None = event.message or event.callback_query
        if isinstance(content, Message):
            user = content.from_user
            chat = content.chat
        elif isinstance(content, CallbackQuery):
            user = content.from_user
            chat = content.message.chat if content.message else None
        else:
            return None
        if user is None or user.id not in self.allowed_ids or chat is None or chat.type != "private":
            return None
        # A private message must belong to this same allowlisted Telegram user.
        if chat.id != user.id:
            return None
        return await handler(event, data)


def create_admin_dispatcher(settings: Settings, database: Database) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(AdminAllowlistMiddleware(settings.admin_telegram_ids_set))
    router = Router(name="admin")

    @router.message(Command("start", "help"))
    async def help_command(message: Message) -> None:
        await message.answer(
            "Antarctic: управление продажами.\n"
            "/status — состояние\n/pause — приостановить продажи\n/resume — разрешить продажи"
        )

    @router.message(Command("status"))
    async def status(message: Message) -> None:
        async with database.sessions() as session:
            state = await get_sales_state(session)
            text = "приостановлены" if state.paused else "разрешены"
            revision = state.revision
        await message.answer(
            f"Продажи: {text}.\nВерсия состояния: {revision}.\n"
            "Каталог и платежи ещё не подключены."
        )

    async def change_sales_state(message: Message, paused: bool) -> None:
        if message.from_user is None:
            return
        async with database.sessions() as session:
            try:
                state = await set_sales_paused(
                    session,
                    paused=paused,
                    actor=f"telegram:{message.from_user.id}",
                    reason="Administrative Telegram command",
                )
                await session.commit()
                state_revision = state.revision
            except StateConflict:
                await session.rollback()
                await message.answer("Состояние уже изменилось. Проверьте /status и повторите команду.")
                return
        result = "Продажи приостановлены." if paused else "Продажи разрешены."
        await message.answer(f"{result}\nВерсия состояния: {state_revision}.")

    @router.message(Command("pause"))
    async def pause(message: Message) -> None:
        await change_sales_state(message, True)

    @router.message(Command("resume"))
    async def resume(message: Message) -> None:
        await change_sales_state(message, False)

    dispatcher.include_router(router)
    return dispatcher


async def run_admin_bot(settings: Settings) -> None:
    if not settings.admin_bot_token:
        return
    if not settings.admin_telegram_ids_set:
        raise ValueError("ADMIN_TELEGRAM_IDS is required when the administrative bot is enabled")
    database = Database(settings)
    bot = Bot(token=settings.admin_bot_token.get_secret_value())
    dispatcher = create_admin_dispatcher(settings, database)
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
            with contextlib.suppress(RuntimeError, TimeoutError):
                await asyncio.wait_for(dispatcher.stop_polling(), timeout=10)
            if not polling.done():
                polling.cancel()
            await asyncio.gather(polling, return_exceptions=True)
        await bot.session.close()
        await database.close()
