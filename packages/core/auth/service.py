"""Customer authentication with opaque credentials and explicit transaction ownership.

Callers wrap each operation in ``async with session.begin()`` and commit only after
all application checks succeed. Methods flush when necessary but never commit.
Plaintext credentials occur only in returned values; database rows contain hashes.
"""

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models import (
    AuthIdentity,
    CustomerSession,
    TelegramLoginChallenge,
    User,
    Wallet,
    utcnow,
)

CHALLENGE_TTL = timedelta(minutes=5)
SESSION_TTL = timedelta(days=7)
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32}\Z")
CODE_PATTERN = re.compile(r"[A-Z2-7]{16}\Z")


class AuthError(ValueError):
    """Generic invalid challenge/credential, without revealing account existence."""

    def __init__(self):
        super().__init__("Invalid or expired authentication request")


@dataclass(frozen=True, repr=False)
class TelegramChallenge:
    id: str
    token: str
    code: str
    expires_at: datetime


@dataclass(frozen=True, repr=False)
class TelegramChallengeInfo:
    id: str
    code: str
    expires_at: datetime


@dataclass(frozen=True, repr=False)
class SessionToken:
    token: str
    expires_at: datetime


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def display_code(token: str) -> str:
    return base64.b32encode(hashlib.sha256(f"code:{token}".encode()).digest()).decode()[:16]


def as_utc(value: datetime) -> datetime:
    # SQLite test databases lose timezone metadata; PostgreSQL preserves it.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def browser_hash(browser_secret: str) -> str:
    if not isinstance(browser_secret, str) or not 24 <= len(browser_secret) <= 256:
        raise AuthError()
    return hash_secret(browser_secret)


