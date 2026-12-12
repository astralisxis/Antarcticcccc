"""Customer login routes exercised against a real SQLAlchemy database."""

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select

from apps.api.admin import create_admin_app
from apps.api.public import create_public_app
from packages.core.auth.google import GoogleAuthError
from packages.core.auth.service import AuthService
from packages.core.config import Settings
from packages.core.models import Base, User, Wallet

ORIGIN = "https://shop.example"
HEADERS = {"Origin": ORIGIN}


class MemoryRedis:
    def __init__(self):
        self.values = {}
        self.counts = {}

    async def eval(self, script, nkeys, key, ttl):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def set(self, key, value, *, ex, nx):
        assert ex == 300 and nx is True
        if key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def getdel(self, key):
        return self.values.pop(key, None)

    async def aclose(self):
        pass


@pytest.fixture
def customer(tmp_path):
    settings = Settings(
        _env_file=None, app_env="test", public_site_url=ORIGIN,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'customer.db').as_posix()}",
        customer_bot_token="12345:offline-test-token", customer_bot_username="AntarcticTestBot",
        google_client_id="test.apps.googleusercontent.com", google_client_secret="offline-secret",
    )
    app = create_public_app(settings)
    with TestClient(app, base_url=ORIGIN) as client:
        async def prepare():
            async with app.state.database.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            await app.state.redis.aclose()
            app.state.redis = MemoryRedis()
        client.portal.call(prepare)
        yield client, app, settings


def approve(client, app, start, telegram_id=7):
    token = parse_qs(urlsplit(start["bot_url"]).query)["start"][0].removeprefix("login_")

    async def confirm():
        async with app.state.database.sessions() as session, session.begin():
            await AuthService(session).approve_telegram(token, telegram_id)
    client.portal.call(confirm)


def telegram_login(client, app, telegram_id=7):
    start = client.post("/api/v1/auth/telegram/start", json={}, headers=HEADERS).json()
    approve(client, app, start, telegram_id)
    response = client.post(
        "/api/v1/auth/telegram/finish", json={"challenge_id": start["challenge_id"]}, headers=HEADERS,
    )
    assert response.status_code == 200, response.text
    return client.get("/api/v1/me").json()


def test_site_shell_and_configured_login_options(customer):
    client, app, _ = customer
    for path in ("/", "/login", "/account"):
        response = client.get(path)
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert response.headers["cache-control"] == "no-store"
    assert client.get("/assets/site.js").status_code == 200
    assert client.get("/api/v1/auth/options").json() == {"telegram": True, "google": True}
    assert client.get("/api/v1/me").status_code == 401
    assert client.get("/api/admin/status").status_code == 404


def test_no_origin_or_foreign_origin_cannot_start_finish_or_logout(customer):
    client, _, _ = customer
    for path in ("telegram/start", "telegram/status", "telegram/finish", "google/start", "logout"):
        body = {"challenge_id": "1" * 36}
        for headers in ({}, {"Origin": "https://attacker.example"}):
            assert client.post(f"/api/v1/auth/{path}", json=body, headers=headers).status_code == 403


def test_telegram_is_bound_to_browser_and_consumed_only_once(customer):
    client, app, _ = customer
    response = client.post("/api/v1/auth/telegram/start", json={}, headers=HEADERS)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert "__Host-antarctic_telegram_flow=" in cookie
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie
    assert "Domain=" not in cookie
    flow = response.json()
    body = {"challenge_id": flow["challenge_id"]}
    assert flow["bot_url"].startswith("https://t.me/AntarcticTestBot?start=login_")
    assert client.post("/api/v1/auth/telegram/status", json=body, headers=HEADERS).json() == {"status": "pending"}
    assert client.post("/api/v1/auth/telegram/finish", json=body, headers=HEADERS).status_code == 400
    saved = list(client.cookies.jar)
    client.cookies.clear()
    assert client.post("/api/v1/auth/telegram/status", json=body, headers=HEADERS).status_code == 400
    approve(client, app, flow)
    assert client.post("/api/v1/auth/telegram/finish", json=body, headers=HEADERS).status_code == 400
    for cookie in saved:
        client.cookies.jar.set_cookie(cookie)
    assert client.post("/api/v1/auth/telegram/status", json=body, headers=HEADERS).json() == {"status": "approved"}
    assert client.post("/api/v1/auth/telegram/finish", json=body, headers=HEADERS).json() == {"next": "/account"}
    account = client.get("/api/v1/me").json()
    assert account["providers"] == ["telegram"]
    assert account["wallet"] == {"balance_kopecks": "0", "reserved_kopecks": "0", "available_kopecks": "0"}
    assert client.post("/api/v1/auth/telegram/finish", json=body, headers=HEADERS).status_code == 400
    assert client.post("/api/v1/auth/logout", json={}, headers=HEADERS).json() == {"signed_out": True}
    assert client.get("/api/v1/me").status_code == 401


