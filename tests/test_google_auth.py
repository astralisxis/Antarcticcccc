import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from packages.core.auth import google
from packages.core.auth.google import GoogleAuthError, GoogleIdentity, GoogleOIDC
from packages.core.config import Settings

VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
NONCE = "one-time-browser-bound-nonce"
CLIENT_ID = "antarctic-test.apps.googleusercontent.com"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def oidc():
    return GoogleOIDC(Settings(
        _env_file=None, app_env="test", google_client_id=CLIENT_ID,
        google_client_secret="private-client-secret", public_site_url="https://antarctic.cfd",
    ))


@pytest.fixture
def claims():
    now = datetime.now(timezone.utc)
    return {
        "iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "stable-google-subject",
        "iat": int(now.timestamp()), "exp": int((now + timedelta(minutes=5)).timestamp()),
        "nonce": NONCE, "email": "buyer@example.org", "email_verified": True,
    }


def signed(claims, key):
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "google-test-key"})


def mock_exchange(monkeypatch, oidc, response, signing_key, *, status_code=200):
    requests = []
    constructor_options = []
    lookup_threads = []
    real_client = httpx.AsyncClient

    def handler(request):
        requests.append(request)
        return httpx.Response(status_code, json=response)

    def client_factory(**kwargs):
        constructor_options.append(kwargs)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    def lookup(token):
        lookup_threads.append(threading.get_ident())
        return SimpleNamespace(key=signing_key.public_key())

    monkeypatch.setattr(google.httpx, "AsyncClient", client_factory)
    oidc.keys = SimpleNamespace(get_signing_key_from_jwt=lookup)
    return requests, constructor_options, lookup_threads


def test_authorization_has_fixed_redirect_minimal_scopes_and_s256_pkce(oidc):
    url = urlsplit(oidc.authorization_url("browser-state", NONCE, VERIFIER))
    query = parse_qs(url.query)
    assert (url.scheme, url.netloc, url.path) == ("https", "accounts.google.com", "/o/oauth2/v2/auth")
    assert query == {
        "client_id": [CLIENT_ID],
        "redirect_uri": ["https://antarctic.cfd/api/v1/auth/google/callback"],
        "response_type": ["code"], "scope": ["openid email"], "state": ["browser-state"],
        "nonce": [NONCE], "code_challenge_method": ["S256"],
        "code_challenge": ["E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"],
    }
    assert "private-client-secret" not in url.geturl()
    assert VERIFIER not in url.geturl()


@pytest.mark.parametrize("verifier", ["short", "a" * 129, "a" * 42, "a" * 42 + "/", "я" * 43])
def test_authorization_rejects_invalid_pkce(oidc, verifier):
    with pytest.raises(GoogleAuthError):
        oidc.authorization_url("state", NONCE, verifier)


async def test_unconfigured_provider_is_closed():
    client = GoogleOIDC(Settings(_env_file=None, app_env="test"))
    with pytest.raises(GoogleAuthError):
        client.authorization_url("state", NONCE, VERIFIER)
    with pytest.raises(GoogleAuthError):
        await client.exchange_and_verify("code", NONCE, VERIFIER)


@pytest.mark.parametrize("settings", [
    {"google_client_id": CLIENT_ID}, {"google_client_secret": "secret"},
])
def test_partial_google_configuration_is_rejected(settings):
    with pytest.raises(ValidationError, match="configured together"):
        Settings(_env_file=None, app_env="test", **settings)


@pytest.mark.parametrize("issuer", ["https://accounts.google.com", "accounts.google.com"])
async def test_exchange_posts_exact_endpoint_and_returns_only_verified_identity(
    monkeypatch, oidc, claims, signing_key, issuer,
):
    token = signed({**claims, "iss": issuer}, signing_key)
    requests, options, lookup_threads = mock_exchange(
        monkeypatch, oidc, {"id_token": token, "access_token": "discard-me"}, signing_key,
    )
    result = await oidc.exchange_and_verify("authorization-code", NONCE, VERIFIER)
    assert result == GoogleIdentity(subject="stable-google-subject", email="buyer@example.org")
    assert requests[0].url == google.TOKEN_URL
    assert requests[0].method == "POST"
    assert parse_qs(requests[0].content.decode()) == {
        "client_id": [CLIENT_ID], "client_secret": ["private-client-secret"],
        "code": ["authorization-code"], "code_verifier": [VERIFIER],
        "grant_type": ["authorization_code"],
        "redirect_uri": ["https://antarctic.cfd/api/v1/auth/google/callback"],
    }
    assert options == [{"timeout": 10, "follow_redirects": False}]
    assert lookup_threads and lookup_threads[0] != threading.get_ident()
    assert not hasattr(result, "access_token")
    assert not hasattr(result, "id_token")


