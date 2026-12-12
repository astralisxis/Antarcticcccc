import asyncio
import logging
from types import SimpleNamespace

import pytest

from run import SecretFilter, selected_services, supervise


def test_services_are_selected_without_unconfigured_bots():
    settings = SimpleNamespace(customer_bot_token=None, admin_bot_token=None)
    assert selected_services(settings, None) == ["api", "admin-api", "worker"]
    with pytest.raises(ValueError):
        selected_services(settings, "customer-bot")
    with pytest.raises(ValueError):
        selected_services(settings, "unknown")


def test_credentials_are_redacted_from_messages_and_exception_text():
    record = logging.LogRecord(
        "provider", logging.ERROR, "test", 1,
        "Failed %s postgresql://user:password@localhost/db", ("secret-token",),
        (ValueError, ValueError("secret-token"), None),
    )
    SecretFilter(["secret-token"]).filter(record)
    assert "password" not in record.getMessage()
    assert "secret-token" not in record.getMessage()
    assert record.exc_info is None


@pytest.mark.asyncio
async def test_failure_in_one_service_closes_other_services():
    stopped = asyncio.Event()
    shutdown = asyncio.Event()

    async def api():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def broken():
        await asyncio.sleep(0)
        raise RuntimeError("worker failed")

    with pytest.raises(RuntimeError, match="worker failed"):
        await supervise({"worker": api, "customer-bot": broken}, asyncio.Event(), shutdown.set)
    assert shutdown.is_set()
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_signal_allows_http_shutdown_and_cancels_worker():
    requested = asyncio.Event()
    worker_stopped = asyncio.Event()
    signal = asyncio.Event()

    async def api():
        await requested.wait()

    async def worker():
        try:
            signal.set()
            await asyncio.Event().wait()
        finally:
            worker_stopped.set()

    await supervise({"api": api, "worker": worker}, signal, requested.set)
    assert requested.is_set() and worker_stopped.is_set()
