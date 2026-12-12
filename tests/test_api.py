import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import ValidationError

from apps.api.admin import create_admin_app
from apps.api.public import create_public_app
from apps.api.security import AccessVerifier
from packages.core.config import Settings


def config(tmp_path, **kwargs):
    return Settings(
        _env_file=None, app_env="test", database_url=f"sqlite+aiosqlite:///{(tmp_path / 'api.db').as_posix()}", **kwargs
    )


def test_public_app_exposes_no_admin_routes(tmp_path):
    app = create_public_app(config(tmp_path))
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/api/admin/status").status_code == 404
        assert client.put("/api/admin/sales-state", json={"paused": False}).status_code == 404


def test_admin_rejects_requests_when_access_not_configured(tmp_path):
    app = create_admin_app(config(tmp_path))
    with TestClient(app) as client:
        response = client.get("/api/admin/status", headers={"Cf-Access-Authenticated-User-Email": "owner@example.org"})
        assert response.status_code == 503
        assert client.get("/openapi.json").status_code == 404


def test_admin_does_not_trust_email_header(tmp_path):
    settings = config(
        tmp_path, cloudflare_access_team_domain="antarctic.cloudflareaccess.com",
        cloudflare_access_admin_audience="audience", admin_emails="owner@example.org",
    )
    with TestClient(create_admin_app(settings)) as client:
        assert client.get("/api/admin/status", headers={"Cf-Access-Authenticated-User-Email": "owner@example.org"}).status_code == 401


def test_readiness_requires_schema_and_redis(tmp_path):
    app = create_public_app(config(tmp_path))
    with TestClient(app) as client:
        app.state.redis.ping = AsyncMock(return_value=True)
        response = client.get("/health/ready")
        assert response.status_code == 503  # The DB is reachable, but unmigrated.
        assert response.json() == {"status": "not_ready"}
        app.state.database.check_schema = AsyncMock(return_value=None)
        assert client.get("/health/ready").status_code == 200
        app.state.redis.ping = AsyncMock(side_effect=RuntimeError("redis://secret@host"))
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert "secret" not in response.text


def test_cloudflare_verifier_checks_signature_audience_and_allowlist(tmp_path):
    settings = config(
        tmp_path, cloudflare_access_team_domain="antarctic.cloudflareaccess.com",
        cloudflare_access_admin_audience="right-audience", admin_emails="owner@example.org",
    )
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = AccessVerifier(settings)
    verifier.keys = SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=private.public_key()))
    now = datetime.now(timezone.utc)
    claims = {
        "iss": "https://antarctic.cloudflareaccess.com", "aud": "right-audience",
        "iat": now, "exp": now + timedelta(minutes=5), "sub": "owner", "email": "owner@example.org",
    }
    assert verifier.verify(jwt.encode(claims, private, algorithm="RS256")).email == "owner@example.org"
    with pytest.raises(jwt.InvalidAudienceError):
        verifier.verify(jwt.encode({**claims, "aud": "wrong"}, private, algorithm="RS256"))
    with pytest.raises(PermissionError):
        verifier.verify(jwt.encode({**claims, "email": "other@example.org"}, private, algorithm="RS256"))
    other_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(jwt.InvalidSignatureError):
        verifier.verify(jwt.encode(claims, other_private, algorithm="RS256"))


def test_production_rejects_same_registrable_domain(tmp_path):
    with pytest.raises(ValidationError, match="separate registrable domain"):
        config(tmp_path, admin_site_url="https://admin.antarctic.cfd")
    with pytest.raises(ValidationError, match="separate registrable domain"):
        config(tmp_path, public_site_url="https://shop.example.co.uk", admin_site_url="https://panel.example.co.uk")


def test_authenticated_pause_endpoint_persists_and_rejects_bad_origin(tmp_path):
    settings = config(
        tmp_path, cloudflare_access_team_domain="antarctic.cloudflareaccess.com",
        cloudflare_access_admin_audience="audience", admin_emails="owner@example.org",
        admin_site_url="https://antarctic-control.example",
    )
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "APP_ENV": "test", "DATABASE_URL": settings.database_url},
        check=True, capture_output=True, text=True,
    )
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    claims = {
        "iss": "https://antarctic.cloudflareaccess.com", "aud": "audience",
        "iat": now, "exp": now + timedelta(minutes=5), "sub": "owner", "email": "owner@example.org",
    }
    headers = {"Cf-Access-Jwt-Assertion": jwt.encode(claims, private, algorithm="RS256")}
    change = {"paused": False, "reason": "Открытие магазина", "expected_revision": 0}
    app = create_admin_app(settings)
    app.state.access_verifier.keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda token: SimpleNamespace(key=private.public_key())
    )
    with TestClient(app) as client:
        assert client.get("/api/admin/status", headers=headers).json()["paused"] is True
        assert client.put("/api/admin/sales-state", headers=headers, json=change).status_code == 403
        assert client.put(
            "/api/admin/sales-state", headers={**headers, "Origin": "https://antarctic.cfd"}, json=change,
        ).status_code == 403
        assert client.get("/api/admin/status", headers=headers).json()["revision"] == 0
        accepted = client.put(
            "/api/admin/sales-state", headers={**headers, "Origin": settings.admin_site_url}, json=change,
        )
        assert accepted.status_code == 200
        assert accepted.json()["paused"] is False
        assert accepted.json()["revision"] == 1
        stale = client.put(
            "/api/admin/sales-state", headers={**headers, "Origin": settings.admin_site_url}, json=change,
        )
        assert stale.status_code == 409
    with sqlite3.connect(tmp_path / "api.db") as connection:
        assert connection.execute("SELECT paused, revision FROM runtime_state").fetchone() == (0, 1)
        assert connection.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 1
        assert connection.execute("SELECT actor FROM audit_logs").fetchone()[0] == "access:owner@example.org"


def test_production_uses_only_the_correct_origin_hosts():
    settings = Settings(
        _env_file=None, app_env="production", admin_site_url="https://antarctic-control.example",
        cloudflare_access_team_domain="antarctic.cloudflareaccess.com",
        cloudflare_access_admin_audience="audience", admin_emails="owner@example.org",
    )
    for factory, host, wrong_host in (
        (create_public_app, "antarctic.cfd", "antarctic-control.example"),
        (create_admin_app, "antarctic-control.example", "antarctic.cfd"),
    ):
        with TestClient(factory(settings)) as client:
            assert client.get("/health/live").status_code == 400
            assert client.get("/health/live", headers={"Host": host}).status_code == 200
            assert client.get("/health/live", headers={"Host": wrong_host}).status_code == 400
