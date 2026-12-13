import asyncio
import logging
import os
import runpy
import sys
from types import SimpleNamespace

import pytest

from run import ROOT, SecretFilter, launch_from_gunicorn, selected_services, supervise


@pytest.mark.parametrize("binding,host,port", [
    (("0.0.0.0", 80), "0.0.0.0", "80"),
    (("127.0.0.1", 12345), "127.0.0.1", "12345"),
    (("::", 8080), "::", "8080"),
    (("", 5000), "0.0.0.0", "5000"),
])
def test_hosting_handoff_replaces_master_and_uses_allocated_port(monkeypatch, binding, host, port):
    calls = []
    monkeypatch.setenv("API_HOST", "127.0.0.1")
    monkeypatch.setenv("API_PORT", "8000")
    monkeypatch.setenv("PYTHONUNBUFFERED", "0")
    monkeypatch.setattr(os, "execv", lambda executable, args: calls.append((executable, args)))
    launch_from_gunicorn([binding])
    assert calls == [(sys.executable, [sys.executable, str(ROOT / "run.py")])]
    assert os.environ["API_HOST"] == host
    assert os.environ["API_PORT"] == port
    assert os.environ["PYTHONUNBUFFERED"] == "1"


@pytest.mark.parametrize("bindings", [
    [], [("0.0.0.0", 80), ("0.0.0.0", 81)], ["/tmp/app.sock"],
    [3], [("0.0.0.0", 0)], [("0.0.0.0", 65536)], [("0.0.0.0", True)],
])
def test_hosting_handoff_rejects_unsupported_bind_before_exec(monkeypatch, bindings):
    calls = []
    monkeypatch.setattr(os, "execv", lambda *args: calls.append(args))
    with pytest.raises(ValueError, match="TCP"):
        launch_from_gunicorn(bindings)
    assert calls == []


def test_gunicorn_default_config_hands_parsed_addresses_to_runner(monkeypatch):
    import run

    addresses = [("0.0.0.0", 80)]
    calls = []
    monkeypatch.setattr(run, "launch_from_gunicorn", lambda value: calls.append(value))
    config = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
    assert config["preload_app"] is False
    config["on_starting"](SimpleNamespace(cfg=SimpleNamespace(address=addresses)))
    assert calls == [addresses]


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