def test_login_does_not_silently_switch_existing_account_and_logout_revokes(customer):
    client, app, _ = customer
    first = telegram_login(client, app, 7)
    session_token = client.cookies.get("__Host-antarctic_session")
    flow = client.post("/api/v1/auth/telegram/start", json={}, headers=HEADERS).json()
    approve(client, app, flow, 8)
    response = client.post(
        "/api/v1/auth/telegram/finish", json={"challenge_id": flow["challenge_id"]}, headers=HEADERS,
    )
    assert response.status_code == 409
    assert client.get("/api/v1/me").json()["user_id"] == first["user_id"]
    client.post("/api/v1/auth/logout", json={}, headers=HEADERS)
    client.cookies.set("__Host-antarctic_session", session_token, domain="shop.example", path="/")
    assert client.get("/api/v1/me").status_code == 401


def google_start(client, app):
    response = client.post("/api/v1/auth/google/start", json={}, headers=HEADERS)
    assert response.status_code == 200
    params = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    state = params["state"][0]
    assert params["scope"] == ["openid email"]
    assert params["redirect_uri"] == [ORIGIN + "/api/v1/auth/google/callback"]
    assert params["code_challenge_method"] == ["S256"]
    return state, json.loads(app.state.redis.values[f"auth:google:{state}"])


def test_google_state_is_browser_bound_single_use_and_creates_google_only_wallet(customer):
    client, app, _ = customer
    state, flow = google_start(client, app)
    calls = []

    async def exchange(code, nonce, verifier):
        assert code == "valid-code" and nonce == flow["nonce"] and verifier == flow["verifier"]
        calls.append(code)
        return SimpleNamespace(subject="google-subject", email="buyer@example.org")
    app.state.google_oidc.exchange_and_verify = exchange
    cookies = list(client.cookies.jar)
    client.cookies.clear()
    path = f"/api/v1/auth/google/callback?state={state}&code=valid-code"
    assert client.get(path, follow_redirects=False).headers["location"] == "/login?error=google"
    assert calls == []
    for cookie in cookies:
        client.cookies.jar.set_cookie(cookie)
    response = client.get(path, follow_redirects=False)
    assert response.headers["location"] == "/account"
    account = client.get("/api/v1/me").json()
    assert account["providers"] == ["google"]
    assert account["wallet"]["balance_kopecks"] == "0"
    assert client.get(path, follow_redirects=False).headers["location"] == "/login?error=google"
    assert len(calls) == 1


def test_google_failure_cancel_and_foreign_account_do_not_replace_session(customer):
    client, app, _ = customer
    first = telegram_login(client, app)
    state, _ = google_start(client, app)

    async def other_account(*args):
        return SimpleNamespace(subject="google-second-user", email="buyer@example.org")
    app.state.google_oidc.exchange_and_verify = other_account
    response = client.get(f"/api/v1/auth/google/callback?state={state}&code=valid", follow_redirects=False)
    assert response.headers["location"] == "/login?error=account_conflict"
    assert client.get("/api/v1/me").json()["user_id"] == first["user_id"]
    state, _ = google_start(client, app)

    async def rejected(*args):
        raise GoogleAuthError("Invalid Google authentication")
    app.state.google_oidc.exchange_and_verify = rejected
    response = client.get(f"/api/v1/auth/google/callback?state={state}&code=bad", follow_redirects=False)
    assert response.headers["location"] == "/login?error=google"
    state, _ = google_start(client, app)
    assert client.get(f"/api/v1/auth/google/callback?state={state}&error=access_denied", follow_redirects=False).headers["location"] == "/login?error=google"
    assert client.get("/api/v1/me").json()["user_id"] == first["user_id"]


def test_disabled_user_and_client_session_cannot_access_admin(customer):
    client, app, settings = customer
    account = telegram_login(client, app)
    session_token = client.cookies.get("__Host-antarctic_session")
    with TestClient(create_admin_app(settings), base_url=ORIGIN) as admin:
        assert admin.get("/api/admin/status", headers={"Cookie": f"__Host-antarctic_session={session_token}"}).status_code == 503

    async def disable():
        async with app.state.database.sessions() as session, session.begin():
            user = await session.get(User, account["user_id"])
            user.disabled = True
            wallet = await session.scalar(select(Wallet).where(Wallet.user_id == user.id))
            assert wallet.balance_kopecks == 0
    client.portal.call(disable)
    assert client.get("/api/v1/me").status_code == 401


def test_rate_limit_and_missing_redis_fail_closed(customer):
    client, app, _ = customer
    app.state.redis.counts["auth:start:global"] = 300
    response = client.post("/api/v1/auth/telegram/start", json={}, headers=HEADERS)
    assert response.status_code == 429 and response.headers["retry-after"] == "60"

    async def unavailable(*args):
        raise RedisConnectionError("redis://sensitive-credentials")
    app.state.redis.eval = unavailable
    response = client.post("/api/v1/auth/google/start", json={}, headers=HEADERS)
    assert response.status_code == 503 and "sensitive" not in response.text


def test_large_wallet_values_remain_exact_decimal_strings(customer):
    client, app, _ = customer
    account = telegram_login(client, app)

    async def update_balance():
        async with app.state.database.sessions() as session, session.begin():
            wallet = await session.get(Wallet, account["user_id"])
            wallet.balance_kopecks = 12345678901234567
            wallet.reserved_kopecks = 100
    client.portal.call(update_balance)
    assert client.get("/api/v1/me").json()["wallet"] == {
        "balance_kopecks": "12345678901234567", "reserved_kopecks": "100",
        "available_kopecks": "12345678901234467",
    }
