"""Browser-bound customer authentication; independent of administrative Access."""

import hashlib
import json
import re
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.resources import db_session
from packages.core.auth.google import GoogleAuthError, GoogleOIDC
from packages.core.auth.service import AuthError, AuthService
from packages.core.models import AuthIdentity, Wallet

router = APIRouter(prefix="/api/v1", tags=["Customer account"])
FLOW_TTL = 300
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
_LIMIT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return count
"""


def _cookie_name(request: Request, kind: str) -> str:
    prefix = "__Host-" if request.app.state.settings.public_site_url.startswith("https://") else ""
    return f"{prefix}antarctic_{kind}"


def _set_cookie(request: Request, response: Response, kind: str, value: str, ttl: int) -> None:
    response.set_cookie(
        _cookie_name(request, kind), value, max_age=ttl, path="/", httponly=True,
        secure=request.app.state.settings.public_site_url.startswith("https://"),
        samesite="lax",
    )


def _clear_cookie(request: Request, response: Response, kind: str) -> None:
    response.delete_cookie(
        _cookie_name(request, kind), path="/", httponly=True,
        secure=request.app.state.settings.public_site_url.startswith("https://"),
        samesite="lax",
    )


def _cookie(request: Request, kind: str) -> str:
    value = request.cookies.get(_cookie_name(request, kind), "")
    return value if _OPAQUE.fullmatch(value) else ""


def require_customer_origin(request: Request) -> None:
    if request.headers.get("Origin") != request.app.state.settings.public_site_url:
        raise HTTPException(status_code=403, detail="Invalid request origin")


async def _limit_login_starts(request: Request) -> None:
    # Do not trust forwarding headers. The shared cap also bounds requests behind a Tunnel.
    peer = request.client.host if request.client else "unknown"
    peer_hash = hashlib.sha256(peer.encode()).hexdigest()
    try:
        for key, limit in (("auth:start:global", 300), (f"auth:start:peer:{peer_hash}", 120)):
            count = await request.app.state.redis.eval(_LIMIT, 1, key, 60)
            if int(count) > limit:
                raise HTTPException(status_code=429, detail="Too many login attempts", headers={"Retry-After": "60"})
    except RedisError:
        raise HTTPException(status_code=503, detail="Authentication temporarily unavailable") from None


async def _new_browser_session(request: Request, session: AsyncSession, user_id: str):
    service = AuthService(session)
    previous = _cookie(request, "session")
    current_user = await service.resolve_session(previous) if previous else None
    if current_user and current_user != user_id:
        # Raising rolls the surrounding transaction back, including challenge consumption.
        raise HTTPException(status_code=409, detail="Sign out before using another account")
    if previous:
        await service.revoke_session(previous)
    return await service.create_session(user_id)


def _session_cookie(request: Request, response: Response, issued) -> None:
    ttl = max(1, int((issued.expires_at - datetime.now(timezone.utc)).total_seconds()))
    _set_cookie(request, response, "session", issued.token, ttl)


@router.get("/auth/options")
async def auth_options(request: Request):
    settings = request.app.state.settings
    return {"telegram": settings.telegram_login_enabled, "google": settings.google_login_enabled}


@router.post("/auth/telegram/start", dependencies=[Depends(require_customer_origin)])
async def telegram_start(request: Request, response: Response, session: AsyncSession = Depends(db_session)):
    settings = request.app.state.settings
    if not settings.telegram_login_enabled:
        raise HTTPException(status_code=503, detail="Telegram login is not configured")
    await _limit_login_starts(request)
    browser_secret = secrets.token_urlsafe(32)
    async with session.begin():
        challenge = await AuthService(session).start_telegram(browser_secret)
    _set_cookie(request, response, "telegram_flow", browser_secret, FLOW_TTL)
    return {
        "challenge_id": challenge.id, "code": challenge.code,
        "expires_at": challenge.expires_at,
        "bot_url": f"https://t.me/{settings.customer_bot_username}?start=login_{challenge.token}",
    }


class TelegramFlow(BaseModel):
    challenge_id: str = Field(min_length=36, max_length=36)


@router.post("/auth/telegram/status", dependencies=[Depends(require_customer_origin)])
async def telegram_status(body: TelegramFlow, request: Request, session: AsyncSession = Depends(db_session)):
    try:
        async with session.begin():
            status = await AuthService(session).telegram_status(body.challenge_id, _cookie(request, "telegram_flow"))
    except AuthError:
        raise HTTPException(status_code=400, detail="Invalid or expired login request") from None
    return {"status": status}


@router.post("/auth/telegram/finish", dependencies=[Depends(require_customer_origin)])
async def telegram_finish(
    body: TelegramFlow, request: Request, response: Response, session: AsyncSession = Depends(db_session),
):
    try:
        async with session.begin():
            user_id = await AuthService(session).finish_telegram(body.challenge_id, _cookie(request, "telegram_flow"))
            issued = await _new_browser_session(request, session, user_id)
    except AuthError:
        raise HTTPException(status_code=400, detail="Invalid or expired login request") from None
    _session_cookie(request, response, issued)
    _clear_cookie(request, response, "telegram_flow")
    return {"next": "/account"}


@router.post("/auth/google/start", dependencies=[Depends(require_customer_origin)])
async def google_start(request: Request, response: Response):
    settings = request.app.state.settings
    if not settings.google_login_enabled:
        raise HTTPException(status_code=503, detail="Google login is not configured")
    await _limit_login_starts(request)
    state, nonce, verifier, browser_secret = (secrets.token_urlsafe(32) for _ in range(4))
    flow = json.dumps({
        "nonce": nonce, "verifier": verifier,
        "browser_hash": hashlib.sha256(browser_secret.encode()).hexdigest(),
    })
    try:
        saved = await request.app.state.redis.set(f"auth:google:{state}", flow, ex=FLOW_TTL, nx=True)
        if not saved:
            raise HTTPException(status_code=503, detail="Authentication temporarily unavailable")
    except RedisError:
        raise HTTPException(status_code=503, detail="Authentication temporarily unavailable") from None
    _set_cookie(request, response, "google_flow", browser_secret, FLOW_TTL)
    return {"authorization_url": request.app.state.google_oidc.authorization_url(state, nonce, verifier)}


@router.get("/auth/google/callback", include_in_schema=False)
async def google_callback(
    request: Request, state: str = "", code: str = "", error: str = "",
    session: AsyncSession = Depends(db_session),
):
    failure = RedirectResponse("/login?error=google", status_code=303)
    browser_secret = _cookie(request, "google_flow")
    if not request.app.state.settings.google_login_enabled or not _OPAQUE.fullmatch(state) or not browser_secret:
        return failure
    key = f"auth:google:{state}"
    try:
        flow_raw = await request.app.state.redis.get(key)
        if not flow_raw:
            return failure
        flow = json.loads(flow_raw)
        if not secrets.compare_digest(flow["browser_hash"], hashlib.sha256(browser_secret.encode()).hexdigest()):
            return failure
        # Wrong browsers cannot burn state; exactly one matching callback can claim it.
        claimed = await request.app.state.redis.getdel(key)
        if claimed != flow_raw:
            return failure
        if error or not code or len(code) > 4096:
            _clear_cookie(request, failure, "google_flow")
            return failure
        identity = await request.app.state.google_oidc.exchange_and_verify(code, flow["nonce"], flow["verifier"])
        async with session.begin():
            user_id = await AuthService(session).get_or_create_identity("google", identity.subject)
            issued = await _new_browser_session(request, session, user_id)
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        failure = RedirectResponse("/login?error=account_conflict", status_code=303)
        _clear_cookie(request, failure, "google_flow")
        return failure
    except (RedisError, GoogleAuthError, AuthError, KeyError, ValueError, TypeError):
        _clear_cookie(request, failure, "google_flow")
        return failure
    response = RedirectResponse("/account", status_code=303)
    _session_cookie(request, response, issued)
    _clear_cookie(request, response, "google_flow")
    return response


@router.get("/me")
async def me(request: Request, session: AsyncSession = Depends(db_session)):
    async with session.begin():
        user_id = await AuthService(session).resolve_session(_cookie(request, "session"))
        if not user_id:
            raise HTTPException(status_code=401, detail="Customer authentication required")
        wallet = await session.get(Wallet, user_id)
        providers = (await session.scalars(select(AuthIdentity.provider).where(AuthIdentity.user_id == user_id))).all()
        if not wallet:
            raise HTTPException(status_code=503, detail="Account is not ready")
        return {
            "user_id": user_id, "providers": sorted(providers),
            "wallet": {
                # Decimal integer strings preserve PostgreSQL BIGINT in browsers.
                "balance_kopecks": str(wallet.balance_kopecks),
                "reserved_kopecks": str(wallet.reserved_kopecks),
                "available_kopecks": str(wallet.balance_kopecks - wallet.reserved_kopecks),
            },
        }


@router.post("/auth/logout", dependencies=[Depends(require_customer_origin)])
async def logout(request: Request, response: Response, session: AsyncSession = Depends(db_session)):
    token = _cookie(request, "session")
    if token:
        async with session.begin():
            await AuthService(session).revoke_session(token)
    for kind in ("session", "telegram_flow", "google_flow"):
        _clear_cookie(request, response, kind)
    return {"signed_out": True}


def configure_customer_auth(app, settings) -> None:
    app.state.google_oidc = GoogleOIDC(settings)
    app.include_router(router)