@pytest.mark.parametrize("override", [
    {"iss": "https://accounts.google.com.evil.example"},
    {"aud": "different-client"},
    {"nonce": "wrong-nonce"},
    {"exp": 1},
    {"iat": 4_000_000_000},
    {"iat": True},
    {"email_verified": False},
    {"email_verified": "true"},
    {"email_verified": 1},
    {"sub": ""},
    {"sub": 123},
    {"email": "not-an-email"},
    {"email": "first last@example.org"},
    {"azp": "different-client"},
    {"aud": [CLIENT_ID, "second-client"]},
    {"aud": [CLIENT_ID, "second-client"], "azp": "second-client"},
])
async def test_signed_invalid_claims_are_rejected(
    monkeypatch, oidc, claims, signing_key, override,
):
    token = signed({**claims, **override}, signing_key)
    mock_exchange(monkeypatch, oidc, {"id_token": token}, signing_key)
    with pytest.raises(GoogleAuthError, match="Google sign-in could not be completed") as caught:
        await oidc.exchange_and_verify("code", NONCE, VERIFIER)
    assert token not in str(caught.value)


@pytest.mark.parametrize("missing", ["iss", "aud", "sub", "iat", "exp", "nonce", "email", "email_verified"])
async def test_required_claims_cannot_be_omitted(monkeypatch, oidc, claims, signing_key, missing):
    claims.pop(missing)
    mock_exchange(monkeypatch, oidc, {"id_token": signed(claims, signing_key)}, signing_key)
    with pytest.raises(GoogleAuthError):
        await oidc.exchange_and_verify("code", NONCE, VERIFIER)


async def test_multiple_audiences_accept_only_our_authorized_party(monkeypatch, oidc, claims, signing_key):
    claims.update(aud=[CLIENT_ID, "other-audience"], azp=CLIENT_ID)
    mock_exchange(monkeypatch, oidc, {"id_token": signed(claims, signing_key)}, signing_key)
    assert (await oidc.exchange_and_verify("code", NONCE, VERIFIER)).subject == claims["sub"]


async def test_invalid_signature_is_rejected(monkeypatch, oidc, claims, signing_key):
    attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    mock_exchange(monkeypatch, oidc, {"id_token": signed(claims, attacker_key)}, signing_key)
    with pytest.raises(GoogleAuthError):
        await oidc.exchange_and_verify("code", NONCE, VERIFIER)


@pytest.mark.parametrize("algorithm", ["HS256", "none"])
async def test_other_algorithms_rejected_before_key_lookup(
    monkeypatch, oidc, claims, signing_key, algorithm,
):
    token = jwt.encode(claims, "symmetric-secret" * 3 if algorithm == "HS256" else None, algorithm=algorithm)
    _, _, lookup_threads = mock_exchange(monkeypatch, oidc, {"id_token": token}, signing_key)
    with pytest.raises(GoogleAuthError):
        await oidc.exchange_and_verify("code", NONCE, VERIFIER)
    assert not lookup_threads


@pytest.mark.parametrize("response", [{}, {"id_token": None}, {"id_token": 1}, [], {"id_token": "invalid-jwt"}])
async def test_malformed_provider_response_is_generic(monkeypatch, oidc, signing_key, response):
    mock_exchange(monkeypatch, oidc, response, signing_key)
    with pytest.raises(GoogleAuthError):
        await oidc.exchange_and_verify("code", NONCE, VERIFIER)


@pytest.mark.parametrize("status", [302, 400, 500])
async def test_error_response_does_not_follow_redirect_or_leak_body(monkeypatch, oidc, signing_key, status):
    requests, _, _ = mock_exchange(
        monkeypatch, oidc, {"error_description": "private-client-secret"}, signing_key, status_code=status,
    )
    with pytest.raises(GoogleAuthError) as caught:
        await oidc.exchange_and_verify("private-code", NONCE, VERIFIER)
    assert "private" not in str(caught.value)
    assert len(requests) == 1


async def test_network_errors_are_sanitized(monkeypatch, oidc):
    real_client = httpx.AsyncClient

    def fail(request):
        raise httpx.ConnectError("request included private-client-secret and private-code", request=request)

    monkeypatch.setattr(
        google.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(fail), **kwargs),
    )
    with pytest.raises(GoogleAuthError) as caught:
        await oidc.exchange_and_verify("private-code", NONCE, VERIFIER)
    assert str(caught.value) == "Google sign-in could not be completed"


async def test_jwks_failure_is_sanitized(monkeypatch, oidc, claims, signing_key):
    mock_exchange(monkeypatch, oidc, {"id_token": signed(claims, signing_key)}, signing_key)

    def fail(_):
        raise jwt.PyJWKClientError("key lookup included private-token")

    oidc.keys = SimpleNamespace(get_signing_key_from_jwt=fail)
    with pytest.raises(GoogleAuthError) as caught:
        await oidc.exchange_and_verify("code", NONCE, VERIFIER)
    assert "private-token" not in str(caught.value)


def test_keys_use_only_fixed_google_endpoint_with_bounded_cache(oidc):
    assert oidc.keys.uri == google.JWKS_URL
    assert oidc.keys.timeout == 5
    assert oidc.keys.jwk_set_cache is not None
