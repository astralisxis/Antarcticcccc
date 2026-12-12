"""Deployment wiring and executable CLI checks without external services."""

import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_compose_keeps_data_services_private_and_uses_single_python_entrypoint():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert "ports" not in services["postgres"]
    assert "ports" not in services["redis"]
    assert all(port.startswith("127.0.0.1:") for port in services["app"]["ports"])
    assert services["app"]["environment"]["APP_ENV"] == "production"
    assert services["cloudflared"]["profiles"] == ["tunnel"]
    assert 'CMD ["python", "run.py"]' in (ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_configuration_check_never_contacts_configured_services():
    env = {
        **os.environ,
        "APP_ENV": "test",
        "DATABASE_URL": "postgresql+psycopg://offline:offline@127.0.0.1:1/offline",
        "REDIS_URL": "redis://127.0.0.1:1/0",
        "CUSTOMER_BOT_TOKEN": "",
        "ADMIN_BOT_TOKEN": "",
    }
    result = subprocess.run(
        [sys.executable, "run.py", "--check"], cwd=ROOT, env=env,
        capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_real_cli_migration_and_postgres_sql_generation(tmp_path):
    env = {
        **os.environ,
        "APP_ENV": "test",
        "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'cli.db').as_posix()}",
        "CUSTOMER_BOT_TOKEN": "",
        "ADMIN_BOT_TOKEN": "",
    }
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "run.py", "--migrate"], cwd=ROOT, env=env,
            capture_output=True, timeout=20,
        )
        assert result.returncode == 0, result.stderr
    env["DATABASE_URL"] = "postgresql+psycopg://unused:unused@127.0.0.1:1/unused"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=ROOT, env=env, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert b"CREATE FUNCTION reject_ledger_mutation" in result.stdout
    assert b"CREATE TABLE promo_codes" in result.stdout
