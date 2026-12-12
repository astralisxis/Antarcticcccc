"""Google OpenID Connect with PKCE and verified ID tokens.

The caller owns the browser-bound state/nonce/verifier and must consume state
before exchanging the authorization code. Access/refresh tokens are neither
used nor persisted here. Provider errors deliberately expose no token details.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import math
import re
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
import jwt

from packages.core.config import Settings

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}\Z", re.ASCII)
_ERROR_MESSAGE = "Google sign-in could not be completed"


class GoogleAuthError(RuntimeError):
    """A generic authentication failure safe to display to the caller."""


@dataclass(frozen=True, slots=True)
class GoogleIdentity:
    subject: str
    email: str


class GoogleOIDC:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.redirect_uri = settings.public_site_url + "/api/v1/auth/google/callback"
        # Pinned PyJWT disables redirects and accepts keys only from this fixed
        # URI; token-supplied jku/x5u headers never select a network destination.
        # Cache the set for five minutes, not individual keys indefinitely.
        self.keys = jwt.PyJWKClient(JWKS_URL, timeout=5, lifespan=300, cache_keys=False)

    def _credentials(self) -> tuple[str, str]:
        client_id = self._settings.google_client_id
        secret = self._settings.google_client_secret
        if not client_id or not secret:
            raise GoogleAuthError(_ERROR_MESSAGE)
        return client_id, secret.get_secret_value()

    @staticmethod
    def _validate_request(nonce: str, code_verifier: str) -> None:
        if (
            not isinstance(nonce, str) or not nonce or len(nonce) > 1024
            or not isinstance(code_verifier, str) or _VERIFIER.fullmatch(code_verifier) is None
        ):
            raise GoogleAuthError(_ERROR_MESSAGE)

    def authorization_url(self, state: str, nonce: str, code_verifier: str) -> str:
        client_id, _ = self._credentials()
        self._validate_request(nonce, code_verifier)
        if not isinstance(state, str) or not state or len(state) > 2048:
            raise GoogleAuthError(_ERROR_MESSAGE)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        return AUTHORIZE_URL + "?" + urlencode({
            "client_id": client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })

    async def exchange_and_verify(
        self, code: str, nonce: str, code_verifier: str,
    ) -> GoogleIdentity:
        client_id, client_secret = self._credentials()
        self._validate_request(nonce, code_verifier)
        if not isinstance(code, str) or not code or len(code) > 4096:
            raise GoogleAuthError(_ERROR_MESSAGE)
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                response = await client.post(TOKEN_URL, data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "code_verifier": code_verifier,
                    "grant_type": "authorization_code",
                    "redirect_uri": self.redirect_uri,
                })
                response.raise_for_status()
                if len(response.content) > 128 * 1024:
                    raise ValueError("Unsupported token response")
                payload = response.json()
            token = payload.get("id_token") if isinstance(payload, dict) else None
            if not isinstance(token, str) or not token or len(token) > 16 * 1024:
                raise ValueError("Missing ID token")
            # PyJWKClient is synchronous, including bounded JWKS network IO.
            # Keep both key retrieval and signature verification off the loop.
            return await asyncio.to_thread(self._verify_id_token, token, nonce, client_id)
        except (jwt.PyJWTError, httpx.HTTPError, ValueError, TypeError, KeyError, OSError):
            raise GoogleAuthError(_ERROR_MESSAGE) from None

    def _verify_id_token(self, token: str, nonce: str, client_id: str) -> GoogleIdentity:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise ValueError("Unsupported signing header")
        if not header["kid"] or len(header["kid"]) > 256:
            raise ValueError("Unsupported key identifier")
        signing_key = self.keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=ISSUERS,
            options={
                "require": ["iss", "aud", "sub", "iat", "exp", "nonce", "email", "email_verified"],
            },
        )
        for timestamp in (claims["iat"], claims["exp"]):
            if (
                isinstance(timestamp, bool) or not isinstance(timestamp, (int, float))
                or not math.isfinite(timestamp)
            ):
                raise ValueError("Invalid token time")
        if claims["exp"] <= claims["iat"]:
            raise ValueError("Invalid token lifetime")
        subject, email, actual_nonce = claims["sub"], claims["email"], claims["nonce"]
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
            raise ValueError("Invalid subject")
        if (
            not isinstance(email, str) or len(email) > 320 or email.count("@") != 1
            or any(c.isspace() for c in email) or any(not part for part in email.split("@"))
            or claims["email_verified"] is not True
        ):
            raise ValueError("Verified email is required")
        if not isinstance(actual_nonce, str) or not hmac.compare_digest(
            actual_nonce.encode("utf8"), nonce.encode("utf8"),
        ):
            raise ValueError("Nonce mismatch")
        audience = claims["aud"]
        if isinstance(audience, list):
            if not audience or any(not isinstance(value, str) for value in audience):
                raise ValueError("Invalid audience")
            if len(audience) > 1 and "azp" not in claims:
                raise ValueError("Authorized party required")
        elif not isinstance(audience, str):
            raise ValueError("Invalid audience")
        if "azp" in claims and claims["azp"] != client_id:
            raise ValueError("Wrong authorized party")
        return GoogleIdentity(subject=subject, email=email)
