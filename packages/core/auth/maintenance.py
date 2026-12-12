"""Bounded retention cleanup for temporary authentication records, using UTC.

Keep Telegram challenges for 24 hours after expiry and customer sessions for
seven days after expiry or revocation. Users, identities and financial records
are never deleted here. The caller owns the transaction and commits the batch.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.models import CustomerSession, TelegramLoginChallenge

AUTH_CLEANUP_BATCH_SIZE = 1000
CHALLENGE_RETENTION = timedelta(hours=24)
SESSION_RETENTION = timedelta(days=7)


async def cleanup_auth_records(
    session: AsyncSession, now: datetime | None = None,
) -> dict[str, int]:
    """Delete at most 1,000 records in total; ``now`` must be timezone aware.

    Cutoffs are strict: a record at its retention boundary is kept until a later
    batch. All comparisons use UTC, including an explicitly supplied test time.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Authentication cleanup requires a timezone-aware time")
    now = now.astimezone(timezone.utc)
    old_challenges = (
        select(TelegramLoginChallenge.id)
        .where(TelegramLoginChallenge.expires_at < now - CHALLENGE_RETENTION)
        .order_by(TelegramLoginChallenge.expires_at, TelegramLoginChallenge.id)
        .limit(AUTH_CLEANUP_BATCH_SIZE)
    )
    removed_challenges = list((await session.scalars(
        delete(TelegramLoginChallenge)
        .where(TelegramLoginChallenge.id.in_(old_challenges))
        .returning(TelegramLoginChallenge.id)
        .execution_options(synchronize_session=False)
    )).all())
    remaining = AUTH_CLEANUP_BATCH_SIZE - len(removed_challenges)
    removed_sessions = []
    if remaining:
        cutoff = now - SESSION_RETENTION
        old_sessions = (
            select(CustomerSession.id)
            .where(or_(CustomerSession.expires_at < cutoff, CustomerSession.revoked_at < cutoff))
            .order_by(CustomerSession.expires_at, CustomerSession.id)
            .limit(remaining)
        )
        removed_sessions = list((await session.scalars(
            delete(CustomerSession)
            .where(CustomerSession.id.in_(old_sessions))
            .returning(CustomerSession.id)
            .execution_options(synchronize_session=False)
        )).all())
    return {"challenges": len(removed_challenges), "sessions": len(removed_sessions)}
