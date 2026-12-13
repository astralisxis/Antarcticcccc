"""One entry point for all Antarctic services: python run.py --help."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import signal
import sys
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
SERVICE_NAMES = ("api", "admin-api", "worker", "customer-bot", "admin-bot")
logger = logging.getLogger("antarctic.runner")


def launch_from_gunicorn(addresses: list[tuple[str, int] | str | int]) -> None:
    """Replace a host's Gunicorn master before it binds or forks workers.

    The hosting allocation takes precedence over the development .env port.
    One PID and the normal runner continue to own all services and signals.
    """
    if len(addresses) != 1:
        raise ValueError("Antarctic hosting bootstrap requires one TCP bind")
    address = addresses[0]
    if (
        not isinstance(address, tuple) or len(address) != 2
        or not isinstance(address[0], str) or type(address[1]) is not int
        or not 1 <= address[1] <= 65535
    ):
        raise ValueError("Antarctic hosting bootstrap requires a TCP host:port bind")
    host, port = address
    os.environ["API_HOST"] = host or "0.0.0.0"
    os.environ["API_PORT"] = str(port)
    os.environ["PYTHONUNBUFFERED"] = "1"
    print("Antarctic: switching hosting Gunicorn to python run.py", file=sys.stderr, flush=True)
    os.execv(sys.executable, [sys.executable, str(ROOT / "run.py")])


class SecretFilter(logging.Filter):
    """Remove configured credentials even from third-party log messages."""

    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self.secrets = sorted((s for s in secrets if len(s) >= 4), key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for secret in self.secrets:
            message = message.replace(secret, "[REDACTED]")
        message = re.sub(r"(\w+://)[^/\s@]+:[^/\s@]+@", r"\1[REDACTED]@", message)
        record.msg, record.args = message, ()
        # Uncontrolled exception rendering can include credentials outside the message.
        if record.exc_info:
            record.msg += f" ({record.exc_info[0].__name__})"
            record.exc_info, record.exc_text = None, None
        return True


def configure_logging(settings: Any) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    secrets = []
    for name in type(settings).model_fields:
        value = getattr(settings, name)
        if hasattr(value, "get_secret_value"):
            secrets.append(value.get_secret_value())
    handler.addFilter(SecretFilter(secrets))
    logging.basicConfig(level=settings.log_level, handlers=[handler], force=True)
    # Magic-link/query parameters must never appear in request access logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Antarctic: один запуск API, ботов и worker")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Проверить конфигурацию без сети")
    mode.add_argument("--check-services", action="store_true", help="Проверить БД, миграции и Redis")
    mode.add_argument("--migrate", action="store_true", help="Применить миграции БД и завершиться")
    parser.add_argument(
        "--services",
        help="Выбранные сервисы через запятую: " + ", ".join(SERVICE_NAMES),
    )
    return parser.parse_args(argv)


def selected_services(settings: Any, selection: str | None) -> list[str]:
    if selection is None:
        names = ["api", "admin-api", "worker"]
        if settings.customer_bot_token:
            names.append("customer-bot")
        if settings.admin_bot_token:
            names.append("admin-bot")
    else:
        names = list(dict.fromkeys(part.strip() for part in selection.split(",") if part.strip()))
    if not names or set(names) - set(SERVICE_NAMES):
        raise ValueError("--services должен содержать: " + ", ".join(SERVICE_NAMES))
    if "customer-bot" in names and not settings.customer_bot_token:
        raise ValueError("Для customer-bot нужен CUSTOMER_BOT_TOKEN")
    if "admin-bot" in names:
        if not settings.admin_bot_token:
            raise ValueError("Для admin-bot нужен ADMIN_BOT_TOKEN")
        if not settings.admin_telegram_ids_set:
            raise ValueError("Для admin-bot нужен ADMIN_TELEGRAM_IDS")
    return names


async def check_dependencies(settings: Any) -> None:
    from redis.asyncio import Redis

    from packages.core.database import Database

    database = Database(settings)
    redis = Redis.from_url(settings.redis_url, socket_connect_timeout=5, socket_timeout=5)
    try:
        async with asyncio.timeout(20):
            await database.ping()
            await database.check_schema()
            await redis.ping()
    finally:
        await redis.aclose()
        await database.close()


def migrate() -> None:
    from alembic import command
    from alembic.config import Config

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(config, "head")


@contextlib.contextmanager
def stop_signals(stop: asyncio.Event) -> Iterator[None]:
    """One signal owner for both Uvicorn servers and aiogram dispatchers."""
    loop = asyncio.get_running_loop()
    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.getsignal(sig)
        signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


async def supervise(
    services: dict[str, Callable[[], Awaitable[None]]],
    stop: asyncio.Event,
    request_shutdown: Callable[[], None],
    shutdown_timeout: float = 20,
) -> None:
    tasks = {asyncio.create_task(start(), name=name): name for name, start in services.items()}
    stop_task = asyncio.create_task(stop.wait(), name="shutdown-signal")
    failure: BaseException | None = None
    try:
        done, _ = await asyncio.wait([*tasks, stop_task], return_when=asyncio.FIRST_COMPLETED)
        # A failed service is an error even if shutdown was requested concurrently.
        for task in done:
            if task is stop_task:
                continue
            if task.cancelled():
                failure = RuntimeError(f"Сервис {tasks[task]} был неожиданно остановлен")
            else:
                failure = task.exception()
                if failure is None and not stop.is_set():
                    failure = RuntimeError(f"Сервис {tasks[task]} завершился раньше остановки")
            if failure is not None:
                break
    finally:
        request_shutdown()
        for task, name in tasks.items():
            if name not in {"api", "admin-api"}:
                task.cancel()
        stop_task.cancel()
        await asyncio.gather(stop_task, return_exceptions=True)
        try:
            async with asyncio.timeout(shutdown_timeout):
                await asyncio.gather(*tasks, return_exceptions=True)
        except TimeoutError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if failure is None:
                failure = RuntimeError("Превышен срок корректной остановки сервисов")
    if failure is not None:
        raise failure


async def serve(settings: Any, names: list[str]) -> None:
    import uvicorn

    from apps.admin_bot.main import run_admin_bot
    from apps.api.admin import create_admin_app
    from apps.api.public import create_public_app
    from apps.customer_bot.main import run_customer_bot
    from apps.worker.main import run_worker

    class ManagedServer(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield

    await check_dependencies(settings)
    servers = []
    services = {}
    for name, factory, port in (
        ("api", create_public_app, settings.api_port),
        ("admin-api", create_admin_app, settings.admin_api_port),
    ):
        if name in names:
            server = ManagedServer(
                uvicorn.Config(
                    factory(settings),
                    host=settings.api_host,
                    port=port,
                    log_config=None,
                    access_log=False,
                    proxy_headers=False,
                    server_header=False,
                    timeout_graceful_shutdown=15,
                )
            )
            servers.append(server)

            async def serve_http(current: ManagedServer = server) -> None:
                try:
                    await current.serve()
                except SystemExit as error:
                    raise RuntimeError("HTTP-сервис не смог запуститься") from error

            services[name] = serve_http
    if "worker" in names:
        services["worker"] = lambda: run_worker(settings)
    if "customer-bot" in names:
        services["customer-bot"] = lambda: run_customer_bot(settings)
    if "admin-bot" in names:
        services["admin-bot"] = lambda: run_admin_bot(settings)

    def request_shutdown() -> None:
        for server in servers:
            server.should_exit = True

    stop = asyncio.Event()
    logger.info("Запускаются: %s", ", ".join(services))
    with stop_signals(stop):
        await supervise(services, stop, request_shutdown)
    logger.info("Сервисы остановлены")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if sys.version_info < (3, 12):
        print("Нужен Python 3.12 или новее.", file=sys.stderr)
        return 2
    # .env, migrations and application paths resolve identically under systemd/Docker/shell.
    os.chdir(ROOT)
    if sys.platform == "win32":
        # psycopg asynchronous connections require a selector loop on Windows.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        from pydantic import ValidationError

        from packages.core.config import Settings
    except ImportError:
        print("Установите зависимости: python -m pip install -r requirements.txt", file=sys.stderr)
        return 2
    try:
        settings = Settings()
    except ValidationError as exc:
        print("Некорректная конфигурация:", file=sys.stderr)
        for item in exc.errors(include_input=False, include_context=False):
            field = ".".join(map(str, item["loc"])) or "settings"
            print(f"  {field}: {item['msg']}", file=sys.stderr)
        print("Описание параметров: .env.example и infra/README.md", file=sys.stderr)
        return 2
    configure_logging(settings)
    try:
        names = selected_services(settings, args.services)
        if args.check:
            logger.info("Конфигурация корректна. Выбраны сервисы: %s", ", ".join(names))
            return 0
        if args.migrate:
            migrate()
            logger.info("Миграции применены")
            return 0
        if args.check_services:
            asyncio.run(check_dependencies(settings))
            logger.info("PostgreSQL, схема и Redis доступны")
            return 0
        asyncio.run(serve(settings, names))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        # Exceptions from providers/DBs may embed tokens or passwords: avoid dumping them.
        logger.error("Операция не завершена: %s. Проверьте настройки и состояние сервисов.", type(exc).__name__)
        if isinstance(exc, ValueError):
            logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