class AuthService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def start_telegram(self, browser_secret: str) -> TelegramChallenge:
        bound_browser = browser_hash(browser_secret)
        token = secrets.token_urlsafe(24)  # 32 characters; login_ payload fits Telegram's limit.
        code = display_code(token)
        expires_at = utcnow() + CHALLENGE_TTL
        row = TelegramLoginChallenge(
            token_hash=hash_secret(token), code_hash=hash_secret(code),
            browser_hash=bound_browser, expires_at=expires_at,
        )
        self.session.add(row)
        await self.session.flush()
        return TelegramChallenge(id=row.id, token=token, code=code, expires_at=expires_at)

    @staticmethod
    def _lookup(token_or_code: str):
        if not isinstance(token_or_code, str) or len(token_or_code) > 64:
            raise AuthError()
        value = token_or_code.strip()
        if TOKEN_PATTERN.fullmatch(value):
            return TelegramLoginChallenge.token_hash == hash_secret(value), display_code(value)
        code = value.upper()
        if CODE_PATTERN.fullmatch(code):
            return TelegramLoginChallenge.code_hash == hash_secret(code), code
        raise AuthError()

    async def _pending(self, token_or_code: str):
        lookup, code = self._lookup(token_or_code)
        row = await self.session.scalar(select(TelegramLoginChallenge).where(
            lookup,
            TelegramLoginChallenge.approved_at.is_(None),
            TelegramLoginChallenge.consumed_at.is_(None),
            TelegramLoginChallenge.cancelled_at.is_(None),
            TelegramLoginChallenge.expires_at > utcnow(),
        ).execution_options(populate_existing=True))
        if row is None:
            raise AuthError()
        return row, code

    async def inspect_telegram(self, token_or_code: str) -> TelegramChallengeInfo:
        row, code = await self._pending(token_or_code)
        return TelegramChallengeInfo(id=row.id, code=code, expires_at=as_utc(row.expires_at))

    async def approve_telegram(self, token_or_code: str, telegram_id: int) -> None:
        if isinstance(telegram_id, bool) or not isinstance(telegram_id, int) or not 0 < telegram_id < 2**63:
            raise AuthError()
        lookup, _ = self._lookup(token_or_code)
        now = utcnow()
        result = await self.session.execute(
            update(TelegramLoginChallenge).where(
                lookup, TelegramLoginChallenge.approved_at.is_(None),
                TelegramLoginChallenge.consumed_at.is_(None),
                TelegramLoginChallenge.cancelled_at.is_(None),
                TelegramLoginChallenge.expires_at > now,
            ).values(approved_at=now, telegram_id=telegram_id)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise AuthError()

    async def cancel_telegram(self, token_or_code: str) -> None:
        lookup, _ = self._lookup(token_or_code)
        now = utcnow()
        result = await self.session.execute(
            update(TelegramLoginChallenge).where(
                lookup, TelegramLoginChallenge.approved_at.is_(None),
                TelegramLoginChallenge.consumed_at.is_(None),
                TelegramLoginChallenge.cancelled_at.is_(None),
                TelegramLoginChallenge.expires_at > now,
            ).values(cancelled_at=now).execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise AuthError()

    async def _bound_challenge(self, challenge_id: str, browser_secret: str) -> TelegramLoginChallenge:
        if not isinstance(challenge_id, str) or len(challenge_id) != 36:
            raise AuthError()
        row = await self.session.scalar(select(TelegramLoginChallenge).where(
            TelegramLoginChallenge.id == challenge_id,
            TelegramLoginChallenge.browser_hash == browser_hash(browser_secret),
            TelegramLoginChallenge.consumed_at.is_(None),
            TelegramLoginChallenge.cancelled_at.is_(None),
        ).execution_options(populate_existing=True))
        if row is None:
            raise AuthError()
        return row

    async def telegram_status(
        self, challenge_id: str, browser_secret: str,
    ) -> Literal["pending", "approved", "expired"]:
        row = await self._bound_challenge(challenge_id, browser_secret)
        if as_utc(row.expires_at) <= utcnow():
            return "expired"
        return "approved" if row.approved_at is not None else "pending"

    async def finish_telegram(self, challenge_id: str, browser_secret: str) -> str:
        row = await self._bound_challenge(challenge_id, browser_secret)
        now = utcnow()
        if row.approved_at is None or as_utc(row.expires_at) <= now:
            raise AuthError()
        result = await self.session.execute(
            update(TelegramLoginChallenge).where(
                TelegramLoginChallenge.id == challenge_id,
                TelegramLoginChallenge.browser_hash == browser_hash(browser_secret),
                TelegramLoginChallenge.approved_at.is_not(None),
                TelegramLoginChallenge.consumed_at.is_(None),
                TelegramLoginChallenge.cancelled_at.is_(None),
                TelegramLoginChallenge.expires_at > now,
            ).values(consumed_at=now).execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise AuthError()
        return await self.get_or_create_identity("telegram", str(row.telegram_id))

    async def get_or_create_identity(self, provider: str, subject: str) -> str:
        if provider not in {"telegram", "google"} or not isinstance(subject, str) or not 1 <= len(subject) <= 255:
            raise AuthError()
        if provider == "telegram" and (not subject.isascii() or not subject.isdecimal() or not 0 < int(subject) < 2**63):
            raise AuthError()
        if provider == "telegram":
            subject = str(int(subject))
        identity_query = select(AuthIdentity).where(
            AuthIdentity.provider == provider, AuthIdentity.subject == subject,
        )
        existing = await self.session.scalar(identity_query)
        if existing:
            user = await self.session.get(User, existing.user_id)
            if user is None or user.disabled:
                raise AuthError()
            return existing.user_id
        # Concurrent signups may target the same provider/subject. A savepoint
        # rolls back only the losing signup; the winner's identity is reused.
        try:
            async with self.session.begin_nested():
                user = User()
                self.session.add(user)
                await self.session.flush()
                self.session.add_all([
                    AuthIdentity(user_id=user.id, provider=provider, subject=subject),
                    Wallet(user_id=user.id),
                ])
                await self.session.flush()
                user_id = user.id
        except IntegrityError:
            existing = await self.session.scalar(identity_query)
            if existing is None:
                raise
            user = await self.session.get(User, existing.user_id)
            if user is None or user.disabled:
                raise AuthError() from None
            user_id = existing.user_id
        return user_id

    async def create_session(self, user_id: str) -> SessionToken:
        user = await self.session.get(User, user_id)
        if user is None or user.disabled:
            raise AuthError()
        token = secrets.token_urlsafe(32)
        expires_at = utcnow() + SESSION_TTL
        self.session.add(CustomerSession(user_id=user_id, token_hash=hash_secret(token), expires_at=expires_at))
        await self.session.flush()
        return SessionToken(token=token, expires_at=expires_at)

    async def resolve_session(self, token: str) -> str | None:
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            return None
        return await self.session.scalar(
            select(CustomerSession.user_id).join(User, User.id == CustomerSession.user_id).where(
                CustomerSession.token_hash == hash_secret(token),
                CustomerSession.revoked_at.is_(None), CustomerSession.expires_at > utcnow(),
                User.disabled.is_(False),
            )
        )

    async def revoke_session(self, token: str) -> None:
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            return
        await self.session.execute(
            update(CustomerSession).where(
                CustomerSession.token_hash == hash_secret(token), CustomerSession.revoked_at.is_(None),
            ).values(revoked_at=utcnow()).execution_options(synchronize_session=False)
        )
