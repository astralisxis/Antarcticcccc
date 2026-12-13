"""Opt-in real PostgreSQL/Redis + HTTP lifecycle check, enabled in CI."""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@pytest.mark.skipif(
    os.environ.get("ANTARCTIC_INTEGRATION") != "1" or sys.platform == "win32",
    reason="Requires real migrated PostgreSQL, Redis and POSIX signals (CI)",
)
@pytest.mark.parametrize("launcher", ["python", "gunicorn"])
def test_single_entrypoint_serves_both_apis_and_stops_on_sigterm(tmp_path, launcher):
    api_port, admin_port = free_port(), free_port()
    while admin_port == api_port:
        admin_port = free_port()
    env = {
        **os.environ,
        "APP_ENV": "test",
        "API_HOST": "127.0.0.1",
        "API_PORT": str(api_port),
        "ADMIN_API_PORT": str(admin_port),
        "CUSTOMER_BOT_TOKEN": "",
        "ADMIN_BOT_TOKEN": "",
        "LZT_API_TOKEN": "",
    }
    command = [sys.executable, "run.py", "--services", "api,admin-api,worker"]
    if launcher == "gunicorn":
        # Reproduce the hosting command and an outdated .env-style port.
        env["API_PORT"] = "1"
        command = [
            sys.executable, "-m", "gunicorn", "run:app", "--worker-class", "gthread",
            "--bind", f"127.0.0.1:{api_port}", "--workers", "2",
        ]
    with (tmp_path / "runner.log").open("wb") as output:
        process = subprocess.Popen(
            command,
            cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(timeout=2, trust_env=False) as client:
                deadline = time.monotonic() + 30
                while True:
                    assert process.poll() is None, "Application exited before listening"
                    try:
                        public = client.get(f"http://127.0.0.1:{api_port}/health/ready")
                        admin = client.get(f"http://127.0.0.1:{admin_port}/health/ready")
                        if public.status_code == admin.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    assert time.monotonic() < deadline, "APIs did not become ready"
                    time.sleep(0.1)
                assert client.get(f"http://127.0.0.1:{api_port}/api/admin/status").status_code == 404
                assert client.get(f"http://127.0.0.1:{admin_port}/api/admin/status").status_code == 503
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=25) == 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
