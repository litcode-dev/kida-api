"""Newsletter subscription management and marketing-email suppression.

The subscriber table doubles as the suppression list: ``is_active = False`` is
what ``broadcast_service`` and the content digest check before sending. Every
verified registered account is subscribed by default via :func:`subscribe_if_new`,
which leaves an existing opt-out alone so an explicit unsubscribe is never
overridden. Unsubscribing an address that has no row yet inserts an inactive row
so it is still suppressed.
"""
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.newsletter import NewsletterSubscriber


async def subscribe_if_new(db: AsyncSession, email: str) -> bool:
    """Subscribe ``email`` unless it already has a row (active or unsubscribed).

    Used when an account becomes verified (email verification, OAuth signup, or
    password reset). An existing active row is left alone so there is no
    duplicate, and an existing inactive row is left alone so an explicit
    unsubscribe is respected.

    Staged inside a savepoint so a concurrent insert on the unique email index
    cannot roll back the caller's transaction. The caller commits.
    """
    address = email.strip().lower()
    if not address:
        return False

    existing = await db.scalar(
        select(NewsletterSubscriber).where(
            func.lower(NewsletterSubscriber.email) == address
        )
    )
    if existing is not None:
        return False

    try:
        async with db.begin_nested():
            db.add(NewsletterSubscriber(email=address, is_active=True))
        return True
    except IntegrityError:
        return False


async def unsubscribe(db: AsyncSession, email: str) -> bool:
    """Suppress an address. Returns True if this call changed anything.

    Idempotent: clicking an unsubscribe link twice is not an error, and the
    second click leaves the original timestamp alone.
    """
    address = email.strip().lower()
    existing = await db.scalar(
        select(NewsletterSubscriber).where(
            func.lower(NewsletterSubscriber.email) == address
        )
    )

    if existing is None:
        db.add(NewsletterSubscriber(
            email=address,
            is_active=False,
            unsubscribed_at=datetime.now(timezone.utc),
        ))
        await db.commit()
        return True

    if not existing.is_active:
        return False

    existing.is_active = False
    existing.unsubscribed_at = datetime.now(timezone.utc)
    await db.commit()
    return True
