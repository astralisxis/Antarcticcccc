"""Verify Cloudflare Access JWTs at the origin; never trust identity headers alone."""

import asyncio
from dataclasses import dataclass

import jwt
from fastapi import HTTPException, Request
from jwt import PyJWKClient

from packages.core.config import Settings


@dataclass(frozen=True)
class AdminPrincipal:
    email: str


class AccessVerifier:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.issuer = (
            f"https://{settings.cloudflare_access_team_domain}"
            if settings.cloudflare_access_team_domain else None
        )
        self.keys = PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", timeout=5) if self.issuer else None

    def verify(self, token: str) -> AdminPrincipal:
        if not self.keys:
            raise ValueError("Access is not configured")
        signing_key = self.keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=self.settings.cloudflare_access_admin_audience,
            issuer=self.issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub", "email"]},
            leeway=15,
        )
        email = claims["email"]
        if not isinstance(email, str) or email.casefold() not in self.settings.admin_emails_set:
            raise PermissionError("Administrative identity is not allowed")
        return AdminPrincipal(email=email.casefold())


async def require_admin(request: Request) -> AdminPrincipal:
    settings: Settings = request.app.state.settings
    if not (
        settings.cloudflare_access_team_domain
        and settings.cloudflare_access_admin_audience and settings.admin_emails_set
    ):
        raise HTTPException(status_code=503, detail="Administrative access is not configured")
    token = request.headers.get("Cf-Access-Jwt-Assertion")
    if not token or len(token) > 16384:
        raise HTTPException(status_code=401, detail="Administrative authentication required")
    try:
        principal = await asyncio.to_thread(request.app.state.access_verifier.verify, token)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Administrative access denied") from None
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid administrative authentication") from None
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if request.headers.get("Origin") != settings.admin_site_url:
            raise HTTPException(status_code=403, detail="Invalid request origin")
    return principal
